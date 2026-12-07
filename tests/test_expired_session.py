import asyncio
import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
import redis.asyncio as redis

from labdiscoveryengine.configuration.exc import InvalidConfigurationValueError
from labdiscoveryengine.configuration.storage import _expired_session_recovery
from labdiscoveryengine.data import ExpiredSessionRecovery, JsonSuccessHealthcheck, Resource, RobotcheckerHealthcheck
from labdiscoveryengine.scheduling.asyncio.expired_session import CHECKER_HOLD
from labdiscoveryengine.scheduling.asyncio.healthcheck_worker import ResourceHealthchecksWorker
from labdiscoveryengine.scheduling.asyncio.processor import ResourceReservationProcessor
from labdiscoveryengine.scheduling.keys import ResourceKeys


ALLOCATE = Path(__file__).resolve().parents[1] / 'labdiscoveryengine/lua/assign_reservation_to_resource.lua'


class ExpiryConfiguration(unittest.TestCase):
    def test_expiry_is_opt_in_and_grace_defaults_to_ten_minutes(self):
        readiness = JsonSuccessHealthcheck('native', 'http://example.invalid', idle_only=True)
        checker = RobotcheckerHealthcheck('checker', 'http://example.invalid')
        settings = {'checker_laboratory': 'private', 'readiness_check': 'native', 'checker_check': 'checker'}
        self.assertIsNone(_expired_session_recovery('robot', {}, []))
        parse = _expired_session_recovery
        self.assertIsNone(parse('robot', {'expired_session_recovery': {'grace_seconds': 'infinite'}}, []).grace_seconds)
        self.assertEqual(parse('robot', {'expired_session_recovery': settings}, [readiness, checker]).grace_seconds, 600)
        for invalid in (True, -1, '600', None):
            with self.assertRaises(InvalidConfigurationValueError):
                parse('robot', {'expired_session_recovery': dict(settings, grace_seconds=invalid)}, [readiness, checker])


