"""Reconcile reservations in a stopped scheduler before admitting a new store generation."""
import re

from labdiscoveryengine.recovery.scheduler import INTERRUPT

GENERATION_KEY = 'lde:cold-start-generation'
_GENERATION_CHECK = """
local run = string.match(redis.call('INFO','server'), 'run_id:(%x+)')
if run ~= ARGV[1] then return redis.error_reply('Redis generation changed') end
"""

_CLOSE = _GENERATION_CHECK + """
if redis.call('GET', KEYS[1]) == ARGV[1] then return 0 end
redis.call('DEL', KEYS[1], 'lde:running')
return 1
"""

_HOLD = _GENERATION_CHECK + """
local old = redis.call('GET', KEYS[1] .. ':recovery-hold')
if old and string.sub(old, 1, 11) ~= 'cold-start:' then return 0 end
redis.call('SET', KEYS[1] .. ':recovery-hold', 'cold-start:' .. ARGV[1])
return 1
"""

_READY = _GENERATION_CHECK + """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('GET', KEYS[2] .. ':recovery-hold') ~= 'cold-start:' .. ARGV[1] then return 0 end
if redis.call('EXISTS', KEYS[2] .. ':maintenance', KEYS[2] .. ':health-probe',
               KEYS[2] .. ':recovery-epoch') > 0 then return 0 end
local assigned = redis.call('GET', KEYS[2] .. ':assigned') or ''
if assigned ~= ARGV[2] then return 0 end
if assigned ~= '' then
    local status = redis.call('HGET', 'lde:reservations:' .. assigned, 'status')
    if status and status ~= 'broken' and status ~= 'finished' and status ~= 'unavailable' then return 0 end
    redis.call('EXPIRE', 'lde:reservations:' .. assigned, 3600)
    redis.call('EXPIRE', 'lde:reservations:' .. assigned .. ':resources', 3600)
    redis.call('EXPIRE', 'lde:external-request:' .. assigned, 604800)
    redis.call('DEL', KEYS[2] .. ':assigned')
end
redis.call('DEL', KEYS[2] .. ':recovery-hold')
redis.call('PUBLISH', KEYS[2] .. ':channel', 'laboratory-recovered')
return 1
"""

_PUBLISH = _GENERATION_CHECK + "return redis.call('SET', KEYS[1], ARGV[1])"


class AdmissionGenerationError(RuntimeError):
    """The request belongs to a different or unavailable scheduler generation."""


def admission_generation(redis):
    with redis.pipeline(transaction=True) as snapshot:
        snapshot.info('server')
        snapshot.mget(GENERATION_KEY, 'lde:running')
        server, (approved, running) = snapshot.execute()
    if approved != server['run_id'] or running != 'true':
        raise AdmissionGenerationError('Laboratory startup recovery in progress')
    return approved


def _resource_key(resource):
    if not isinstance(resource, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', resource):
        raise ValueError('Exact configured resource identifier required')
    return 'lde:resources:' + resource


def reconcile(redis, run_id, resources):
    """Caller must have stopped all LDE admission and reservation processes."""
    if not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{40}', run_id):
        raise ValueError('Expected the exact Redis run ID')
    keys = [_resource_key(name) for name in resources]
    if not redis.eval(_CLOSE, 1, GENERATION_KEY, run_id):
        return False  # Idempotent on an already reconciled store.
    for key in keys:
        redis.eval(_HOLD, 1, key, run_id)
    assigned = {owner for owner in redis.mget([key + ':assigned' for key in keys]) if owner} if keys else set()
    reservation_prefix = 'lde:reservations:'
    for key in redis.scan_iter(reservation_prefix + '*'):
        suffix = key[len(reservation_prefix):]
        if ':' not in suffix and redis.type(key) == 'hash' and redis.hget(key, 'status') != 'broken':
            retention = 'retain-owner' if suffix in assigned else ''
            redis.eval(INTERRUPT, 1, key, run_id, 'cold-start:' + run_id, retention)
    redis.eval(_PUBLISH, 1, GENERATION_KEY, run_id)
    return True


def release_verified(redis, run_id, resource, owner):
    """Release only the owner observed before the caller verified physical cleanup."""
    return redis.eval(_READY, 2, GENERATION_KEY, _resource_key(resource), run_id, owner or '') == 1
