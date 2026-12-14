-------------------------------------
-- Assign a reservation to a resource
--
-- Checks if there is any reservation
-- to be assigned and assign it (if
-- nobody else assigned it first)
--
-- Parameters:
--
-- * resource: str
-- * initialization timeout: number
-- * remaining arguments: laboratories configured to bypass resource health
-------------------------------------

-- Redis 3.2/4 require effect replication for writes after TIME. Enable it
-- before any write so assignment and expiry also replay safely from AOF.
redis.replicate_commands()

local resource = ARGV[1]
-- Validate before popping queues: a bad deployment setting must not lose work.
local initialization_timeout = tonumber(ARGV[2] or '300')
if not initialization_timeout or initialization_timeout <= 0 or
   initialization_timeout ~= initialization_timeout or initialization_timeout == math.huge then
    return redis.error_reply('Invalid initialization timeout')
end

-- Only a resource whose laboratory proved it free in this Redis generation is
-- assignable. A previous owner, even a broken one, keeps it until then.
local resource_key = 'lde:resources:' .. resource
local run_id = string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')
if redis.call('get', resource_key .. ':verified') ~= run_id or
   redis.call('exists', resource_key .. ':assigned') == 1 or
   redis.call('exists', resource_key .. ':maintenance') == 1 then
    return false
end

-- Health may have changed since admission. Read once in the same atomic
-- operation as the claim. Only trusted worker configuration can opt out.
local broken = redis.call('hget', resource_key .. ':health', 'status') == 'broken'
local bypass = {}
for i = 3, #ARGV do
    bypass[ARGV[i]] = true
end

local reservation_id = false

local priorities = redis.call("zrange", "lde:resources:" .. resource .. ":queues:priorities", 0, -1)

local function claim(id)
    local key = "lde:reservations:" .. id
    local status = redis.call("hget", key, "status")
    local metadata = redis.call("hget", key, "metadata")
    -- Shared queues can outlive individual requests. Never recreate an
    -- expired hash or claim hardware for a terminal/unowned stale entry.
    if not metadata or (status ~= "pending" and status ~= "queued" and status ~= "cancelling") then
        return false
    end
    -- A queue recovered from a previous generation never starts anything.
    if redis.call('hget', key, 'generation') ~= run_id then
        return false
    end
    local now = redis.call('TIME')
    local time = tonumber(now[1]) + tonumber(now[2]) / 1000000
    local idle_deadline = redis.call('zscore', 'lde:queue-idle-deadlines', id)
    if idle_deadline and time >= tonumber(idle_deadline) then
        -- The sweeper will finish this request even if all candidates remain blocked.
        return false
    end
    if broken and status ~= 'cancelling' and not bypass[redis.call('hget', key, 'laboratory')] then
        -- Only this resource's queue entry was popped. Other candidates may
        -- still claim it. If none remain, status already reports unavailable.
        redis.call('publish', key .. ':channel', 'recheck')
        return false
    end
    if redis.call("hsetnx", key, ":assigned", 1) == 0 then
        return false
    end
    -- Claim and retention are one atomic operation. The existing
    -- one-hour queue deadline must not expire an owned session.
    redis.call('hset', key, 'initialization_deadline', time + initialization_timeout)
    redis.call('zrem', 'lde:queue-idle-deadlines', id)
    redis.call("persist", key)
    redis.call("persist", key .. ":resources")
    redis.call("persist", "lde:external-request:" .. id)
    return true
end

-- we go queue by queue looking for tasks to do
for _, priority in ipairs(priorities) do
    local assigned = false
    while not assigned do
        reservation_id = redis.call("lpop", "lde:resources:" .. resource .. ":queues:" .. priority)
        if reservation_id == false then
            -- There was no pending reservation. Do not continue
            -- with this priority queue and go to the next one
            break
        end

        assigned = claim(reservation_id)
        if assigned then -- It was previously assigned in another queue
            -- but if it did not exist, it means that no other resource was assigned to this reservation and we will use this one
            break
        end
    end

    if assigned then
        -- we got one assigned, stop checking other queues
        break
    end
end

if reservation_id ~= false then
    redis.call("set", "lde:resources:" .. resource .. ":assigned", reservation_id)
end

return reservation_id
