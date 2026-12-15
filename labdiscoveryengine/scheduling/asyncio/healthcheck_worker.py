import asyncio
import ast
import datetime
import logging
import math
import os
import re
import time
from typing import Optional
import aiohttp
from flask import current_app
from redis.exceptions import WatchError

from labdiscoveryengine.data import Resource, RobotcheckerHealthcheck, JsonSuccessHealthcheck, reopen_after_seconds
from labdiscoveryengine.scheduling.data import ResourceHealth
from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
from labdiscoveryengine.scheduling.asyncio.redis import aioredis_store
from labdiscoveryengine.scheduling.keys import ResourceKeys
from labdiscoveryengine.scheduling.ownership import REOPEN

from labdiscoveryengine.utils import lde_config

logger = logging.getLogger(__name__)

# Laboratories reject a start received more than 30 s after its timestamp, so two
# passing answers this far apart leave no earlier start that can still act.
FREE_SEPARATION = 60


def format_robotchecker_message(message: Optional[str]) -> Optional[str]:
    if not message:
        return None

    if not isinstance(message, str):
        return str(message)

    stripped_message = message.strip()
    try:
        parsed_message = ast.literal_eval(stripped_message)
    except Exception:
        return message

    if not isinstance(parsed_message, dict):
        return message

    detail = parsed_message.get("message") or parsed_message.get("error")
    code = parsed_message.get("code")
    if detail and code:
        return f"{detail} ({code})"
    if detail:
        return str(detail)
    if code:
        return str(code)
    return message


