"""Collect local radio readings and publish the Coppet dashboard. Python 3.7."""
import argparse
import fcntl
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time

ROOT = Path('/home/pi/coppet-water')
SOURCE = Path('/var/lib/wmbusmeters/meter_readings')
METERS = {'main': ('main_water', '05012077'), 'outside': ('outside_water', '05481568')}
HOST = 'vs672t_watermeter@vs672t.ftp.infomaniak.com'
OPTIONS = ['-i', '/home/pi/.ssh/water_dashboard', '-o', 'IdentitiesOnly=yes',
           '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15',
           '-o', 'ServerAliveCountMax=2']


def utc(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.utcoffset() is None:
        raise ValueError('Timestamp has no UTC offset')
    return int(stamp.timestamp())


def reading(meter, now):
    name, identity = METERS[meter]
    # A short retry handles a concurrent overwrite by wmbusmeters.
    for attempt in range(3):
        try:
            data = json.loads((SOURCE / name).read_text(encoding='utf-8'))
            break
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(0.1)
    if data.get('id') != identity or data.get('name') != name:
        raise ValueError('Unexpected meter identity')
    stamp = utc(data['timestamp'])
    if not 0 <= now - stamp <= 180:
        raise ValueError('Radio reading is stale or dated in the future')
    number = Decimal(str(data['total_m3'])) * 1000
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError('Invalid litre counter')
    litres = int(number)
    if litres > 9007199254740991:
        raise ValueError('Counter exceeds supported range')
    health = {}
    for key in ('battery_y', 'rssi_dbm'):
        value = data.get(key)
        health[key] = value if isinstance(value, (int, float)) and math.isfinite(value) else None
    return (meter, stamp, litres, str(data.get('status', 'Unknown')),
            health['battery_y'], health['rssi_dbm'])


def database():
    db = sqlite3.connect(str(ROOT / 'history.sqlite'), timeout=10)
    db.execute('''CREATE TABLE IF NOT EXISTS readings (
        meter TEXT NOT NULL, stamp INTEGER NOT NULL, litres INTEGER NOT NULL,
        status TEXT NOT NULL, battery REAL, rssi REAL,
        PRIMARY KEY (meter, stamp))''')
    return db


def collect():
    now = int(time.time())
    errors = []
    db = database()
    try:
        with db:
            for meter in METERS:
                try:
                    row = reading(meter, now)
                    previous = db.execute('SELECT litres FROM readings WHERE meter=? AND stamp=?', row[:2]).fetchone()
                    if previous is not None and previous[0] != row[2]:
                        raise ValueError('Conflicting counter at an existing timestamp')
                    db.execute('INSERT OR IGNORE INTO readings VALUES (?,?,?,?,?,?)', row)
                    print('{}: {} L at {}'.format(meter, row[2], datetime.fromtimestamp(row[1], timezone.utc).isoformat()))
                except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
                    errors.append(meter + ': ' + str(error))
    finally:
        db.close()
    if errors:
        raise RuntimeError('; '.join(errors))


def publish():
    db = database()
    try:
        # One consistent SQLite read transaction for both feeds.
        db.execute('BEGIN')
        result = {'published_at': int(time.time()), 'meters': {}}
        for meter in METERS:
            rows = list(db.execute('SELECT stamp,litres,status,battery,rssi FROM readings WHERE meter=? ORDER BY stamp', (meter,)))
            if not rows:
                raise RuntimeError('No saved readings for ' + meter)
            # Coppet published counters: 100 litres per decoded count.
            result['counter_scale_factors'] = {'main': 100, 'outside': 100}
            result['resolution_litres'] = {'main': 100, 'outside': 100}
            result['meters'][meter] = [
                (stamp, litres * 100, status, battery, rssi)
                for stamp, litres, status, battery, rssi in rows]
    finally:
        db.close()
    with tempfile.TemporaryDirectory(prefix='coppet-publish-') as folder:
        snapshot = Path(folder) / 'data.json'
        snapshot.write_text(json.dumps(result, separators=(',', ':'), allow_nan=False), encoding='utf-8')
        # Unique staging directories keep retries and overlapping runs independent.
        remote = subprocess.run(['ssh'] + OPTIONS + [HOST,
            'umask 022; mkdir -p ~/sites/brookes.ch/coppet-water && '
            'mktemp -d ~/sites/brookes.ch/coppet-water/.publish-XXXXXXXX'],
            check=True, stdout=subprocess.PIPE, universal_newlines=True, timeout=40).stdout.strip()
        if not remote.startswith('/') or not remote.rsplit('/', 1)[-1].startswith('.publish-') or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/._-' for c in remote):
            raise RuntimeError('Unexpected remote staging path')
        try:
            for path in (snapshot, ROOT / 'index.html'):
                subprocess.run(['scp'] + OPTIONS + [str(path), HOST + ':' + remote + '/' + path.name], check=True, timeout=90)
            subprocess.run(['ssh'] + OPTIONS + [HOST,
                'chmod 644 {0}/data.json {0}/index.html && '
                'mv -f {0}/data.json ~/sites/brookes.ch/coppet-water/data.json && '
                'mv -f {0}/index.html ~/sites/brookes.ch/coppet-water/index.html'.format(remote)],
                check=True, timeout=40)
        finally:
            subprocess.run(['ssh'] + OPTIONS + [HOST,
                'rm -f {0}/data.json {0}/index.html; rmdir {0}'.format(remote)], timeout=40)
    print('Published https://brookes.ch/coppet-water/')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['collect', 'publish'])
    args = parser.parse_args()
    with (ROOT / ('.' + args.action + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another {} run is already active'.format(args.action))
        collect() if args.action == 'collect' else publish()
