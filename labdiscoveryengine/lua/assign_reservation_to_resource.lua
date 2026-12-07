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
-------------------------------------

-- Redis 3.2/4 require effect replication for writes after TIME. Enable it
-- before any write so assignment and expiry also replay safely from AOF.
redis.replicate_commands()

local resource = ARGV[1]
-- Validate before popping queues: a bad deployment setting must not lose work.
local initialization_timeout = tonumber(ARGV[4] or '300')
if not initialization_timeout or initialization_timeout <= 0 or
   initialization_timeout ~= initialization_timeout or initialization_timeout == math.huge then
    return redis.error_reply('Invalid initialization timeout')
end

-- Managed recovery deployments bind admission to the Redis process whose
-- durable maintenance journals were reconciled at worker startup. A Redis
-- restart must not admit work from an older AOF snapshot before reconciliation.
if ARGV[2] and ARGV[2] ~= '' then
    local run_id = string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')
    if run_id ~= ARGV[2] or redis.call('get', 'lde:running') ~= 'true' then
        return false
    end
end

-- Ownership survives uncertain startup/cleanup and worker restart. Never pop
-- another queue while this physical resource is assigned, even if its previous
-- reservation is marked broken. Only verified cleanup may release the marker.
if redis.call("exists", "lde:resources:" .. resource .. ":assigned") == 1 or
   redis.call("exists", "lde:resources:" .. resource .. ":maintenance") == 1 then
    return false
end

-- Recovery is independent of maintenance: neither mechanism may clear the other.
local resource_key = 'lde:resources:' .. resource
local hold = redis.call('get', resource_key .. ':recovery-hold')
local checker_laboratory = false
if hold then
    if hold ~= 'expired-session-checker' or (ARGV[3] and ARGV[3] ~= '') or
       redis.call('exists', resource_key .. ':recovery-epoch') == 1 then return false end
    local gate = resource_key .. ':expired-session-checker'
    local run_id = string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')
    if redis.call('hget', gate, 'run_id') ~= run_id then return false end
    checker_laboratory = redis.call('hget', gate, 'laboratory')
    if not checker_laboratory or checker_laboratory ~= ARGV[5] then return false end
end
if redis.call('exists','lde:resources:' .. resource .. ':recovery-epoch') == 1 and
   (not ARGV[3] or ARGV[3] == '') then return false end
if ARGV[3] and ARGV[3] ~= '' then
    if redis.call('get', 'lde:resources:' .. resource .. ':recovery-epoch') ~= ARGV[3] then
        return false
    end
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
    local now = redis.call('TIME')
    local time = tonumber(now[1]) + tonumber(now[2]) / 1000000
    local idle_deadline = redis.call('zscore', 'lde:queue-idle-deadlines', id)
    if idle_deadline and time >= tonumber(idle_deadline) then
        -- The sweeper will finish this request even if all candidates remain blocked.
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

if checker_laboratory then
    -- Preserve student queue entries and use the same atomic claim for the checker.
    for _, priority in ipairs(priorities) do
        local queue = resource_key .. ':queues:' .. priority
        for _, id in ipairs(redis.call('lrange', queue, 0, -1)) do
            if redis.call('hget', 'lde:reservations:' .. id, 'laboratory') == checker_laboratory and claim(id) then
                redis.call('lrem', queue, 1, id)
                redis.call('set', resource_key .. ':assigned', id)
                return id
            end
        end
    end
    return false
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
    if ARGV[3] and ARGV[3] ~= '' then
        redis.call('hset', 'lde:reservations:' .. reservation_id, 'recovery_epoch', ARGV[3])
    end
    redis.call("set", "lde:resources:" .. resource .. ":assigned", reservation_id)
end

return reservation_id
