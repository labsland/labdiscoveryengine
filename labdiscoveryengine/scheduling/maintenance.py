"""Internal, idle-only maintenance ownership; never a synthetic reservation.

There is deliberately no TTL or unconditional release. A coordinator crash or
unknown hardware outcome requires explicit reconciliation. The caller must
also exclude backend sessions/tasks and verify hardware completion before
release; LDE ownership alone does not establish backend readiness.

With a folder, the resource and token are saved there before maintenance is
confirmed and deleted after it ends, so it survives any loss of the
reservation Redis: the scheduler reapplies it at every Redis generation. A lock
on the folder serializes these steps with the reapplication. Redis also notes
which maintenance comes from a record (RECORDED), so the reapplication ends a
recorded maintenance whose record is gone (a restored copy of Redis) and never
touches the maintenance of external adapters.

Ending maintenance withdraws the resource: it reopens, and any previous owner is
released, only through the usual rule (the laboratory proves it free).
"""
import contextlib
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re

logger = logging.getLogger(__name__)


RECORDED = 'lde:maintenance:recorded'  # resource base -> token of a maintenance backed by a record


class ResourceNotIdle(Exception):
    """This token holds the maintenance, but a resource still has an earlier owner
    (for example from a restored copy): do not intervene. The maintenance stays;
    end it with release_verified, and the usual rule releases that owner."""


# ARGV: token, 'recorded' when a durable record backs it. Repeating an acquisition
# with the same token (an unknown outcome) is allowed. 1: held and idle; 2: held,
# but a resource has an owner; 0: refused.
ACQUIRE = """
for _, base in ipairs(KEYS) do
    local current = redis.call('get', base .. ':maintenance')
    if current ~= ARGV[1] then
        if current or redis.call('exists', base .. ':assigned') == 1 then return 0 end
        for _, priority in ipairs(redis.call('zrange', base .. ':queues:priorities', 0, -1)) do
            if redis.call('llen', base .. ':queues:' .. priority) > 0 then return 0 end
        end
    end
end
local result = 1
for _, base in ipairs(KEYS) do
    redis.call('set', base .. ':maintenance', ARGV[1])
    if ARGV[2] == 'recorded' then redis.call('hset', '""" + RECORDED + """', base, ARGV[1]) end
    if redis.call('exists', base .. ':assigned') == 1 then result = 2 end
end
return result
"""

# Undo a refused acquisition, including a token reapplied from its record.
ABORT = """
for _, base in ipairs(KEYS) do
    if redis.call('get', base .. ':maintenance') == ARGV[1] then redis.call('del', base .. ':maintenance') end
    if redis.call('hget', '""" + RECORDED + """', base) == ARGV[1] then redis.call('hdel', '""" + RECORDED + """', base) end
end
"""

# 1: released; 0: not in maintenance; -1: another owner's maintenance.
# Withdraws the resource and starts a new cycle, so no earlier proof counts.
RELEASE = """
local base = KEYS[1]
local current = redis.call('get', base .. ':maintenance')
if not current then return 0 end
if current ~= ARGV[1] then return -1 end
redis.call('del', base .. ':maintenance', base .. ':verified')
redis.call('hdel', '""" + RECORDED + """', base)
redis.call('incr', base .. ':maintenance-cycle')
redis.call('publish', base .. ':channel', 'maintenance-released')
return 1
"""

# At each generation, under the folder lock. ARGV: the durable token ('' if none)
# and 'recorded' if a record or LDE itself (a damaged journal), not an adapter, holds it. An adapter's
# maintenance is never replaced or ended here. A recorded maintenance without its
# record ends, and one replaced by another record's token withdraws the resource
# for a new cycle, as at any end of maintenance. Returns {token in force, ended}.
RECONCILE = """
local base = KEYS[1]
local current = redis.call('get', base .. ':maintenance')
local recorded = redis.call('hget', '""" + RECORDED + """', base)
if current and recorded ~= current then return {current, 0} end
if ARGV[1] == '' then
    redis.call('hdel', '""" + RECORDED + """', base)
    if not current then return {'', 0} end
    redis.call('del', base .. ':maintenance', base .. ':verified')
    redis.call('incr', base .. ':maintenance-cycle')
    redis.call('publish', base .. ':channel', 'maintenance-released')
    return {'', 1}
end
if current and current ~= ARGV[1] then
    redis.call('del', base .. ':verified')
    redis.call('incr', base .. ':maintenance-cycle')
end
redis.call('set', base .. ':maintenance', ARGV[1])
if ARGV[2] == 'recorded' then
    redis.call('hset', '""" + RECORDED + """', base, ARGV[1])
else
    redis.call('hdel', '""" + RECORDED + """', base)
end
return {ARGV[1], 0}
"""


