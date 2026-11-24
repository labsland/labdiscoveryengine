"""Exercise cold reconciliation, public admission, and owner fencing with real Redis."""
import shutil
import subprocess
import time
import unittest

from redis.exceptions import ConnectionError
from unittest.mock import patch

from labdiscoveryengine.recovery.cold_start import GENERATION_KEY, reconcile, release_verified
from labdiscoveryengine.scheduling.sync.web_api import SyncLuaScripts, sync_lua_scripts
from labdiscoveryengine.scheduling.redis_scripts import ScriptNames
from tests.test_maintenance_redis import ASSIGN, MaintenanceRedis
from tests.views import test_external


@unittest.skipUnless(shutil.which('redis-server'), 'Requires disposable Redis')
class ColdStartRedis(unittest.TestCase):
    setUpClass = classmethod(test_external.ExternalTestCase.setUpClass.__func__)
    tearDownClass = classmethod(test_external.ExternalTestCase.tearDownClass.__func__)
    _auth_headers = test_external.ExternalTestCase._auth_headers
    tearDown = MaintenanceRedis.tearDown

    def setUp(self):
        MaintenanceRedis.setUp(self)
        self.run_id = self.r.info('server')['run_id']
        self.first = 'fpga-1'
        self.second = 'fpga-2'
        self.resources = [self.first, self.second]
        for mock in (patch.dict(self.app.config, COLD_START_RECOVERY=True),
                     patch('labdiscoveryengine.views.external.redis_store', self.r),
                     patch('labdiscoveryengine.scheduling.sync.web_api.redis_store', self.r),
                     patch.dict(sync_lua_scripts._SCRIPT_INSTANCES, clear=True)):
            mock.start()
            self.addCleanup(mock.stop)
        sync_lua_scripts.initialize_web_lua_scripts()

    def prepare(self):
        reconcile(self.r, self.run_id, self.resources)
        self.r.set('lde:running', 'true')

    def post(self, identifier, generation):
        return self.client.post('/external/v1/reservations/', headers=self._auth_headers(), json={
            'laboratory': 'dummy', 'resources': [self.first],
            'userIdentifier': 'tester', 'backUrl': 'https://example.invalid',
            'requestId': identifier, 'requestGeneration': generation,
        })

    def test_one_verified_board_returns_while_the_other_keeps_its_owner(self):
        request = 'lde:reservations:queued-before-crash'
        self.r.hset(request, mapping={'status': 'queued', 'metadata': '{}'})
        for name in self.resources:
            self.r.zadd(f'lde:resources:{name}:queues:priorities', {'1': 1})
            self.r.rpush(f'lde:resources:{name}:queues:1', 'queued-before-crash')
        self.r.set('lde:resources:fpga-2:assigned', 'possibly-active')
        self.r.hset('lde:reservations:possibly-active', mapping={'status': 'ready'})
        self.prepare()
        self.assertFalse(release_verified(self.r, self.run_id, self.second, None))
        self.assertTrue(release_verified(self.r, self.run_id, self.first, None))
        self.assertEqual(self.r.get('lde:resources:fpga-2:assigned'), 'possibly-active')
        self.assertEqual(self.r.ttl('lde:reservations:possibly-active'), -1)
        self.assertEqual(self.r.hget(request, 'status'), 'broken')
        self.assertIsNone(self.r.eval(ASSIGN, 0, self.first, self.run_id))
        self.assertIsNone(self.r.eval(ASSIGN, 0, self.second, self.run_id))
        created = self.post('new-after-crash-1234', self.run_id)
        self.assertEqual(created.status_code, 200, created.get_json())
        reservation = created.get_json()['reservation_id']
        self.assertEqual(self.r.eval(ASSIGN, 0, self.first, self.run_id), reservation)
        self.assertFalse(reconcile(self.r, self.run_id, self.resources))
        self.assertEqual(self.r.get('lde:resources:fpga-1:assigned'), reservation)

    def test_stale_request_rejected_after_real_redis_restart_and_empty_store(self):
        self.prepare()
        self.assertTrue(release_verified(self.r, self.run_id, self.first, None))
        request_id = 'same-portal-request-123'
        self.assertEqual(self.post(request_id, self.run_id).status_code, 200)
        previous_run = self.run_id
        self.proc.kill()
        self.proc.wait(timeout=5)
        self.r.connection_pool.disconnect()
        port = self.r.connection_pool.connection_kwargs['port']
        self.proc = subprocess.Popen(['redis-server', '--bind', '127.0.0.1', '--port', str(port),
                                      '--dir', self.tmp.name, '--save', '', '--appendonly', 'no'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                self.run_id = self.r.info('server')['run_id']
                break
            except ConnectionError:
                time.sleep(.02)
        else:
            self.fail('Private Redis never came back')
        self.assertNotEqual(previous_run, self.run_id)
        self.assertFalse(self.r.exists(GENERATION_KEY))
        closed = self.client.get('/external/v1/', headers=self._auth_headers())
        self.assertEqual(closed.status_code, 503)
        self.prepare()
        self.assertTrue(release_verified(self.r, self.run_id, self.first, None))
        old = self.post(request_id, previous_run)
        self.assertEqual(old.status_code, 409, old.get_json())
        self.assertEqual(old.get_json()['code'], 'stale-request-generation')
        self.assertEqual(self.r.keys('lde:external-request:*'), [])
        # The new generation may also arrive after the API's initial check.
        # Neither a late claim nor late queue insertion can touch this store.
        from labdiscoveryengine.views.external import claim_external_request
        self.assertEqual(claim_external_request(request_id, 'previous', previous_run), -3)
        self.assertEqual(SyncLuaScripts()._run_lua_script(
            ScriptNames.store_reservation, keys=[GENERATION_KEY],
            args=[request_id, '{}', 'dummy', 1, 'tester', previous_run, self.first]), 0)
        self.assertFalse(self.r.exists('lde:reservations:' + request_id))
        self.assertEqual(self.post('fresh-portal-request-123', self.run_id).status_code, 200)
