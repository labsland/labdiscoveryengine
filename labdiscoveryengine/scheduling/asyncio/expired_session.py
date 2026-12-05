"""Transfer an expired terminal assignment to the designated checker."""

import asyncio
import hashlib
import logging
import math

import aiohttp
from redis.exceptions import WatchError

from labdiscoveryengine.scheduling.asyncio.redis import aioredis_store
from labdiscoveryengine.scheduling.data import ResourceHealth

logger = logging.getLogger(__name__)
CHECKER_HOLD = 'expired-session-checker'


async def check_expired_session(worker):
    policy = worker.resource.expired_session_recovery
    keys = worker.resource_keys
    base = keys.base()
    gate = base + ':expired-session-checker'
    hold = base + ':recovery-hold'
    async with aioredis_store.pipeline() as pipe:
        try:
            await pipe.watch(keys.assigned(), keys.maintenance(), hold, gate, base + ':recovery-epoch')
            if await pipe.exists(keys.maintenance(), base + ':recovery-epoch'):
                return
            owner, hold_value = await pipe.mget(keys.assigned(), hold)
            if hold_value and hold_value != CHECKER_HOLD:
                return
            if owner:
                await _transfer_to_checker(worker, pipe, owner, gate, hold, hold_value)
            elif hold_value == CHECKER_HOLD:
                await _accept_checker_pass(worker, pipe, policy, gate, hold)
        except WatchError:
            pass


async def _transfer_to_checker(worker, pipe, owner, gate, hold, hold_value):
    policy = worker.resource.expired_session_recovery
    keys = worker.resource_keys
    reservation = 'lde:reservations:' + owner
    await pipe.watch(reservation)
    record = await pipe.hgetall(reservation)
    if (record.get('status') != 'broken' or record.get('reconciliation_required') != '1'
            or record.get('start_attempted') != '1' or not record.get('hold_expiry_run_id')):
        return
    run_id = (await pipe.info('server'))['run_id']
    if record['hold_expiry_run_id'] != run_id:
        return
    if hold_value:
        current_gate = await pipe.hgetall(gate)
        if (current_gate.get('run_id') != run_id or current_gate.get('laboratory') != policy.checker_laboratory
                or record.get('laboratory') != policy.checker_laboratory):
            return

    try:
        deadlines = [float(record['session_deadline'])]
        if not record.get('session_id'):
            deadlines.append(float(record['initialization_deadline']))
    except (KeyError, ValueError):
        return
    sec, usec = await pipe.time()
    if (any(not math.isfinite(deadline) or deadline <= 0 for deadline in deadlines)
            or sec + usec / 1e6 - max(deadlines) < policy.grace_seconds):
        return
    readiness = await worker._run_json_success_healthcheck(policy.readiness, require_idle=True)
    if readiness.status != ResourceHealth.states.healthy:
        return

    pipe.multi()
    pipe.set(hold, CHECKER_HOLD)
    pipe.delete(gate)
    pipe.hset(gate, mapping={'laboratory': policy.checker_laboratory, 'run_id': run_id})
    pipe.hset(reservation, 'expired_session_recovery', 'checker-pending')
    pipe.hdel(reservation, 'reconciliation_required')
    pipe.expire(reservation, 3600)
    pipe.expire(reservation + ':resources', 3600)
    pipe.expire('lde:external-request:' + owner, 604800)
    pipe.delete(keys.assigned())
    pipe.publish(keys.channel(), 'expired-session-checker')
    await pipe.execute()
    logger.info('[%s] Expired session transferred to checker-only admission', worker.resource_name)


async def _accept_checker_pass(worker, pipe, policy, gate, hold):
    state = await pipe.hgetall(gate)
    completed = state.get('completed')
    if (not completed or state.get('laboratory') != policy.checker_laboratory
            or state.get('run_id') != (await pipe.info('server'))['run_id']):
        return
    digest = hashlib.sha256(completed.encode()).hexdigest()
    try:
        timeout = aiohttp.ClientTimeout(total=policy.checker.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(policy.checker.url, allow_redirects=False) as response:
                if response.status != 200:
                    return
                result = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return
    if (not isinstance(result, dict) or result.get('found') is not True
            or result.get('success') is not True or result.get('reservation_sha256') != digest):
        return
    readiness = await worker._run_json_success_healthcheck(policy.readiness, require_idle=True)
    if readiness.status != ResourceHealth.states.healthy:
        return
    pipe.multi()
    pipe.hset(worker.resource_keys.health(), mapping=worker._health_mapping(
        ResourceHealth.states.healthy, None, 'expired-session-checker'))
    pipe.delete(gate, hold)
    pipe.publish(worker.resource_keys.channel(), 'expired-session-recovered')
    await pipe.execute()
    logger.info('[%s] Checker verified recovery', worker.resource_name)