def _validate(resource, owner):
    if not isinstance(resource, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', resource):
        raise ValueError('Exact resource identifier required')
    if not isinstance(owner, str) or not re.fullmatch(r'[0-9a-f]{32}', owner):
        raise ValueError('Unique operation token required')
    return 'lde:resources:' + resource


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def save(path, value):
    tmp = path.with_suffix('.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(canonical(value)); stream.flush(); os.fsync(stream.fileno())
    os.replace(str(tmp), str(path))
    _sync_folder(path.parent)


def _sync_folder(folder):
    fd = os.open(str(folder), os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def state_folder(config):
    """The durable registry: configured, or inside the deployment directory."""
    return os.path.abspath(config.get('MAINTENANCE_STATE_DIR') or
                           os.path.join(config.get('LABDISCOVERYENGINE_DIRECTORY') or '.', 'maintenance'))


def _record(folder, resource):
    return Path(folder) / (resource + '.maintenance')


def _create(folder, resource, owner):
    """Write this owner's record; never replace another (FileExistsError)."""
    path = _record(folder, resource)
    tmp = path.with_name(f'.{resource}.{owner}.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(canonical(dict(resource=resource, owner=owner))); stream.flush(); os.fsync(stream.fileno())
    try:
        os.link(str(tmp), str(path))
    finally:
        os.unlink(str(tmp))
    _sync_folder(folder)


def _forget(folder, resources, owner):
    """Delete only this owner's durable records."""
    for resource in resources:
        path = _record(folder, resource)
        if (path.exists() or path.is_symlink()) and _owner(path) == owner:
            path.unlink()
    _sync_folder(folder)


@contextlib.contextmanager
def locked(folder):
    """Serialize changes to the registry with its reapplication."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(folder, '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _owner(path):
    """The record's token. A damaged record keeps its resource in maintenance
    under a token derived from its bytes, which `maintenance list` shows."""
    try:
        data = os.readlink(str(path)).encode() if path.is_symlink() else path.read_bytes()
    except OSError:
        data = b''
    try:
        state = json.loads(data)
        if not path.is_symlink() and path.name == state['resource'] + '.maintenance':
            _validate(state['resource'], state['owner'])
            return state['owner']
    except (ValueError, KeyError, TypeError):
        pass
    token = hashlib.sha256(data).hexdigest()[:32]
    logger.error('Damaged maintenance record %s: its resource stays in maintenance; '
                 'repair it, or end the maintenance with token %s', path, token)
    return token


def read_records(folder):
    """Durable maintenance: {resource: owner}. A missing folder holds none."""
    directory = Path(folder)
    if not directory.is_dir():
        return {}
    records = {}
    for path in directory.glob('*.maintenance'):
        resource = path.name[:-len('.maintenance')]
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', resource):
            logger.error('Maintenance record %s names no resource; ignored', path)
            continue
        records[resource] = _owner(path)
    return records


def acquire(redis, resource, owner, folder=None):
    """Atomically yield to any active reservation or already queued work."""
    return acquire_group(redis, [resource], owner, folder)


def _acquired(result):
    if result == 2:
        raise ResourceNotIdle('Maintenance held, but a resource still has an earlier owner')
    return result == 1


def acquire_group(redis, resources, owner, folder=None):
    """Own all named idle resources in the same Redis transaction.

    True: this token holds them and they are idle. False: refused, nothing held.
    ResourceNotIdle: repeating it found this token's maintenance and an earlier
    owner. The caller must also prove backend idleness and persist recovery
    records before taking the device offline.
    """
    if not isinstance(resources, (list, tuple)) or not resources:
        raise ValueError('Nonempty list of exact resource identifiers required')
    keys = [_validate(resource, owner) for resource in resources]
    if len(set(keys)) != len(keys):
        raise ValueError('Repeated resource identifier')
    if not folder:
        return _acquired(redis.eval(ACQUIRE, len(keys), *keys, owner))
    with locked(folder):
        for resource in resources:
            path = _record(folder, resource)
            if not (path.exists() or path.is_symlink()):
                _create(folder, resource, owner)
            elif _owner(path) != owner:  # another owner, possibly not yet reapplied
                break
        else:
            if _acquired(redis.eval(ACQUIRE, len(keys), *keys, owner, 'recorded')):
                return True
        redis.eval(ABORT, len(keys), *keys, owner)
        _forget(folder, resources, owner)
        return False


def owned(redis, resource, owner):
    base = _validate(resource, owner)
    current, assigned = redis.mget(base + ':maintenance', base + ':assigned')
    return current in (owner, owner.encode('ascii')) and assigned is None


def release_verified(redis, resource, owner, folder=None):
    """End this owner's maintenance, AFTER external completion/readiness verification.

    The resource stays withdrawn until its laboratory proves it free. Repeating
    it after an unknown outcome succeeds while this owner's record remains.
    """
    base = _validate(resource, owner)
    if not folder:
        return redis.eval(RELEASE, 1, base, owner) == 1
    with locked(folder):
        path = _record(folder, resource)
        recorded = (path.exists() or path.is_symlink()) and _owner(path) == owner
        result = redis.eval(RELEASE, 1, base, owner)
        if result == 1 or (result == 0 and recorded):
            _forget(folder, [resource], owner)
            return True
        return False
