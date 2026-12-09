"""Backfill daily production using the existing SolarEdge access token."""
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

ROOT = Path('/home/pi/solar-meter')
START = date(2024, 4, 25)
HOST = 'vs672t_watermeter@vs672t.ftp.infomaniak.com'
OPTIONS = ['-i', '/home/pi/.ssh/water_dashboard', '-o', 'IdentitiesOnly=yes',
           '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ConnectTimeout=15']
FOOTER = '<footer class="muted" id="updated"></footer>'
FRAME = ('<iframe title="Historical solar production" src="history.html" '
         'style="display:block;border:0;width:100%;height:770px;margin-top:14px" loading="lazy"></iframe>')


def midnight(day):
    local = datetime.combine(day, datetime.min.time()).astimezone()
    return local.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def fetch(start, stop):
    cfg = json.loads((ROOT / 'credentials.json').read_text(encoding='utf-8'))
    params = urlencode({'from': midnight(start), 'to': midnight(stop),
                        'resolution': 'DAY', 'unit': 'KWH'})
    url = ('https://monitoringapi.solaredge.com/v2/sites/' +
           quote(cfg['site_id'], safe='') + '/energy?' + params)
    request = Request(url, headers={'Authorization': 'Bearer ' + cfg['tokens']['access_token'],
                                   'Accept': 'application/json'})
    try:
        with urlopen(request, timeout=25) as response:
            data = json.load(response)
    except HTTPError as error:
        if error.code == 429:
            wait = error.headers.get('Retry-After', 'not supplied')
            raise SystemExit('SolarEdge rate limited the request for {}. Retry-After: {}. Saved batches will be reused.'.format(start, wait))
        raise SystemExit('SolarEdge returned HTTP {} for {}. On 401, retry after the next successful solar run.'.format(error.code, start))
    except (URLError, ValueError) as error:
        raise SystemExit('SolarEdge request failed for {} ({})'.format(start, type(error).__name__))
    if data.get('unit') != 'KWH' or data.get('resolution') != 'DAY':
        raise SystemExit('Unexpected SolarEdge unit or resolution.')
    rows = {}
    for entry in data['values']:
        day = date.fromisoformat(entry['timestamp'][:10])
        value = entry['value']
        if start <= day < stop and type(value) in (float, int) and math.isfinite(value) and value >= 0:
            rows[day.isoformat()] = value
    return rows


def run():
    os.environ['TZ'] = 'Europe/Zurich'
    time.tzset()
    today = date.today()
    destination = ROOT / 'daily-history.json'
    checkpoint = ROOT / 'daily-history.pending.json'
    rows = json.loads(destination.read_text()) if destination.exists() else {}
    if checkpoint.exists():
        rows.update(json.loads(checkpoint.read_text()))
    # Fill missing days and refresh the most recent week for any late corrections.
    start = START
    missing = []
    while start < today:
        stop = min(start + timedelta(days=28), today)
        if stop > today - timedelta(days=7) or any(
            (start + timedelta(days=i)).isoformat() not in rows for i in range((stop-start).days)
        ):
            rows.update(fetch(start, stop))
            with tempfile.NamedTemporaryFile(dir=str(ROOT), mode='w', encoding='utf-8', delete=False) as file:
                json.dump(rows, file, sort_keys=True, separators=(',', ':'))
            os.replace(file.name, str(checkpoint))
            print('Saved progress through {}.'.format(stop - timedelta(days=1)), flush=True)
            time.sleep(2)
        missing.extend((start+timedelta(days=i)).isoformat() for i in range((stop-start).days)
                       if (start+timedelta(days=i)).isoformat() not in rows)
        start = stop
    if not rows:
        raise SystemExit('SolarEdge returned no daily readings.')
    template = ROOT / 'solar_dashboard.html'
    old = template.read_text(encoding='utf-8')
    updated = old if FRAME in old else old.replace(FOOTER, FRAME + '\n  ' + FOOTER)
    if template.suffix == '.py':
        compile(updated, str(template), 'exec')
    with tempfile.NamedTemporaryFile(dir=str(ROOT), mode='w', encoding='utf-8', delete=False) as file:
        json.dump(rows, file, sort_keys=True, separators=(',', ':'))
    os.replace(file.name, str(destination))
    cmd = ['ssh'] + OPTIONS + [HOST]
    remote = subprocess.check_output(cmd + ['mktemp -d ~/sites/brookes.ch/solar/.history-XXXXXXXX'],
                                     universal_newlines=True, timeout=30).strip()
    if not re.fullmatch(r'/[A-Za-z0-9/._-]+/solar/\.history-[A-Za-z0-9]+', remote):
        raise SystemExit('Unexpected remote staging directory.')
    page = Path(__file__).with_name('history.html')
    subprocess.run(['scp'] + OPTIONS + [str(page), str(destination), HOST + ':' + remote + '/'],
                   check=True, timeout=60)
    subprocess.run(cmd + ['cd ~/sites/brookes.ch/solar && chmod 644 {0}/history.html {0}/daily-history.json && mv {0}/daily-history.json . && mv {0}/history.html . && rmdir {0}'.format(remote)],
                   check=True, timeout=30)
    if updated != old:
        backup = template.with_name(template.name + '.before-history-' + datetime.utcnow().strftime('%Y%m%dT%H%M%SZ'))
        backup.write_text(old, encoding='utf-8')
        with tempfile.NamedTemporaryFile(dir=str(ROOT), mode='w', encoding='utf-8', delete=False) as file:
            file.write(updated)
        os.chmod(file.name, template.stat().st_mode & 0o777)
        os.replace(file.name, str(template))
        print('Today page template updated. Backup:', backup.name)
    print('Published {} daily readings from {} through {}. Missing days: {}.'.format(len(rows), min(rows), max(rows), len(missing)))
    if checkpoint.exists():
        checkpoint.unlink()
    print('History: https://brookes.ch/solar/history.html')
    print('The next scheduled solar publish will embed history on the main solar page.')


if __name__ == '__main__':
    run()
