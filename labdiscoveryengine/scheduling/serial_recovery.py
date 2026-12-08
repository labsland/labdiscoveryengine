"""Persistent maintenance journals shared by scheduler and external adapters.

The legacy module path is retained for scheduler compatibility. Device recovery,
backend occupancy schemas and HTTP operations belong to external adapters.
"""
import json
import logging
from pathlib import Path
import re
from .maintenance import _validate, canonical, save  # noqa: F401 (adapter API)


def read_pending_journals(folder):
    directory = Path(folder)
    if not directory.is_absolute() or not directory.is_dir() or directory.is_symlink():
        raise ValueError('Invalid recovery journal directory')
    pending = []
    for path in directory.glob('*.json'):
        try:
            if path.is_symlink(): raise ValueError('Recovery journal symlink refused')
            state = json.loads(path.read_text())
            _validate(state['resource'], state['owner'])
            if path.name != state['resource'] + '.json': raise ValueError('Recovery journal identity mismatch')
            if not isinstance(state['phase'], str): raise ValueError('Recovery journal phase required')
        except (OSError, ValueError, KeyError, TypeError) as error:
            # Keep only this resource withdrawn, and keep loading the others.
            if re.fullmatch(r'[A-Za-z0-9_-]{1,128}', path.stem):
                logging.getLogger(__name__).error('Damaged recovery journal %s (%s): %s stays in maintenance',
                                                  path, error, path.stem)
                pending.append(dict(resource=path.stem, owner='damaged-journal', damaged=True))
            continue
        if state['phase'] not in ('closed', 'skipped'):
            pending.append(state)
    return pending


if __name__ == '__main__':
    raise SystemExit('Serial recovery CLI moved to a deployment adapter; update the service invocation.')
