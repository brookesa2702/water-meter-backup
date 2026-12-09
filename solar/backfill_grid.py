"""Collect daily SolarEdge meter energy and publish the history view."""
from datetime import date, timedelta
import fcntl
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from backfill import HOST, OPTIONS, ROOT, START, midnight

FIELDS = ('importEnergy', 'exportEnergy', 'consumptionEnergy')
FACTORS = {'WH': 0.001, 'KWH': 1, 'MWH': 1000}
DAY = timedelta(days=1)


def fetch(first, stop):
    query = urlencode({'from': midnight(first), 'to': midnight(stop),
                       'resolution': 'DAY'})
    for attempt in range(5):
        cfg = json.loads((ROOT / 'credentials.json').read_text())
        url = ('https://monitoringapi.solaredge.com/v2/sites/' +
               quote(cfg['site_id'], safe='') + '/meters/telemetry?' + query)
        req = Request(url, headers={'Authorization': 'Bearer ' + cfg['tokens']['access_token']})
        try:
            with urlopen(req, timeout=25) as response:
                result = json.load(response)
            if not isinstance(result, dict) or 'meters' not in result:
                raise SystemExit('Unexpected meter telemetry response.')
            return result['meters']
        except HTTPError as error:
            delay = error.headers.get('Retry-After', '')
            if error.code == 429 and delay.isdigit() and int(delay) <= 180 and attempt < 4:
                print('Rate limited. Waiting {} seconds.'.format(int(delay) + 2), flush=True)
                time.sleep(int(delay) + 2)
                continue
            raise SystemExit('SolarEdge HTTP {} for {}. Retry-After: {}. Saved batches retained.'.format(
                error.code, first, delay if delay.isdigit() else 'not supplied'))
        except (URLError, OSError, ValueError) as error:
            raise SystemExit('SolarEdge request failed for {} ({}).'.format(first, type(error).__name__))


def parse(payload, first, stop):
    rows = {}

    def visit(node, metric=None, unit=''):
        if isinstance(node, list):
            for child in node:
                visit(child, metric, unit)
            return
        if not isinstance(node, dict):
            return
        unit = str(node.get('unit', unit)).upper()
        stamp = node.get('timestamp', node.get('date'))
        value = node.get('value')
        if metric in FIELDS and unit in FACTORS and isinstance(stamp, str):
            day = date.fromisoformat(stamp[:10])
            if first <= day < stop and type(value) in (int, float) and math.isfinite(value) and value >= 0:
                values = rows.setdefault(day.isoformat(), [None, None, None])
                index = FIELDS.index(metric)
                kwh = value * FACTORS[unit]
                if values[index] is not None and not math.isclose(values[index], kwh):
                    raise SystemExit('Conflicting {} values for {}.'.format(metric, day))
                values[index] = kwh
        for key, child in node.items():
            if isinstance(child, (dict, list)):
                visit(child, key if key in FIELDS else metric, unit)

    visit(payload)
    return rows


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=str(ROOT), mode='w', encoding='utf-8', delete=False) as stream:
        json.dump(value, stream, sort_keys=True, separators=(',', ':'), allow_nan=False)
    os.replace(stream.name, str(path))


def publish(snapshot):
    ssh = ['ssh'] + OPTIONS + [HOST]
    remote = subprocess.check_output(
        ssh + ['mktemp -d ~/sites/brookes.ch/solar/.grid-history-XXXXXXXX'],
        universal_newlines=True, timeout=35).strip()
    if not re.fullmatch(r'/[A-Za-z0-9/._-]+/solar/\.grid-history-[A-Za-z0-9]+', remote):
        raise SystemExit('Unexpected hosting staging directory.')
    page = ROOT / 'history-grid.html'
    subprocess.run(['scp'] + OPTIONS + [str(page), str(snapshot), HOST + ':' + remote + '/'],
                   check=True, timeout=60)
    subprocess.run(ssh + [
        'set -e; cd ~/sites/brookes.ch/solar; umask 077; mkdir -p ~/solar-history-backups; '
        'cp -p history.html "$(mktemp ~/solar-history-backups/history-XXXXXXXX)"; '
        'chmod 644 {0}/daily-grid.json {0}/history-grid.html; '
        'mv -f {0}/daily-grid.json daily-grid.json; '
        'mv -f {0}/history-grid.html history.html; rmdir {0}'.format(remote)
    ], check=True, timeout=35)
    # Future production-only backfills publish this same history page.
    (ROOT / 'history.html').write_bytes(page.read_bytes())


def run():
    os.environ['TZ'] = 'Europe/Zurich'
    time.tzset()
    stop = date.today()
    checkpoint = ROOT / 'daily-grid.json'
    rows = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
    cursor = START
    while cursor < stop:
        end = min(cursor + timedelta(days=28), stop)
        days = [(cursor + i * DAY).isoformat() for i in range((end - cursor).days)]
        if end > stop - 7 * DAY or any(day not in rows or None in rows[day] for day in days):
            for day, incoming in parse(fetch(cursor, end), cursor, end).items():
                before = rows.get(day, [None, None, None])
                rows[day] = [old if new is None else new for old, new in zip(before, incoming)]
            save(checkpoint, rows)
            print('Checked through {}. Saved {} days.'.format(end - DAY, len(rows)), flush=True)
            if end < stop:
                time.sleep(7)
        cursor = end
    if not rows or any(not any(pair[i] is not None for pair in rows.values()) for i in range(len(FIELDS))):
        raise SystemExit('One or more telemetry series returned no readings. Nothing published.')
    for i, field in enumerate(FIELDS):
        days = sorted(day for day, row in rows.items() if row[i] is not None)
        print('{}: {} days, {} through {}'.format(field, len(days), days[0], days[-1]), flush=True)
    publish(checkpoint)
    print('Published https://brookes.ch/solar/history.html')


if __name__ == '__main__':
    with (ROOT / '.grid-history.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        run()
