-----------------------------
-- Store a new reservation
-- 
-- Parameters:
--
-- * reservation_id: str
-- * reservation_metadata: str
-- * laboratory_id: str
-- * priority: int
-- * current_user: str
-- * queue_idle_timeout: number (only when KEYS[1] is the deadline index)
-- * generation: str, the Redis run ID the request was admitted in ('' for the current one)
-- * resources: List[str]
--
-- Returns 1, or 0 without writing anything if Redis restarted since admission.
-----------------------------

redis.replicate_commands()

local reservation_id = ARGV[1]
local reservation_metadata = ARGV[2]
local laboratory = ARGV[3]
local priority = tonumber(ARGV[4])
local current_user = ARGV[5]
local idle_index = KEYS[1]
local resource_start = 6
local idle_timeout = 0
if idle_index then
    idle_timeout = tonumber(ARGV[6])
    if not idle_timeout or idle_timeout ~= idle_timeout or idle_timeout < 0 or idle_timeout > 3600 then
        return redis.error_reply('Invalid reservation queue idle timeout')
    end
    resource_start = 7
end
local run = string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')
local generation = ARGV[resource_start]
if generation ~= '' and generation ~= run then
    return 0
end
resource_start = resource_start + 1
local resources = {}

local reservation_key = "lde:reservations:" .. reservation_id

-- Defense in depth: no caller may reset an existing owner/session to pending.
if redis.call('exists', reservation_key) == 1 then
    return redis.error_reply('Reservation already exists')
end

for i = resource_start, #ARGV do
    table.insert(resources, ARGV[i])
end

-- Store basic information in a hashset
redis.call("hset", reservation_key, "status", "pending")
redis.call("hset", reservation_key, "laboratory", laboratory)
redis.call("hset", reservation_key, "metadata", reservation_metadata)
redis.call("hset", reservation_key, "queue_priority", priority)
-- Bind the request to this Redis generation: a later generation never starts it.
redis.call("hset", reservation_key, "generation", run)
if idle_timeout > 0 then
    local now = redis.call('TIME')
    local deadline = tonumber(now[1]) + tonumber(now[2]) / 1000000 + idle_timeout
    redis.call('hset', reservation_key, 'queue_idle_timeout', idle_timeout)
    redis.call('zadd', idle_index, deadline, reservation_id)
end
local fingerprint = redis.call('get', 'lde:external-request:' .. reservation_id)
if fingerprint then
    redis.call('hset', reservation_key, 'external_request_fingerprint', fingerprint)
end
redis.call("expire", reservation_key, 3600)

-- Store the reservation_id in the user reservation_ids
redis.call("sadd", "lde:users:" .. current_user .. ":reservations", reservation_id)
redis.call("expire", "lde:users:" .. current_user .. ":reservations", 3600)

-- Store each resource in the reservation resources
for i, resource in ipairs(resources) do
    redis.call("sadd", reservation_key .. ":resources", resource)
end
redis.call("expire", reservation_key .. ":resources", 3600)


-- Store in the queue of each resource the particual reservation
for i, resource in ipairs(resources) do
    local resource_base = "lde:resources:" .. resource
    local queue_base_key = resource_base .. ":queues:"

    redis.call("rpush", queue_base_key .. priority, reservation_id)
    redis.call("zadd", queue_base_key .. "priorities", priority, priority)
    redis.call("expire", queue_base_key .. priority, 3600)
    redis.call("expire", queue_base_key .. "priorities", 3600)
    redis.call("publish", resource_base .. ":channel", reservation_id)
end
return 1