class ResourceHealthchecksWorker:
    """
    A healthcheck worker task represents a worker, which handles exclusively the healthchecks
    of a resource of a laboratory (or multiple laboratories).

    This means that no other process or thread elsewhere representing or managing
    this resource.
    """
    def __init__(self, resource_name):
        self.task: Optional[asyncio.Task] = None
        self.resource_name: str = resource_name
        self.resource: Resource = lde_config.resources[resource_name]
        self.minimum_time_between_checks = 30 # seconds
        self.resource_keys = ResourceKeys(resource_name)
        self.hold = None

    async def run(self):
        while True:
            try:
                if not await self.check_hold():
                    await self.check_robotchecker_health()
                await asyncio.sleep(self.minimum_time_between_checks)
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error(f"Error checking health of resource {self.resource_name}: {err}", exc_info=True)
                try:
                    if self._admission_check():
                        await self.mark_as_broken('Admission check unavailable', source="healthcheck-worker")
                    else:
                        await self.mark_as_unknown(str(err), source="healthcheck-worker")
                except Exception:
                    pass  # Redis itself may be restarting; retry on the next round.
                await asyncio.sleep(self.minimum_time_between_checks)

    async def check_hold(self) -> bool:
        """The single reopening rule. Returns True while the resource is withdrawn.

        A resource is withdrawn after any unconfirmed cleanup and at the start
        of every Redis generation. It first waits the reopen_after of its
        laboratories; then it reopens, keeping any maintenance, once its checks
        pass twice with nothing changing in between.
        """
        keys = self.resource_keys
        run_id = (await aioredis_store.info('server'))['run_id']
        verified, owner, maintenance, cycle = await aioredis_store.mget(
            keys.verified(), keys.assigned(), keys.maintenance(), keys.maintenance_cycle())
        if verified == run_id:
            self.hold = None
            return False
        if run_id != scheduler_redis.current_generation:
            return True  # The scheduler is still retiring the previous generation's work.
        if self.hold is None or (self.hold['run_id'], self.hold['owner'], self.hold['cycle']) != (run_id, owner, cycle):
            # Anything changing, including an ended maintenance, restarts the rule.
            failures = int(await aioredis_store.get(keys.failures()) or 0)
            self.hold = dict(run_id=run_id, owner=owner, cycle=cycle, since=time.monotonic(), free_since=None,
                             warned=None, failures=failures)
        if maintenance:
            # Nothing is asked to the laboratory during maintenance.
            self.hold['free_since'] = None
            await self._warn('it is under maintenance')
            return True
        wait = self._wait(self.hold['failures'])
        if wait == math.inf:
            await self._warn('its laboratory cannot report it free and its reopen_after is never')
            return True
        if time.monotonic() < self.hold['since'] + wait:
            # Nothing is asked before the wait ends, so no earlier answer can count.
            await self._warn(f"its laboratory cannot report it free; waiting {wait:g} s")
            return True
        started = time.monotonic()
        free, message = await self._confirm_free()
        now = time.monotonic()
        if not free:
            self.hold['free_since'] = None
            await self._warn(message)
            return True
        if self.hold['free_since'] is None:
            # A proof counts from when its answer arrived; the next one must be asked later.
            self.hold['free_since'] = now
            return True
        if started - self.hold['free_since'] < FREE_SEPARATION:
            return True
        gated = self._admission_check()
        result = await aioredis_store.eval(REOPEN, 1, keys.base(), run_id, owner or '', cycle or '',
                                           'admission' if gated else '')
        self.hold = None
        if result == 1:
            if self._checks():
                how = f'its checks passed twice after waiting {wait:g} s (its laboratory cannot confirm it free)'
            else:
                how = f'by time, {wait:g} + {FREE_SEPARATION} s after its withdrawal (it has no checks)'
            logger.warning('[%s] Reopened %s (previous owner: %s)', self.resource_name, how, owner or 'none')
            if not gated:
                await self.mark_as_fixed(source='laboratory-free')
            return False
        return True

    async def _warn(self, message):
        message = 'Withdrawn until its laboratory confirms it is free: ' + message
        if self.hold['warned'] != message:
            logger.error('[%s] %s', self.resource_name, message)
            self.hold['warned'] = message
        await self.mark_as_broken(message, source='laboratory-free')

    def _checks(self):
        return [check for check in self.resource.healthchecks
                if isinstance(check, (RobotcheckerHealthcheck, JsonSuccessHealthcheck))]

    def _admission_check(self):
        return any(isinstance(c, RobotcheckerHealthcheck) and c.admission_lab for c in self._checks())

    async def _confirm_free(self):
        # Its checks (for example the laboratory's /healthcheck or a robot
        # checker) must all pass, after its reopen_after.
        status, message, source = await self._collect_health(require_all=True)
        if status == ResourceHealth.states.healthy or source == 'no-robotchecker':
            return True, None
        return False, message or 'its health checks do not pass'

    def _wait(self, failures):
        """Seconds after withdrawal before any passing answer counts (math.inf: never)."""
        wait = min(300 * 2 ** (failures - 1), 3600) if failures else 0
        # Nothing proves that a session ended, so each laboratory chooses how long to wait.
        waits = [lab.reopen_after for lab in lde_config.laboratories.values() if self.resource_name in lab.resources]
        return max([wait] + (waits or [reopen_after_seconds(current_app.config.get('DEFAULT_REOPEN_AFTER'))]))

    async def check_robotchecker_health(self):
        # Some readiness endpoints deliberately fail during an owned session's
        # cleanup. Opt-in deployments must not cache that transient failure as
        # idle hardware health. WATCH detects even an acquire/release cycle that
        # occurs entirely during the HTTP checks; a before/after GET cannot.
        idle_only = any(isinstance(check, JsonSuccessHealthcheck) and check.idle_only
                        for check in self.resource.healthchecks)
        # Maintenance also excludes probing endpoints that can touch hardware.
        if await aioredis_store.exists(self.resource_keys.maintenance()):
            return
        if idle_only:
            async with aioredis_store.pipeline() as pipeline:
                try:
                    await pipeline.watch(self.resource_keys.assigned(), self.resource_keys.maintenance(),
                                         self.resource_keys.verified())
                    if (await pipeline.get(self.resource_keys.assigned()) or
                            await pipeline.get(self.resource_keys.maintenance())):
                        return  # Keep the old timestamp; do not pretend it was checked.
                    status, message, source = await self._collect_health()
                    pipeline.multi()
                    pipeline.hset(self.resource_keys.health(), mapping=self._health_mapping(status, message, source))
                    await pipeline.execute()
                except WatchError:
                    return  # Owned or changed while probing; discard the sample.
            return
        status, message, source = await self._collect_health()
        if status == ResourceHealth.states.broken:
            await self.mark_as_broken(message, source=source)
        elif status == ResourceHealth.states.healthy:
            await self.mark_as_fixed(source=source)
        else:
            await self.mark_as_unknown(message, source=source)

    async def _collect_health(self, require_all=False):
        robotchecker_healthchecks = self._checks()

        if not robotchecker_healthchecks:
            return ResourceHealth.states.unknown, None, 'no-robotchecker'

        states = []
        source = ('configured-checks' if any(isinstance(check, JsonSuccessHealthcheck)
                  for check in robotchecker_healthchecks) else 'robotchecker')
        for healthcheck in robotchecker_healthchecks:
            if isinstance(healthcheck, JsonSuccessHealthcheck):
                states.append(await self._run_json_success_healthcheck(healthcheck))
            else:
                if healthcheck.admission_lab:
                    # An active test cannot be run while a technical hold owns
                    # the resource. Only passive checks can prove it free.
                    if not require_all:
                        states.append(await self._admission_health(healthcheck))
                else:
                    states.append(await self._run_robotchecker_healthcheck(healthcheck))

        broken_states = [state for state in states if state.status == ResourceHealth.states.broken]
        if broken_states:
            message = "; ".join(
                state.message or "checker reported the resource as broken"
                for state in broken_states
            )
            return ResourceHealth.states.broken, message, source

        healthy = [state.status == ResourceHealth.states.healthy for state in states]
        passes = all(healthy) if require_all else any(healthy)
        if passes:
            return ResourceHealth.states.healthy, None, source

        messages = [state.message for state in states if state.message]
        return ResourceHealth.states.unknown, "; ".join(messages) or None, source

    async def _run_json_success_healthcheck(self, healthcheck):
        # Explicit opt-in: do not reinterpret existing generic HTTP camera/debug
        # links as scheduler gates. Only passive JSON status endpoints belong here.
        healthy = False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=healthcheck.timeout)) as session:
                async with session.get(healthcheck.url, allow_redirects=False) as response:
                    if response.status == 200:
                        payload = await response.json()
                        healthy = isinstance(payload, dict) and payload.get('success') is True
        except Exception:
            pass
        return ResourceHealth(resource=self.resource_name,
            status=ResourceHealth.states.healthy if healthy else ResourceHealth.states.broken,
            message=None if healthy else f'{healthcheck.identifier}: success was not confirmed',
            source='json-success')

    async def _admission_health(self, check):
        # Called inside the idle-only watch. A concurrent booking invalidates
        # this sample, even if it ends before the HTTP request completes.
        expected = await aioredis_store.hget(self.resource_keys.health(), 'test_sha256')
        message = 'RobotChecker result unavailable'
        try:
            timeout = aiohttp.ClientTimeout(total=check.timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(check.url, params={'token': os.environ[check.token_env]},
                                       allow_redirects=False) as response:
                    data = await response.json() if response.status == 200 else None
            if isinstance(data, dict) and data.get('found') is True:
                digest = data.get('reservation_sha256')
                if data.get('success') is False:
                    message = 'RobotChecker did not pass'
                elif data.get('success') is True:
                    if (isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest)
                            and (expected is None or digest == expected)):
                        return ResourceHealth(self.resource_name, ResourceHealth.states.healthy,
                                              source='robotchecker')
                    message = 'Awaiting the current automatic test receipt'
        except Exception:
            # The request URL may contain a private token.
            pass
        return ResourceHealth(self.resource_name, ResourceHealth.states.broken,
                              message=message, source='robotchecker')

    async def _run_robotchecker_healthcheck(self, healthcheck: RobotcheckerHealthcheck) -> ResourceHealth:
        timeout = aiohttp.ClientTimeout(total=healthcheck.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(healthcheck.url) as response:
                    if response.status != 200:
                        return ResourceHealth(
                            resource=self.resource_name,
                            status=ResourceHealth.states.unknown,
                            message=f"{healthcheck.identifier}: HTTP {response.status}",
                            source="robotchecker",
                        )
                    payload = await response.json()
        except Exception as err:
            return ResourceHealth(
                resource=self.resource_name,
                status=ResourceHealth.states.unknown,
                message=f"{healthcheck.identifier}: {err}",
                source="robotchecker",
            )

        if payload.get("found") is not True:
            return ResourceHealth(
                resource=self.resource_name,
                status=ResourceHealth.states.unknown,
                message=f"{healthcheck.identifier}: checker status not found",
                source="robotchecker",
            )

        if payload.get("success") is True:
            return ResourceHealth(
                resource=self.resource_name,
                status=ResourceHealth.states.healthy,
                source="robotchecker",
            )

        return ResourceHealth(
            resource=self.resource_name,
            status=ResourceHealth.states.broken,
            message=format_robotchecker_message(payload.get("message")) or f"{healthcheck.identifier}: checker reported failure",
            source="robotchecker",
        )

    async def mark_as_broken(self, error_message: str, source: str = "healthcheck"):
        await self._write_health(ResourceHealth.states.broken, error_message, source=source)

    async def mark_as_fixed(self, source: str = "healthcheck"):
        await self._write_health(ResourceHealth.states.healthy, None, source=source)

    async def mark_as_unknown(self, message: Optional[str] = None, source: str = "healthcheck"):
        await self._write_health(ResourceHealth.states.unknown, message, source=source)

    async def _write_health(self, status: str, message: Optional[str], source: str):
        await aioredis_store.hset(self.resource_keys.health(), mapping=self._health_mapping(status, message, source))

    @staticmethod
    def _health_mapping(status, message, source):
        return {
            "status": status,
            "message": message or "",
            "source": source,
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

    async def start(self):
        if self.task is not None:
            self.task.cancel()
            await self.task
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await self.task
            self.task = None
