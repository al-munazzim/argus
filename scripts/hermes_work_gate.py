#!/usr/bin/env python3
"""Hermes pre-run gate: zero model calls on unchanged Argus work."""
import json
import subprocess


def to_hermes(result):
    if result == {'wake': False, 'item': None}:
        return {'wakeAgent': False}
    if result.get('wake') is True and isinstance(result.get('item'), dict):
        return {'wakeAgent': True, 'item': result['item']}
    raise ValueError('Unexpected Argus work monitor output')


def main():
    result = subprocess.run(['argus', 'work', 'monitor', '--retry-hours', '24'],
                            capture_output=True, text=True, check=True, timeout=120)
    print(json.dumps(to_hermes(json.loads(result.stdout)), sort_keys=True))


if __name__ == '__main__':
    main()
