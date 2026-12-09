"""Merge Romande Energie quarter-hour CSV downloads into dashboard data."""
import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile


def read_export(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream, delimiter=';')
        header = next(reader)
        if len(header) != 3 or header[0] != 'Date' or not header[1].startswith('Consommation réseau') or not header[2].startswith(('Excedent', 'Excédent')):
            raise ValueError('Unexpected Romande Energie CSV header')
        for date, imported, exported in reader:
            stamp = datetime.fromisoformat(date)
            if stamp.utcoffset() is None or stamp.minute % 15 or stamp.second or stamp.microsecond:
                raise ValueError('Invalid quarter-hour timestamp: ' + date)
            values = []
            for raw in (imported, exported):
                if raw.strip() in ('', 'None'):
                    values.append(None)
                    continue
                value = Decimal(raw)
                if not value.is_finite() or value < 0:
                    raise ValueError('Invalid energy value at ' + date)
                values.append(str(value))
            yield stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', nargs='+', type=Path)
    parser.add_argument('--output', type=Path, default=Path(__file__).with_name('data.json'))
    args = parser.parse_args()
    output = args.output
    readings = json.loads(output.read_text(encoding='utf-8')) if output.exists() else {}
    added = conflicts = 0
    for path in args.csv:
        for stamp, values in read_export(path):
            if all(value is None for value in values):
                continue
            if stamp not in readings:
                readings[stamp] = [None, None]
                added += 1
            current = readings[stamp]
            for index, value in enumerate(values):
                if value is None:
                    continue
                if current[index] is None:
                    current[index] = value
                elif Decimal(current[index]) != Decimal(value):
                    conflicts += 1
                    print('Kept existing {} value at {}'.format(('import', 'export')[index], stamp))
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=str(output.parent), delete=False) as stream:
        staged = stream.name
        json.dump(readings, stream, sort_keys=True, separators=(',', ':'))
    try:
        os.replace(staged, str(output))
    finally:
        if os.path.exists(staged):
            os.unlink(staged)
    print('{} new intervals, {} total, {} conflicting values retained'.format(added, len(readings), conflicts))


if __name__ == '__main__':
    main()
