"""Real WATCH semantics on a disposable Redis, never a configured deployment."""
import asyncio
import math
import shutil
import socket
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import redis.asyncio as redis
from labdiscoveryengine.data import JsonSuccessHealthcheck, RobotcheckerHealthcheck
from labdiscoveryengine.scheduling.keys import ResourceKeys
from labdiscoveryengine.scheduling.asyncio.healthcheck_worker import ResourceHealthchecksWorker


@unittest.skipUnless(shutil.which('redis-server'), 'Requires disposable redis-server')
class IdleHealthRedisTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder=tempfile.TemporaryDirectory()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        self.process=subprocess.Popen(['redis-server','--port',str(port),'--bind','127.0.0.1',
            '--dir',self.folder.name,'--save','','--appendonly','no'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.store=redis.Redis(port=port,decode_responses=True)
        for _ in range(100):
            try:await self.store.ping();break
            except redis.ConnectionError:await asyncio.sleep(.02)
        else:raise AssertionError('Disposable Redis failed to start')
        self.worker=object.__new__(ResourceHealthchecksWorker)
        self.worker.resource_name='board-1';self.worker.resource_keys=ResourceKeys('board-1')
        self.worker.resource=SimpleNamespace(healthchecks=[JsonSuccessHealthcheck('ready','http://unused.invalid',idle_only=True)])
        await self.store.hset(self.worker.resource_keys.health(),mapping={'status':'healthy','checked_at':'original'})
        self.mock=patch('labdiscoveryengine.scheduling.asyncio.healthcheck_worker.aioredis_store',self.store)
        self.mock.start()

    async def asyncTearDown(self):
        self.mock.stop()
        await self.store.aclose()
        self.process.terminate();self.process.wait(timeout=5);self.folder.cleanup()

    async def test_quarantined_owner_preserves_health_and_timestamp(self):
        await self.store.set(self.worker.resource_keys.assigned(),'quarantined-owner')
        self.worker._collect_health=AsyncMock()
        await self.worker.check_robotchecker_health()
        self.worker._collect_health.assert_not_called()
        self.assertEqual(await self.store.hgetall(self.worker.resource_keys.health()),{'status':'healthy','checked_at':'original'})

    async def test_complete_ownership_cycle_during_probe_discards_stale_failure(self):
        async def probe():
            await self.store.set(self.worker.resource_keys.assigned(),'owner')
            await self.store.delete(self.worker.resource_keys.assigned())
            return 'broken','cleanup in progress','configured-checks'
        self.worker._collect_health=probe
        await self.worker.check_robotchecker_health()
        self.assertEqual(await self.store.hgetall(self.worker.resource_keys.health()),{'status':'healthy','checked_at':'original'})

    async def test_real_idle_failure_still_blocks(self):
        self.worker._collect_health=AsyncMock(return_value=('broken','offline','configured-checks'))
        await self.worker.check_robotchecker_health()
        self.assertEqual(await self.store.hget(self.worker.resource_keys.health(),'status'),'broken')
        self.assertEqual(await self.store.hget(self.worker.resource_keys.health(),'message'),'offline')

    async def test_maintenance_preserves_health_without_probe(self):
        await self.store.set(self.worker.resource_keys.maintenance(), 'owner')
        self.worker._collect_health=AsyncMock()
        await self.worker.check_robotchecker_health()
        self.worker._collect_health.assert_not_called()
        self.assertEqual(await self.store.hgetall(self.worker.resource_keys.health()),{'status':'healthy','checked_at':'original'})

    async def test_maintenance_cycle_during_probe_discards_stale_sample(self):
        async def probe():
            await self.store.set(self.worker.resource_keys.maintenance(), 'owner')
            await self.store.delete(self.worker.resource_keys.maintenance())
            return 'healthy', None, 'configured-checks'
        self.worker._collect_health=probe
        await self.worker.check_robotchecker_health()
        self.assertEqual(await self.store.hgetall(self.worker.resource_keys.health()),{'status':'healthy','checked_at':'original'})

    # The single reopening rule: a withdrawn resource returns only after its
    # laboratory reports it free twice, far enough apart, with nothing changed.

    async def withdrawn(self, owner=None, answers=None, **record):
        """Withdraw board-1 in the current generation, with a controlled clock and laboratory."""
        from labdiscoveryengine.scheduling.asyncio import healthcheck_worker, redis as scheduler_redis
        run_id = (await self.store.info('server'))['run_id']
        self.now = 1000.0
        self.answers = answers if answers is not None else []
        for patcher in (patch.object(scheduler_redis, 'current_generation', run_id),
                        patch.object(healthcheck_worker, 'time', SimpleNamespace(monotonic=lambda: self.now))):
            patcher.start(); self.addCleanup(patcher.stop)
        self.worker.hold = None
        self.worker.resource = SimpleNamespace(healthchecks=[
            JsonSuccessHealthcheck('native-idle', 'http://unused.invalid', idle_only=True, recovery_only=True)])

        self.slow = 0

        async def answer(check, require_idle):
            self.assertTrue(require_idle)
            self.asked = getattr(self, 'asked', 0) + 1
            self.now += self.slow  # the answer arrives this much later
            return SimpleNamespace(status=self.answers.pop(0) if self.answers else 'healthy')
        self.worker._run_json_success_healthcheck = answer
        if owner:
            await self.store.set(self.worker.resource_keys.assigned(), owner)
            await self.store.hset('lde:reservations:' + owner, mapping=dict(record, generation=run_id))
        return run_id

    async def check_at(self, now, answer='healthy'):
        self.now = now
        self.answers[:] = [answer]  # the laboratory's answer if it is asked at this time
        return await self.worker.check_hold()

    async def test_held_owner_reopens_after_two_separated_free_answers(self):
        keys = self.worker.resource_keys
        run_id = await self.withdrawn('old', status='ready', reconciliation_required='1', session_id='s')
        self.assertTrue(await self.check_at(1000))
        self.assertTrue(await self.check_at(1059))
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertFalse(await self.check_at(1060))
        self.assertIsNone(await self.store.get(keys.assigned()))
        self.assertEqual(await self.store.get(keys.verified()), run_id)
        self.assertEqual(await self.store.hget('lde:reservations:old', 'status'), 'broken')
        self.assertGreater(await self.store.ttl('lde:reservations:old'), 0)
        self.assertEqual(await self.store.get(keys.failures()), '1')
        self.assertEqual(await self.store.hget(keys.health(), 'status'), 'healthy')
        # Verified: the ordinary health path runs again.
        self.assertFalse(await self.worker.check_hold())

    async def test_a_slow_answer_counts_from_its_arrival(self):
        keys = self.worker.resource_keys
        await self.withdrawn('old', status='broken', reconciliation_required='1')
        self.slow = 55
        self.assertTrue(await self.check_at(1000))  # asked at 1000, answered at 1055
        self.slow = 0
        self.assertTrue(await self.check_at(1114))  # asked only 59 s after that answer
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertFalse(await self.check_at(1115))
        self.assertIsNone(await self.store.get(keys.assigned()))

    def without_native_idle(self, checks, laboratories, config=None):
        """board-1 answers only its ordinary checks, as queued by check_at."""
        from labdiscoveryengine.scheduling.asyncio import healthcheck_worker
        for patcher in (patch.object(healthcheck_worker, 'lde_config', SimpleNamespace(laboratories=laboratories)),
                        patch.object(healthcheck_worker, 'current_app', SimpleNamespace(config=config or {}))):
            patcher.start(); self.addCleanup(patcher.stop)
        self.worker.resource = SimpleNamespace(healthchecks=checks)
        self.collected = 0

        async def collect(require_all):
            self.assertTrue(require_all)
            self.collected += 1
            self.now += self.slow
            status = self.answers.pop(0) if self.answers else 'healthy'
            return status, None if status == 'healthy' else 'robot: down', 'robotchecker'
        if checks:
            self.worker._collect_health = collect

    def robot(self, **reopen_after):
        from labdiscoveryengine.data import RobotcheckerHealthcheck
        self.without_native_idle([RobotcheckerHealthcheck('robot', 'http://unused.invalid')], {
            name: SimpleNamespace(reopen_after=seconds, resources=['board-1']) for name, seconds in reopen_after.items()})

    async def test_without_native_idle_any_owner_is_released_after_reopen_after(self):
        keys = self.worker.resource_keys
        run_id = await self.withdrawn('old', status='broken', reconciliation_required='1')
        self.without_native_idle([RobotcheckerHealthcheck('robot', 'http://unused.invalid')], {
            'short': SimpleNamespace(reopen_after=300, resources=['board-1']),
            'long': SimpleNamespace(reopen_after=900, resources=['board-2', 'board-1']),
            'unrelated': SimpleNamespace(reopen_after=math.inf, resources=['board-2'])})
        self.assertTrue(await self.check_at(1000))
        self.assertIn('its laboratory cannot report it free; waiting 900 s',
                      await self.store.hget(keys.health(), 'message'))
        self.slow = 5  # an answer arriving after the wait never counts if it was asked before
        self.assertTrue(await self.check_at(1899))
        self.assertEqual(self.collected, 0)  # nothing is asked before the wait ends
        self.slow = 0
        self.assertTrue(await self.check_at(1900, 'broken'))
        self.assertIn('robot: down', await self.store.hget(keys.health(), 'message'))
        self.assertTrue(await self.check_at(1950))
        self.assertTrue(await self.check_at(2009))
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertFalse(await self.check_at(2010))
        self.assertIsNone(await self.store.get(keys.assigned()))
        self.assertEqual(await self.store.get(keys.verified()), run_id)
        self.assertEqual(await self.store.get(keys.failures()), '1')

    async def test_without_native_idle_or_laboratories_the_default_is_600_seconds(self):
        keys = self.worker.resource_keys
        run_id = await self.withdrawn()  # a new generation; nobody owned it
        self.without_native_idle([], {})
        self.assertTrue(await self.check_at(1000))
        self.assertIn('waiting 600 s', await self.store.hget(keys.health(), 'message'))
        self.assertTrue(await self.check_at(1600))
        self.assertTrue(await self.check_at(1659))
        self.assertFalse(await self.check_at(1660))
        self.assertEqual(await self.store.get(keys.verified()), run_id)

    async def test_reopen_after_zero_needs_only_the_two_checks(self):
        keys = self.worker.resource_keys
        await self.withdrawn('old', status='ready')  # recovered from an earlier generation
        self.robot(lab=0)
        self.assertTrue(await self.check_at(1000))
        self.assertTrue(await self.check_at(1059))
        self.assertFalse(await self.check_at(1060))
        self.assertIsNone(await self.store.get(keys.assigned()))

    async def test_reopen_after_never_keeps_it_withdrawn_without_asking(self):
        keys = self.worker.resource_keys
        await self.withdrawn('old', status='broken', reconciliation_required='1')
        self.robot(lab=300, strict=math.inf)
        for now in (1000, 5000, 90000):
            self.assertTrue(await self.check_at(now))
        self.assertEqual(self.collected, 0)
        self.assertIn('its reopen_after is never', await self.store.hget(keys.health(), 'message'))
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertIsNone(await self.store.get(keys.verified()))

    async def test_a_proof_from_before_a_maintenance_never_counts(self):
        keys = self.worker.resource_keys
        await self.withdrawn('old', status='broken')
        self.assertTrue(await self.check_at(1000))
        await self.store.incr(keys.maintenance_cycle())  # maintenance began and ended in between
        self.assertTrue(await self.check_at(1060))
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertFalse(await self.check_at(1120))
        self.assertIsNone(await self.store.get(keys.assigned()))

    async def test_busy_or_silent_laboratory_restarts_the_count(self):
        keys = self.worker.resource_keys
        await self.withdrawn('old', status='broken', reconciliation_required='1')
        self.assertTrue(await self.check_at(1000))
        self.assertTrue(await self.check_at(1061, 'broken'))
        self.assertEqual(await self.store.hget(keys.health(), 'status'), 'broken')
        self.assertIn('has not reported it free', await self.store.hget(keys.health(), 'message'))
        self.assertTrue(await self.check_at(1100, 'unknown'))
        self.assertTrue(await self.check_at(1200))
        self.assertTrue(await self.check_at(1259))
        self.assertEqual(await self.store.get(keys.assigned()), 'old')
        self.assertFalse(await self.check_at(1260))
        self.assertIsNone(await self.store.get(keys.assigned()))

    async def test_maintenance_keeps_a_free_resource_withdrawn_with_a_warning(self):
        from labdiscoveryengine.scheduling.ownership import REOPEN
        keys = self.worker.resource_keys
        run_id = await self.withdrawn()
        await self.store.set(keys.maintenance(), 'operator')
        for now in (1000, 1100, 1200):
            self.assertTrue(await self.check_at(now))
        self.assertEqual(getattr(self, 'asked', 0), 0)  # the laboratory is not even asked
        self.assertIn('under maintenance', await self.store.hget(keys.health(), 'message'))
        self.assertIsNone(await self.store.get(keys.verified()))
        # Maintenance acquired between the last answer and the release also wins.
        self.assertEqual(await self.store.eval(REOPEN, 1, keys.base(), run_id, ''), -1)
        await self.store.delete(keys.maintenance())
        self.assertTrue(await self.check_at(1300))
        self.assertFalse(await self.check_at(1360))
        self.assertEqual(await self.store.get(keys.maintenance()), None)

    async def test_release_is_bound_to_the_observed_owner_and_generation(self):
        from labdiscoveryengine.scheduling.ownership import REOPEN
        keys = self.worker.resource_keys
        run_id = await self.withdrawn('old', status='broken')
        self.assertTrue(await self.check_at(1000))
        await self.store.set(keys.assigned(), 'other')  # anything changing restarts the count
        self.assertTrue(await self.check_at(1060))
        self.assertEqual(await self.store.get(keys.assigned()), 'other')
        for generation, owner in ((run_id, 'old'), ('0' * 40, 'other')):
            self.assertEqual(await self.store.eval(REOPEN, 1, keys.base(), generation, owner), 0)
        self.assertEqual(await self.store.get(keys.assigned()), 'other')
        self.assertIsNone(await self.store.get(keys.verified()))

    async def test_failing_again_after_reopening_waits_longer(self):
        keys = self.worker.resource_keys
        await self.store.set(keys.failures(), 2)
        await self.withdrawn('old', status='broken', reconciliation_required='1')
        self.assertTrue(await self.check_at(1000))
        self.assertTrue(await self.check_at(1061))
        self.assertIn('waiting 600 s', await self.store.hget(keys.health(), 'message'))
        self.assertTrue(await self.check_at(1600))
        self.assertFalse(await self.check_at(1660))
        self.assertEqual(await self.store.get(keys.failures()), '3')

    async def test_previous_generation_work_is_retired_before_any_answer_counts(self):
        from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
        await self.withdrawn('old', status='ready')
        await self.store.set(self.worker.resource_keys.verified(), '0' * 40)  # verified by an older Redis
        with patch.object(scheduler_redis, 'current_generation', 'previous'):
            for now in (1000, 1100):
                self.assertTrue(await self.check_at(now))
        self.assertEqual(getattr(self, 'asked', 0), 0)  # the laboratory was not even asked
        self.assertEqual(await self.store.get(self.worker.resource_keys.assigned()), 'old')
