import asyncio
import ast
import datetime
import logging
import math
import uuid
from pathlib import Path
from typing import Optional
import aiohttp
from redis.exceptions import WatchError

from labdiscoveryengine.data import Resource, RobotcheckerHealthcheck, JsonSuccessHealthcheck
from labdiscoveryengine.scheduling.data import ResourceHealth
from labdiscoveryengine.scheduling.asyncio.redis import aioredis_store
from labdiscoveryengine.scheduling.keys import ResourceKeys

from labdiscoveryengine.utils import lde_config

logger = logging.getLogger(__name__)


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

    async def run(self):
        while True:
            try:
                await self.check_robotchecker_health()
                await asyncio.sleep(self.minimum_time_between_checks)
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error(f"Error checking health of resource {self.resource_name}: {err}", exc_info=True)
                await self.mark_as_unknown(str(err), source="healthcheck-worker")
                await asyncio.sleep(self.minimum_time_between_checks)

    async def check_robotchecker_health(self):
        from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
        from labdiscoveryengine.scheduling.maintenance import BEGIN_PROBE, END_PROBE, CHECK_PROBE
        from labdiscoveryengine.scheduling.serial_recovery import save, read_probe_journals
        if self.resource_name not in scheduler_redis.maintenance_resources:
            return await self._check_robotchecker_health()
        # Serial maintenance must yield to an already running hardware probe.
        # No TTL: cancellation/crash uncertainty must not imply it is safe to
        # reopen the transport. A stale probe requires operator reconciliation.
        owner = uuid.uuid4().hex
        epoch = scheduler_redis.maintenance_run_id
        base = self.resource_keys.base()
        folder = scheduler_redis.maintenance_state_dir
        if any(s['resource'] == self.resource_name and s['phase'] == 'running'
               for s in read_probe_journals(folder)):
            return
        acquired = await aioredis_store.eval(BEGIN_PROBE, 1, base, owner, epoch)
        if not acquired:
            return
        journal = Path(folder) / (self.resource_name + '.probe')
        state = dict(resource=self.resource_name, owner=owner, phase='running')
        # fsync before sending any HTTP. Redis rollback cannot erase evidence
        # that a backend may still be handling this request.
        save(journal, state)
        if not await aioredis_store.eval(CHECK_PROBE, 1, base, owner, epoch):
            return  # Intent survives; never send HTTP under a new/lost epoch.
        self._probe_transport_uncertain = False
        try:
            result = await self._check_robotchecker_health()
        except BaseException:
            # A canceled request may still be executing at the backend.
            raise
        else:
            if not self._probe_transport_uncertain:
                save(journal, dict(state, phase='closed'))
                await aioredis_store.eval(END_PROBE, 1, base, owner)
            return result

    async def _check_robotchecker_health(self):
        policy = getattr(self.resource, 'expired_session_recovery', None)
        if policy is not None and policy.grace_seconds is not None:
            from labdiscoveryengine.scheduling.asyncio.expired_session import check_expired_session
            await check_expired_session(self)
        # Some readiness endpoints deliberately fail during an owned session's
        # cleanup. Opt-in deployments must not cache that transient failure as
        # idle hardware health. WATCH detects even an acquire/release cycle that
        # occurs entirely during the HTTP checks; a before/after GET cannot.
        idle_only = any(isinstance(check, JsonSuccessHealthcheck) and check.idle_only and not check.recovery_only
                        for check in self.resource.healthchecks)
        # Maintenance also excludes probing endpoints that can touch hardware.
        if await aioredis_store.exists(self.resource_keys.maintenance(), self.resource_keys.base() + ':recovery-hold'):
            return
        if getattr(self.resource, 'recover_rejected_starts', False) and await self._check_rejected_owner():
            return
        if idle_only:
            async with aioredis_store.pipeline() as pipeline:
                try:
                    await pipeline.watch(self.resource_keys.assigned(), self.resource_keys.maintenance(),
                                         self.resource_keys.base() + ':recovery-hold')
                    if (await pipeline.get(self.resource_keys.assigned()) or
                            await pipeline.get(self.resource_keys.maintenance()) or
                            await pipeline.get(self.resource_keys.base() + ':recovery-hold')):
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

    async def _check_rejected_owner(self):
        """Keep the original owner throughout the probe; release only that terminal attempt."""
        base = self.resource_keys.base()
        owner_key = self.resource_keys.assigned()
        count_key = base + ':rejected-start-count'
        async with aioredis_store.pipeline() as pipe:
            try:
                await pipe.watch(owner_key, count_key, self.resource_keys.maintenance(),
                                 base + ':recovery-hold', base + ':recovery-epoch', 'lde:running')
                owner = await pipe.get(owner_key)
                if not owner:
                    return False
                reservation = 'lde:reservations:' + owner
                await pipe.watch(reservation)
                fields = await pipe.hgetall(reservation)
                if fields.get('start_failure') != 'rejected' or not fields.get('rejection_run_id'):
                    return False
                if (fields.get('status') != 'broken' or fields.get('reconciliation_required') != '1'
                        or fields.get('start_attempted') != '1' or fields.get('session_id') or fields.get('url')
                        or fields.get('recovery_interrupted') or fields.get('deadline_expired')
                        or await pipe.exists(self.resource_keys.maintenance(), base + ':recovery-hold')):
                    return False
                epoch = await pipe.get(base + ':recovery-epoch')
                if epoch != fields.get('recovery_epoch') or (epoch and await pipe.get('lde:running') != 'true'):
                    return False
                if (await pipe.info('server'))['run_id'] != fields['rejection_run_id']:
                    return False
                count = int(await pipe.get(count_key) or 0)
                cooldown = (300, 900, 1800, 21600)[min(count, 3)]
                deadline = float(fields.get('session_deadline', 'nan'))
                if not math.isfinite(deadline) or not fields.get('rejection_time'):
                    return True
                now, _ = await pipe.time()
                if now < max(deadline + 120, int(fields['rejection_time']) + cooldown):
                    return True
                status, message, source = await self._collect_health(require_all=True)
                first_ok = int(fields.get('rejection_probe_ok_at', 0))
                # Never combine an old success with a probe after a long interruption.
                release = status == ResourceHealth.states.healthy and 30 <= now - first_ok <= 120 and first_ok > 0
                pipe.multi()
                pipe.hset(self.resource_keys.health(), mapping=self._health_mapping(status, message, source))
                if status != ResourceHealth.states.healthy:
                    pipe.hdel(reservation, 'rejection_probe_ok_at')
                elif not first_ok or now - first_ok > 120 or now < first_ok:
                    pipe.hset(reservation, 'rejection_probe_ok_at', now)
                if release:
                    pipe.delete(owner_key)
                    pipe.incr(count_key)
                    pipe.hdel(reservation, 'reconciliation_required')
                    pipe.expire(reservation, 3600)
                    pipe.expire(reservation + ':resources', 3600)
                    pipe.expire('lde:external-request:' + owner, 604800)
                    pipe.publish(self.resource_keys.channel(), 'rejected-start-recovered')
                await pipe.execute()
                if release:
                    logger.info('[%s] Reopened after rejected reservation %s and a successful probe',
                                self.resource_name, owner)
            except WatchError:
                pass  # The observed ownership/maintenance state changed during the probe.
        return True

    async def _collect_health(self, require_all=False):
        robotchecker_healthchecks = [
            healthcheck
            for healthcheck in self.resource.healthchecks
            if isinstance(healthcheck, (RobotcheckerHealthcheck, JsonSuccessHealthcheck))
            and (require_all or not getattr(healthcheck, 'recovery_only', False))
        ]

        if not robotchecker_healthchecks:
            return ResourceHealth.states.unknown, None, 'no-robotchecker'

        states = []
        source = ('configured-checks' if any(isinstance(check, JsonSuccessHealthcheck)
                  for check in robotchecker_healthchecks) else 'robotchecker')
        for healthcheck in robotchecker_healthchecks:
            if isinstance(healthcheck, JsonSuccessHealthcheck):
                states.append(await self._run_json_success_healthcheck(healthcheck))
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

    async def _run_json_success_healthcheck(self, healthcheck, *, require_idle=False):
        # Explicit opt-in: do not reinterpret existing generic HTTP camera/debug
        # links as scheduler gates. Only passive JSON status endpoints belong here.
        healthy = False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=healthcheck.timeout)) as session:
                async with session.get(healthcheck.url, allow_redirects=False) as response:
                    if response.status == 200:
                        payload = await response.json()
                        healthy = isinstance(payload, dict) and payload.get('success') is True
                        if healthy and require_idle:
                            healthy = payload.get('idle') is True
        except Exception:
            self._probe_transport_uncertain = True
        return ResourceHealth(resource=self.resource_name,
            status=ResourceHealth.states.healthy if healthy else ResourceHealth.states.broken,
            message=None if healthy else f'{healthcheck.identifier}: success was not confirmed',
            source='json-success')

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
            self._probe_transport_uncertain = True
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
