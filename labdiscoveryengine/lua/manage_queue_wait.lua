-- Finish an abandoned or explicitly cancelled wait without acquiring a resource.
redis.replicate_commands()

local idle_index = 'lde:queue-idle-deadlines'
local action = ARGV[1]
local id = ARGV[2]

local function unassigned_resources(key, reservation_id)
    local count = redis.call('scard', key .. ':resources')
    if count == 0 or count > 1000 or
       redis.call('hexists', key, ':assigned') == 1 or
       redis.call('hexists', key, 'start_attempted') == 1 or
       redis.call('hexists', key, 'session_id') == 1 or
       redis.call('hexists', key, 'resource') == 1 then
        return nil
    end
    local resources = redis.call('smembers', key .. ':resources')
    for _, resource in ipairs(resources) do
        if redis.call('get', 'lde:resources:' .. resource .. ':assigned') == reservation_id then
            return nil
        end
    end
    return resources
end

local function finish_wait(key, reservation_id, resources, abandoned)
    local priority = redis.call('hget', key, 'queue_priority')
    if priority then
        for _, resource in ipairs(resources) do
            redis.call('lrem', 'lde:resources:' .. resource .. ':queues:' .. priority, 0, reservation_id)
        end
    end
    redis.call('hset', key, 'status', 'finished')
    if abandoned then
        redis.call('hset', key, 'message', 'Reservation expired while waiting. Please reserve again.')
    end
    redis.call('zrem', idle_index, reservation_id)
    redis.call('publish', key .. ':channel', 'finished')
end

local function expire_wait(reservation_id)
    local key = 'lde:reservations:' .. reservation_id
    local state = redis.call('hget', key, 'status')
    if state == 'pending' or state == 'queued' then
        local resources = unassigned_resources(key, reservation_id)
        if resources then
            finish_wait(key, reservation_id, resources, true)
            return 1
        end
    end
    redis.call('zrem', idle_index, reservation_id)
    return 0
end

if action == 'cancel' then
    local key = 'lde:reservations:' .. id
    local state = redis.call('hget', key, 'status')
    redis.call('zrem', idle_index, id)
    if not state then return 0 end
    if state == 'finished' or state == 'broken' or state == 'unavailable' then return 1 end
    if state == 'pending' or state == 'queued' or state == 'cancelling' then
        local resources = unassigned_resources(key, id)
        if resources then
            finish_wait(key, id, resources, false)
            return 1
        end
    end
    redis.call('hset', key, 'status', 'cancelling')
    redis.call('publish', key .. ':channel', 'cancelling')
    return 1
end

if action == 'poll' then
    local deadline = redis.call('zscore', idle_index, id)
    if not deadline then return 0 end
    local now = redis.call('TIME')
    local time = tonumber(now[1]) + tonumber(now[2]) / 1000000
    if time >= tonumber(deadline) then return expire_wait(id) end
    local key = 'lde:reservations:' .. id
    local state = redis.call('hget', key, 'status')
    local timeout = tonumber(redis.call('hget', key, 'queue_idle_timeout'))
    if timeout and (state == 'pending' or state == 'queued') and
       redis.call('hexists', key, ':assigned') == 0 then
        redis.call('zadd', idle_index, time + timeout, id)
    else
        redis.call('zrem', idle_index, id)
    end
    return 0
end

if action == 'sweep' then
    local now = redis.call('TIME')
    local time = tonumber(now[1]) + tonumber(now[2]) / 1000000
    local expired = redis.call('zrangebyscore', idle_index, '-inf', time, 'LIMIT', 0, 64)
    for _, reservation_id in ipairs(expired) do
        expire_wait(reservation_id)
    end
    return #expired
end

return redis.error_reply('Unknown queue wait action')
