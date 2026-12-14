------------------------------------------
-- Retrieve the status of a reservation
--
-- arguments: reservation_id
--
-- return:
-- status, external_session_id, position, url
--
------------------------------------------

-- Redis 3.2/4 require effect replication for writes after TIME. Enable it
-- before any write so assignment and expiry also replay safely from AOF.
redis.replicate_commands()

local reservation_id = ARGV[1]

local external_session_id = nil
local position = nil
local url = nil
local message = nil

local reservation_key = "lde:reservations:" .. reservation_id

local status = redis.call("hget", reservation_key, "status")
message = redis.call("hget", reservation_key, "message")

-- Sessions and queues are never recovered across Redis generations.
if status and status ~= 'finished' and status ~= 'broken' and status ~= 'unavailable' and
   redis.call('hget', reservation_key, 'generation') ~= string.match(redis.call('INFO', 'server'), 'run_id:(%x+)') then
    return {'broken', false, false, false, 'Laboratory restarted; please reserve again', false}
end

-- Deadlines terminate the user-facing session, never the hardware lease.
-- Keep a separate durable marker so a late worker reply cannot revive it,
-- and so a live processor can still finish the known backend session safely.
local expired = redis.call('hget', reservation_key, 'deadline_expired')
if not expired and status and status ~= 'finished' and status ~= 'broken' and status ~= 'unavailable' then
    local field = 'session_deadline'
    if status == 'pending' or status == 'queued' or status == 'initializing' then
        field = 'initialization_deadline'
    end
    local raw = redis.call('hget', reservation_key, field)
    if not raw and field == 'session_deadline' then
        field = 'initialization_deadline'
        raw = redis.call('hget', reservation_key, field)
    end
    if raw then
        local deadline = tonumber(raw)
        local now = redis.call('TIME')
        if not deadline or deadline ~= deadline or deadline == math.huge or
           tonumber(now[1]) + tonumber(now[2]) / 1000000 >= deadline then
            expired = field
            redis.call('hsetnx', reservation_key, 'deadline_expired', expired)
            redis.call('publish', reservation_key .. ':channel', 'deadline-expired')
        end
    end
end
if expired then
    local resource = redis.call('hget', reservation_key, 'resource') or false
    if expired == 'session_deadline' and redis.call('hexists', reservation_key, 'reconciliation_required') == 0 then
        -- An expired, known session can finish normally. Never publish its URL again.
        local deadline = tonumber(redis.call('hget', reservation_key, 'session_deadline'))
        local session_id = redis.call('hget', reservation_key, 'session_id')
        if deadline and deadline > 0 and deadline < math.huge and session_id and session_id ~= '' then
            if status == 'finished' then
                return {'finished', false, false, false, false, resource}
            elseif status == 'ready' or status == 'finishing' or status == 'cancelling' then
                return {'finishing', false, false, false, false, resource}
            end
        end
    end
    return {'broken', false, false, false, 'Session time limit reached; please reserve again', resource}
end

local assigned_resource = redis.call("hget", reservation_key, "resource")

if status == "pending" or status == "queued" then
    -- Allocation records the claim before the processor publishes initialization.
    -- A leftover entry on another candidate does not put the claim back in line.
    if redis.call('hexists', reservation_key, ':assigned') == 1 then
        return {'pending', false, false, false, message or false, assigned_resource or false}
    end

    local resources = redis.call("smembers", reservation_key .. ":resources")
    local min_position = nil

    for _, resource in ipairs(resources) do
        local resource_queues = redis.call("zrange", "lde:resources:" .. resource .. ":queues:priorities", 0, -1)
        local total_position = 0
        local found = false

        for _, priority in ipairs(resource_queues) do
            local queue = redis.call("lrange", "lde:resources:" .. resource .. ":queues:" .. priority, 0, -1)
            for _, res_id in ipairs(queue) do
                if res_id == reservation_id then
                    found = true
                    break
                end
                -- Match the allocator's claim predicate without mutating the queue.
                local entry = redis.call('hmget', 'lde:reservations:' .. res_id, 'status', 'metadata', ':assigned')
                if entry[2] and not entry[3] and
                   (entry[1] == 'pending' or entry[1] == 'queued' or entry[1] == 'cancelling') then
                    total_position = total_position + 1
                end
            end
            if found then
                break
            end
        end

        if found and (min_position == nil or total_position < min_position) then
            min_position = total_position
        end
    end

    if min_position then
        position = min_position
        status = "queued"
    else
        -- Report exhausted candidates only for a complete request with no evidence of
        -- a start or owner. Preserve ambiguous legacy records for reconciliation.
        if #resources > 0 and redis.call('hexists', reservation_key, 'metadata') == 1 and
           redis.call('hexists', reservation_key, 'start_attempted') == 0 and
           redis.call('hexists', reservation_key, 'session_id') == 0 and not assigned_resource then
            for _, resource in ipairs(resources) do
                if redis.call('get', 'lde:resources:' .. resource .. ':assigned') == reservation_id then
                    return {'pending', false, false, false, message or false, false}
                end
            end
            return {'unavailable', false, false, false, 'No resource remains available. Please reserve again.', false}
        end
        status = "pending"
    end

elseif status == "ready" or status == "cancelling" or status == "finishing" then
    external_session_id = redis.call("hget", reservation_key, "session_id")
    if status == "ready" then
        url = redis.call("hget", reservation_key, "url")
    end
end


return { status or false, external_session_id or false, position or false, url or false, message or false, assigned_resource or false }