@unittest.skipUnless(shutil.which('redis-server'), 'Requires redis-server')
class ExpiredSessionRedis(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        socket_path = str(Path(folder.name) / 'redis.sock')
        server = subprocess.Popen(
            ['redis-server', '--port', '0', '--unixsocket', socket_path,
             '--save', '', '--appendonly', 'no', '--dir', folder.name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait, 5)
        self.addCleanup(server.terminate)
        self.store = redis.Redis(unix_socket_path=socket_path, decode_responses=True)
        self.addAsyncCleanup(self.store.aclose)
        for _ in range(50):
            try:
                await self.store.ping()
                break
            except redis.ConnectionError:
                await asyncio.sleep(.02)
        else:
            self.fail('Disposable Redis failed to start')
        self.run_id = (await self.store.info('server'))['run_id']
        self.native_idle = True
        self.native_status = 200
        self.receipt = None
        self.maintenance_during_probe = False

        async def native(_):
            if self.maintenance_during_probe:
                await self.store.set(self.keys.maintenance(), 'operator')
            return web.json_response({'success': True, 'idle': self.native_idle}, status=self.native_status)

        async def checker(_):
            return web.json_response({'found': True, 'success': True, 'reservation_sha256': self.receipt})

        app = web.Application()
        app.router.add_get('/native', native)
        app.router.add_get('/checker', checker)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        url = 'http://127.0.0.1:' + str(runner.addresses[0][1])
        readiness = JsonSuccessHealthcheck('native', url + '/native', idle_only=True)
        checker_health = RobotcheckerHealthcheck('checker', url + '/checker')
        self.resource = Resource('robot', url, 'user', 'pass', [], [], [readiness, checker_health],
                                 expired_session_recovery=ExpiredSessionRecovery(600, 'private', readiness, checker_health))
        self.worker = object.__new__(ResourceHealthchecksWorker)
        self.worker.resource_name = 'robot'
        self.worker.resource = self.resource
        self.keys = self.worker.resource_keys = ResourceKeys('robot')
        self.hold = self.keys.base() + ':recovery-hold'
        self.gate = self.keys.base() + ':expired-session-checker'
        for module in ('expired_session', 'healthcheck_worker', 'processor'):
            mock = patch('labdiscoveryengine.scheduling.asyncio.' + module + '.aioredis_store', self.store)
            mock.start()
            self.addCleanup(mock.stop)

    async def terminal(self, **fields):
        now, _ = await self.store.time()
        record = {'status': 'broken', 'reconciliation_required': '1', 'start_attempted': '1',
                  'hold_expiry_run_id': self.run_id, 'session_id': 'native-id', 'session_deadline': now - 601}
        record.update(fields)
        await self.store.set(self.keys.assigned(), 'old')
        await self.store.hset('lde:reservations:old', mapping=record)

    async def enqueue(self, name, laboratory):
        await self.store.hset('lde:reservations:' + name, mapping={
            'status': 'pending', 'metadata': '{}', 'laboratory': laboratory})
        await self.store.zadd(self.keys.base() + ':queues:priorities', {'0': 0})
        await self.store.rpush(self.keys.base() + ':queues:0', name)

    async def allocate(self, laboratory='private'):
        return await self.store.eval(ALLOCATE.read_text(), 0, 'robot', '', '', '300', laboratory)

    async def test_complete_recovery_keeps_student_queue_and_rejects_stale_pass(self):
        await self.terminal()
        await self.enqueue('student', 'public')
        await self.enqueue('checker', 'private')
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.get(self.hold), CHECKER_HOLD)
        self.assertEqual(await self.allocate(), 'checker')
        self.assertEqual(await self.store.lrange(self.keys.base() + ':queues:0', 0, -1), ['student'])
        self.receipt = hashlib.sha256(b'checker').hexdigest()
        await self.worker._check_robotchecker_health()
        self.assertTrue(await self.store.exists(self.hold))
        await self.store.hset('lde:reservations:checker', mapping={'status': 'finished', 'session_id': 'native-checker'})
        await ResourceReservationProcessor(self.resource, 'checker').deassign(None)
        self.receipt = hashlib.sha256(b'previous-check').hexdigest()
        await self.worker._check_robotchecker_health()
        self.assertIsNone(await self.allocate())
        self.receipt = hashlib.sha256(b'checker').hexdigest()
        await self.worker._check_robotchecker_health()
        self.assertFalse(await self.store.exists(self.hold, self.gate))
        self.assertEqual(await self.allocate(), 'student')

    async def test_live_sessions_grace_infinite_and_old_epoch_keep_exact_owner(self):
        now, _ = await self.store.time()
        for fields in ({'status': 'ready'}, {'session_deadline': now - 598},
                       {'hold_expiry_run_id': 'previous'}, {'session_id': '', 'initialization_deadline': now},
                       {'session_id': '', 'initialization_deadline': 'nan'}, {'hold_expiry_run_id': ''}):
            with self.subTest(fields=fields):
                await self.terminal(**fields)
                await self.worker._check_robotchecker_health()
                self.assertEqual(await self.store.get(self.keys.assigned()), 'old')
                self.assertFalse(await self.store.exists(self.hold))
        await self.terminal()
        self.worker.resource = self.resource._replace(expired_session_recovery=ExpiredSessionRecovery(None))
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.get(self.keys.assigned()), 'old')

    async def test_native_busy_and_maintenance_race_keep_exact_owner(self):
        await self.terminal()
        self.native_idle = False
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.get(self.keys.assigned()), 'old')
        self.native_idle = True
        self.maintenance_during_probe = True
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.get(self.keys.assigned()), 'old')
        self.assertEqual(await self.store.get(self.keys.maintenance()), 'operator')
        self.assertFalse(await self.store.exists(self.hold))

    async def test_native_readiness_failure_keeps_checker_queued_after_expiry(self):
        await self.terminal()
        await self.enqueue('checker', 'private')
        self.native_status = 503
        self.native_idle = False

        await self.worker._check_robotchecker_health()

        self.assertEqual(await self.store.get(self.keys.assigned()), 'old')
        self.assertFalse(await self.store.exists(self.hold, self.gate))
        self.assertIsNone(await self.allocate())
        self.assertEqual(await self.store.lrange(self.keys.base() + ':queues:0', 0, -1), ['checker'])

        self.native_status = 200
        self.native_idle = True
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.get(self.hold), CHECKER_HOLD)
        self.assertEqual(await self.allocate(), 'checker')

    async def test_recovery_only_probe_does_not_change_ordinary_health(self):
        readiness = self.resource.expired_session_recovery.readiness
        readiness.recovery_only = True
        self.native_idle = False
        self.maintenance_during_probe = True
        await self.worker._check_robotchecker_health()
        self.assertEqual(await self.store.hget(self.keys.health(), 'status'), 'healthy')
        self.assertFalse(await self.store.exists(self.keys.maintenance()))

    async def test_checker_only_generation_and_manual_hold(self):
        await self.terminal()
        await self.enqueue('checker', 'private')
        await self.worker._check_robotchecker_health()
        self.assertIsNone(await self.allocate(laboratory=''))
        self.assertIsNone(await self.allocate(laboratory='wrong-checker'))
        await self.store.hset(self.gate, 'run_id', 'previous')
        self.assertIsNone(await self.allocate())
        await self.store.hset(self.gate, 'run_id', self.run_id)
        await self.store.set(self.keys.maintenance(), 'operator')
        self.assertIsNone(await self.allocate())
        self.assertEqual(await self.store.get(self.keys.maintenance()), 'operator')
