"""Persistent maintenance journals shared by scheduler and external adapters.

The legacy module path is retained for scheduler compatibility. Device recovery,
backend occupancy schemas and HTTP operations belong to external adapters.
"""
import json
import os
from pathlib import Path
from .maintenance import _validate


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def save(path, value):
    tmp = path.with_suffix('.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(canonical(value)); stream.flush(); os.fsync(stream.fileno())
    os.replace(str(tmp), str(path))
    fd = os.open(str(path.parent), os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def read_pending_journals(folder):
    directory = Path(folder)
    if not directory.is_absolute() or not directory.is_dir() or directory.is_symlink():
        raise ValueError('Invalid recovery journal directory')
    pending = []
    for path in directory.glob('*.json'):
        if path.is_symlink(): raise ValueError('Recovery journal symlink refused')
        state = json.loads(path.read_text())
        _validate(state['resource'], state['owner'])
        if path.name != state['resource'] + '.json': raise ValueError('Recovery journal identity mismatch')
        if state['phase'] not in ('closed', 'skipped'):
            pending.append(state)
    return pending


if __name__ == '__main__':
    raise SystemExit('Serial recovery CLI moved to a deployment adapter; update the service invocation.')
