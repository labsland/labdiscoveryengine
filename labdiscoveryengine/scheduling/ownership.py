"""One rule for resource ownership across failures and Redis generations.

Each start of the reservation Redis is a new generation (its run ID). A resource
serves reservations only while ``:verified`` holds the current run ID. A failure
that cannot prove cleanup (``hold``) and every new generation withdraw the
resource. Only the health worker reopens it, after the laboratory reports it free
twice (``reopen``). Processors write only while they own a verified resource in
their reservation's generation, so late work can never touch a newer owner.
"""


class OwnershipLost(Exception):
    """The resource or generation changed: this processor must stop silently."""


# Replicate effects, not the script: replaying an AOF (Redis < 5 replays scripts
# verbatim) must not re-evaluate it under the next run ID.
RUN_ID = ("redis.replicate_commands()\n"
          "local run = string.match(redis.call('INFO','server'), 'run_id:(%x+)')\n")

# KEYS: resource base, reservation, reservation channel
# ARGV: generation, reservation id, action (check|claim|set|once|release), field, value...
# 'once' writes only fields that are not set yet.
TRANSITION = RUN_ID + """
local base = KEYS[1]
if ARGV[1] == '' or run ~= ARGV[1] or redis.call('GET', base .. ':verified') ~= run or
   redis.call('GET', base .. ':assigned') ~= ARGV[2] then return 0 end
local first = 4
if ARGV[3] == 'claim' or ARGV[3] == 'claim-test' then
    if redis.call('HSETNX', KEYS[2], 'start_attempted', '1') == 0 then return -1 end
    if ARGV[3] == 'claim-test' then
        redis.call('HSET', base .. ':health', 'status', 'broken', 'source', 'robotchecker',
                   'message', 'Awaiting the current test result', 'test_sha256', ARGV[4])
        first = 5
    end
end
local write = ARGV[3] == 'once' and 'HSETNX' or 'HSET'
for i = first, #ARGV, 2 do redis.call(write, KEYS[2], ARGV[i], ARGV[i + 1]) end
if ARGV[3] == 'release' then
    if redis.call('HGET', KEYS[2], 'status') == 'finished' and redis.call('HEXISTS', KEYS[2], 'session_id') == 1 then
        redis.call('DEL', base .. ':failures')
    end
    redis.call('DEL', base .. ':assigned')
    redis.call('EXPIRE', KEYS[2], 3600)
    redis.call('EXPIRE', KEYS[2] .. ':resources', 3600)
    redis.call('EXPIRE', 'lde:external-request:' .. ARGV[2], 604800)
end
if #ARGV > 3 then redis.call('PUBLISH', KEYS[3], redis.call('HGET', KEYS[2], 'status') or 'changed') end
return 1
"""

# Withdraw the resource, keeping its owner, until the laboratory proves it free.
# Holding is always safe, so it needs no generation.
# KEYS: resource base, reservation, reservation channel; ARGV: reservation id, field, value...
HOLD = """
if redis.call('GET', KEYS[1] .. ':assigned') ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1] .. ':verified')
for i = 2, #ARGV, 2 do redis.call('HSET', KEYS[2], ARGV[i], ARGV[i + 1]) end
redis.call('PERSIST', KEYS[2])
redis.call('PERSIST', 'lde:external-request:' .. ARGV[1])
redis.call('PUBLISH', KEYS[3], 'broken')
return 1
"""

# Reopen after the laboratory proved the resource free, only if nothing changed
# since the first proof: same generation, same owner (or none), no maintenance
# started or ended.
# KEYS: resource base; ARGV: generation, owner observed by the proofs ('' if none), maintenance cycle
REOPEN = RUN_ID + """
local base = KEYS[1]
if run ~= ARGV[1] or redis.call('GET', base .. ':verified') == run then return 0 end
if (redis.call('GET', base .. ':maintenance-cycle') or '') ~= (ARGV[3] or '') then return 0 end
local owner = redis.call('GET', base .. ':assigned') or ''
if owner ~= ARGV[2] then return 0 end
if redis.call('EXISTS', base .. ':maintenance') == 1 then return -1 end
if owner ~= '' then
    local key = 'lde:reservations:' .. owner
    if redis.call('HGET', key, 'reconciliation_required') == '1' then
        redis.call('INCR', base .. ':failures')
    end
    local status = redis.call('HGET', key, 'status')
    if status and status ~= 'finished' and status ~= 'broken' and status ~= 'unavailable' then
        redis.call('HSET', key, 'status', 'broken', 'message', 'Laboratory restarted; please reserve again')
        redis.call('PUBLISH', key .. ':channel', 'broken')
    end
    redis.call('EXPIRE', key, 3600)
    redis.call('EXPIRE', key .. ':resources', 3600)
    redis.call('EXPIRE', 'lde:external-request:' .. owner, 604800)
    redis.call('DEL', base .. ':assigned')
end
-- Do not expose a previous healthy result while awaiting the admission check.
if ARGV[4] == 'admission' then
    redis.call('HSET', base .. ':health', 'status', 'broken', 'source', 'robotchecker',
               'message', 'Awaiting a confirmed test result')
end
redis.call('SET', base .. ':verified', run)
redis.call('PUBLISH', base .. ':channel', 'verified')
return 1
"""
