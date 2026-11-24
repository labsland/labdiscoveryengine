"""Atomic LDE reservation transitions used by recovery adapters.

These operations implement LDE ownership semantics only: they do not manage
processes, discover components, or interpret a hardware baseline.
"""

INTERRUPT = """
local run = string.match(redis.call('INFO','server'), 'run_id:([^\\r\\n]+)')
if run ~= ARGV[1] then return redis.error_reply('generation changed') end
local status = redis.call('HGET',KEYS[1],'status')
if status and status ~= 'finished' and status ~= 'unavailable' then
 redis.call('HSET',KEYS[1],'status','broken','recovery_interrupted',ARGV[2],
            'message','Laboratory restarted; please reserve again')
 redis.call('PUBLISH',KEYS[1] .. ':channel','broken')
 local id = string.sub(KEYS[1],string.len('lde:reservations:')+1)
 if ARGV[3] == 'retain-owner' then
  redis.call('PERSIST',KEYS[1])
  redis.call('PERSIST',KEYS[1] .. ':resources')
  redis.call('PERSIST','lde:external-request:' .. id)
 else
  redis.call('EXPIRE',KEYS[1],3600)
  redis.call('EXPIRE',KEYS[1] .. ':resources',3600)
  redis.call('EXPIRE','lde:external-request:' .. id,604800)
 end
end
return 1
"""
RELEASE = """
local run = string.match(redis.call('INFO','server'), 'run_id:([^\\r\\n]+)')
if run ~= ARGV[1] then return redis.error_reply('generation changed') end
if redis.call('GET',KEYS[1] .. ':recovery-hold') ~= ARGV[2] then return 0 end
if redis.call('EXISTS',KEYS[1] .. ':maintenance') == 1 or
 redis.call('EXISTS',KEYS[1] .. ':health-probe') == 1 then return 0 end
if redis.call('EXISTS',KEYS[1] .. ':assigned') == 1 then return 0 end
redis.call('SET',KEYS[1] .. ':recovery-epoch',ARGV[2])
redis.call('DEL',KEYS[1] .. ':recovery-hold')
redis.call('PUBLISH',KEYS[1] .. ':channel','laboratory-recovered')
return 1
"""


HOLD = """
local run = string.match(redis.call('INFO','server'), 'run_id:([^\\r\\n]+)')
if run ~= ARGV[1] then return redis.error_reply('generation changed') end
if redis.call('EXISTS',KEYS[1] .. ':maintenance',KEYS[1] .. ':health-probe') > 0 then return 0 end
redis.call('SET',KEYS[1] .. ':recovery-hold',ARGV[2])
return 1
"""

INTERRUPT_RESOURCE = """
local run = string.match(redis.call('INFO','server'), 'run_id:([^\\r\\n]+)')
if run ~= ARGV[1] then return redis.error_reply('generation changed') end
if redis.call('GET',KEYS[1] .. ':recovery-hold') ~= ARGV[2] then return 0 end
local owner = redis.call('GET',KEYS[1] .. ':assigned')
local ids = {}
if owner then ids[owner] = true end
-- Queued requests have never touched this hardware and may also be queued on
-- healthy peers. Only the active owner is interrupted by resource recovery.
for id,_ in pairs(ids) do
 local key = 'lde:reservations:' .. id
 if redis.call('EXISTS',key) == 1 then
  redis.call('HSET',key,'status','broken','recovery_interrupted',ARGV[2],
             'message','Laboratory restarted; please reserve again')
  redis.call('PUBLISH',key .. ':channel','broken')
  redis.call('EXPIRE',key,3600)
  redis.call('EXPIRE',key .. ':resources',3600)
  redis.call('EXPIRE','lde:external-request:' .. id,604800)
 end
end
redis.call('DEL',KEYS[1] .. ':assigned')
redis.call('PUBLISH',KEYS[1] .. ':channel','interrupted')
return 1
"""

