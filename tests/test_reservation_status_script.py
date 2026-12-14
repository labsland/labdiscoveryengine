import socket
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import redis


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "labdiscoveryengine" / "lua" / "get_reservation_status.lua"
REDIS_SERVER = shutil.which('redis-server')
IDLE_DEADLINES = 'lde:queue-idle-deadlines'


def _find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(REDIS_SERVER, 'redis-server is required for isolated Lua tests')
class ReservationStatusLuaScriptTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.port = _find_free_port()
        cls.process = subprocess.Popen(
            [
                REDIS_SERVER,
                '--bind', '127.0.0.1',
                "--port",
                str(cls.port),
                "--save",
                "",
                "--appendonly",
                "no",
                "--dir",
                cls._tmpdir.name,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.redis = redis.Redis(host="127.0.0.1", port=cls.port, decode_responses=True)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                if cls.redis.ping():
                    break
            except redis.RedisError:
                time.sleep(0.1)
        else:
            raise RuntimeError("Temporary redis-server did not start for test_reservation_status_script")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "redis"):
            try:
                cls.redis.close()
            except Exception:
                pass
        if hasattr(cls, "process"):
            cls.process.terminate()
            cls.process.wait(timeout=10)
        if hasattr(cls, "_tmpdir"):
            cls._tmpdir.cleanup()

    def setUp(self):
        self.redis.flushdb()
        # Reservations and resources belong to this Redis generation unless a test says otherwise.
        self.run = self.redis.info('server')['run_id']
        for resource in ('robot', 'peer', 'owner', 'resource-1', 'a', 'b', 'fpga-1', 'boolean-s1i3'):
            self.redis.set(f'lde:resources:{resource}:verified', self.run)
        self.script = self.redis.register_script(SCRIPT_PATH.read_text(encoding="utf-8"))
        self.queue_wait = self.redis.register_script(SCRIPT_PATH.with_name('manage_queue_wait.lua').read_text())
        self.store_reservation = self.redis.register_script(SCRIPT_PATH.with_name('store_reservation.lua').read_text())
        self.allocate = self.redis.register_script(SCRIPT_PATH.with_name('assign_reservation_to_resource.lua').read_text())

    def test_pending_status_is_preserved_when_reservation_leaves_queue_before_hash_updates(self):
        reservation_id = "res-1"
        reservation_key = f"lde:reservations:{reservation_id}"

        self.redis.hset(reservation_key, mapping={'generation': self.run, "status": "pending", "metadata": "{}", ":assigned": "1"})
        self.redis.sadd(f"{reservation_key}:resources", "boolean-s1i3")
        self.redis.set("lde:resources:boolean-s1i3:assigned", reservation_id)

        status, external_session_id, position, url, message, assigned_resource = self.script(args=[reservation_id])

        self.assertEqual("pending", status)
        self.assertFalse(external_session_id)
        self.assertFalse(position)
        self.assertFalse(url)
        self.assertFalse(message)
        self.assertFalse(assigned_resource)

    def test_queue_position_excludes_expired_terminal_and_claimed_entries(self):
        base = 'lde:resources:robot'
        self.redis.zadd(base + ':queues:priorities', {'0': 0, '1': 1})
        self.redis.rpush(base + ':queues:0', 'expired', 'finished', 'claimed', 'waiting')
        self.redis.rpush(base + ':queues:1', 'broken', 'request')
        for identifier, status in (
            ('finished', 'finished'), ('claimed', 'pending'), ('waiting', 'pending'),
            ('broken', 'broken'), ('request', 'pending'),
        ):
            self.redis.hset('lde:reservations:' + identifier, mapping={'generation': self.run, 'status': status, 'metadata': '{}'})
        self.redis.hset('lde:reservations:claimed', ':assigned', '1')
        self.redis.sadd('lde:reservations:request:resources', 'robot')
        self.redis.set(base + ':assigned', 'old-owner')

        result = self.script(args=['request'])

        self.assertEqual(result[:3], ['queued', None, 1])
        self.assertEqual(self.redis.get(base + ':assigned'), 'old-owner')
        self.assertEqual(self.redis.llen(base + ':queues:0'), 4)

    def test_claimed_request_is_pending_even_with_an_entry_on_a_peer(self):
        key = 'lde:reservations:claimed'
        self.redis.hset(key, mapping={'generation': self.run, 'status': 'pending', 'metadata': '{}', ':assigned': '1'})
        self.redis.sadd(key + ':resources', 'owner', 'peer')
        self.redis.set('lde:resources:owner:assigned', 'claimed')
        self.redis.zadd('lde:resources:peer:queues:priorities', {'0': 0})
        self.redis.rpush('lde:resources:peer:queues:0', 'claimed')

        self.assertEqual(self.script(args=['claimed'])[:3], ['pending', None, None])

    def test_complete_unowned_request_with_no_queue_is_unavailable(self):
        key = 'lde:reservations:orphan'
        self.redis.hset(key, mapping={'generation': self.run, 'status': 'pending', 'metadata': '{}'})
        self.redis.sadd(key + ':resources', 'robot')
        self.redis.set('lde:resources:robot:assigned', 'old-owner')

        result = self.script(args=['orphan'])

        self.assertEqual(result[0], 'unavailable')
        self.assertTrue(result[4])
        self.assertEqual(self.redis.hget(key, 'status'), 'pending')
        self.assertEqual(self.redis.get('lde:resources:robot:assigned'), 'old-owner')
        # Preserve a legacy owner even if the request lacks its claim flag.
        self.redis.set('lde:resources:robot:assigned', 'orphan')
        self.assertEqual(self.script(args=['orphan'])[0], 'pending')

    def test_health_failure_after_queueing_does_not_claim_or_lose_the_other_candidate(self):
        self.store_reservation(keys=[IDLE_DEADLINES],
                               args=['pool', '{}', 'lab', 0, 'student', 120, self.run, 'robot', 'peer'])
        self.redis.hset('lde:resources:robot:health', 'status', 'broken')
        self.assertIsNone(self.allocate(args=['robot']))
        self.assertFalse(self.redis.exists('lde:resources:robot:assigned'))
        self.assertFalse(self.redis.hexists('lde:reservations:pool', 'initialization_deadline'))
        self.assertEqual(self.script(args=['pool'])[0], 'queued')
        self.assertEqual(self.allocate(args=['peer']), 'pool')
        self.assertEqual(self.redis.get('lde:resources:peer:assigned'), 'pool')
        self.assertIsNone(self.redis.zscore(IDLE_DEADLINES, 'pool'))

    def test_only_a_configured_bypass_lab_can_claim_a_broken_resource(self):
        for lab in ('ordinary', 'privileged'):
            self.store_reservation(keys=[IDLE_DEADLINES],
                                   args=[lab, '{}', lab, 0, lab, 120, self.run, 'robot'])
        self.redis.hset('lde:resources:robot:health', 'status', 'broken')
        self.assertEqual(self.allocate(args=['robot', 60, 'different', 'privileged']), 'privileged')
        self.assertEqual(self.script(args=['ordinary'])[0], 'unavailable')
        self.assertEqual(self.redis.get('lde:resources:robot:assigned'), 'privileged')
        self.assertFalse(self.redis.hexists('lde:reservations:ordinary', ':assigned'))

    def test_last_candidate_fails_while_waiting_and_does_not_resurrect(self):
        self.store_reservation(keys=[IDLE_DEADLINES],
                               args=['one', '{}', 'lab', 0, 'student', 120, self.run, 'robot'])
        self.redis.hset('lde:resources:robot:health', 'status', 'broken')
        self.assertIsNone(self.allocate(args=['robot']))
        self.assertEqual(self.script(args=['one'])[0], 'unavailable')
        self.assertFalse(self.redis.hexists('lde:reservations:one', ':assigned'))
        self.redis.hset('lde:resources:robot:health', 'status', 'healthy')
        self.assertIsNone(self.allocate(args=['robot']))
        self.assertEqual(self.queue_wait(args=['cancel', 'one']), 1)
        self.assertIsNone(self.redis.zscore(IDLE_DEADLINES, 'one'))
        self.store_reservation(keys=[IDLE_DEADLINES],
                               args=['fresh', '{}', 'lab', 0, 'student', 120, self.run, 'robot'])
        self.assertEqual(self.allocate(args=['robot']), 'fresh')

    def test_bypass_still_respects_maintenance_owner_and_generation(self):
        self.store_reservation(keys=[IDLE_DEADLINES],
                               args=['one', '{}', 'lab', 0, 'student', 120, self.run, 'robot'])
        self.redis.hset('lde:resources:robot:health', 'status', 'broken')
        for field in ('maintenance', 'assigned', 'verified'):
            key = 'lde:resources:robot:' + field
            self.redis.set(key, 'other')
            self.assertIsNone(self.allocate(args=['robot', 60, 'lab']))
            self.assertEqual(self.redis.get(key), 'other')
            self.redis.delete(key)
        self.redis.set('lde:resources:robot:verified', self.run)
        self.assertEqual(self.allocate(args=['robot', 60, 'lab']), 'one')

    def test_idle_wait_expires_across_candidates_even_when_resource_is_blocked(self):
        key = 'lde:reservations:waiting'
        owner = 'lde:resources:robot:assigned'
        self.redis.set(owner, 'broken-owner')
        self.redis.set('lde:resources:peer:maintenance', 'operator')
        self.store_reservation(keys=[IDLE_DEADLINES], args=['waiting', '{}', 'lab', 0, 'student', 120, '', 'robot', 'peer'])
        self.store_reservation(keys=[IDLE_DEADLINES], args=['next', '{}', 'lab', 0, 'student', 120, '', 'robot'])
        now = self.redis.time()[0]
        self.assertAlmostEqual(self.redis.zscore(IDLE_DEADLINES, 'waiting'), now + 120, delta=2)
        self.redis.zadd(IDLE_DEADLINES, {'waiting': now - 1})

        self.assertEqual(self.queue_wait(args=['sweep']), 1)

        self.assertEqual(self.redis.lrange('lde:resources:robot:queues:0', 0, -1), ['next'])
        self.assertFalse(self.redis.exists('lde:resources:peer:queues:0'))
        self.assertEqual(self.script(args=['waiting'])[0], 'finished')
        self.assertGreater(self.redis.ttl(key), 3500)
        self.assertEqual(self.redis.get(owner), 'broken-owner')
        self.assertEqual(self.redis.get('lde:resources:peer:maintenance'), 'operator')
        self.assertIsNone(self.redis.zscore(IDLE_DEADLINES, 'waiting'))
        self.assertEqual(self.queue_wait(args=['sweep']), 0)

    def test_idle_deadline_and_claim_each_win_in_their_own_order(self):
        for identifier in ('already-expired', 'claimed-first'):
            self.store_reservation(keys=[IDLE_DEADLINES], args=[identifier, '{}', 'lab', 0, 'student', 120, '', 'robot'])
        self.redis.zadd(IDLE_DEADLINES, {'already-expired': self.redis.time()[0] - 1})

        self.assertEqual(self.allocate(args=['robot']), 'claimed-first')
        self.assertIsNone(self.redis.zscore(IDLE_DEADLINES, 'claimed-first'))
        self.assertEqual(self.queue_wait(args=['sweep']), 1)
        self.assertEqual(self.script(args=['already-expired'])[0], 'finished')
        self.assertFalse(self.redis.hexists('lde:reservations:already-expired', ':assigned'))
        self.assertEqual(self.redis.get('lde:resources:robot:assigned'), 'claimed-first')
        self.assertEqual(self.redis.ttl('lde:reservations:claimed-first'), -1)
        self.assertEqual(self.queue_wait(args=['cancel', 'claimed-first']), 1)
        self.assertEqual(self.script(args=['claimed-first'])[0], 'cancelling')

    def test_a_request_admitted_before_a_restart_is_never_queued_after_it(self):
        for generation in ('0' * 40, ''):  # admitted by an older Redis run; legacy callers pass ''
            stored = self.store_reservation(keys=[IDLE_DEADLINES],
                                            args=[generation or 'current', '{}', 'lab', 0, 'student', 120, generation, 'robot'])
            self.assertEqual(stored, 0 if generation else 1)
        self.assertFalse(self.redis.exists('lde:reservations:' + '0' * 40))
        self.assertEqual(self.redis.lrange('lde:resources:robot:queues:0', 0, -1), ['current'])
        self.assertEqual(self.redis.zrange(IDLE_DEADLINES, 0, -1), ['current'])
        self.assertEqual(self.redis.smembers('lde:users:student:reservations'), {'current'})
        self.assertEqual(self.store_reservation(args=['same', '{}', 'lab', 0, 'student', self.run, 'robot']), 1)

    def test_deadlines_are_written_once_and_only_by_the_owner(self):
        from labdiscoveryengine.scheduling.ownership import TRANSITION
        base, key = 'lde:resources:robot', 'lde:reservations:owner'
        transition = self.redis.register_script(TRANSITION)
        self.redis.set(base + ':assigned', 'owner')
        self.redis.hset(key, 'generation', self.run)
        keys = [base, key, key + ':channel']
        self.assertEqual(transition(keys=keys, args=[self.run, 'owner', 'once', 'session_deadline', '10']), 1)
        self.assertEqual(transition(keys=keys, args=[self.run, 'owner', 'once', 'session_deadline', '20']), 1)
        self.assertEqual(self.redis.hget(key, 'session_deadline'), '10')
        self.redis.delete(key)
        self.redis.set(base + ':assigned', 'next')  # a stale processor never recreates the hash
        self.assertEqual(transition(keys=keys, args=[self.run, 'owner', 'once', 'deadline_expired', 'x']), 0)
        self.assertFalse(self.redis.exists(key))

    def test_scripts_that_read_the_run_id_replicate_their_effects(self):
        # Redis < 5 replays scripts verbatim from the AOF, under the next run ID.
        from labdiscoveryengine.scheduling import ownership
        sources = [path.read_text() for path in SCRIPT_PATH.parent.glob('*.lua')]
        sources += [ownership.TRANSITION, ownership.REOPEN]
        for source in sources:
            if "'INFO'" in source:
                self.assertLess(source.find('redis.replicate_commands()'), source.find("'INFO'"))
                self.assertNotEqual(source.find('redis.replicate_commands()'), -1)

    def test_idle_index_compatibility_and_stale_entries(self):
        self.store_reservation(args=['legacy', '{}', 'lab', 0, 'student', '', 'robot'])
        self.store_reservation(keys=[IDLE_DEADLINES], args=['disabled', '{}', 'lab', 0, 'student', 0, '', 'robot'])
        with self.assertRaises(redis.ResponseError):
            self.store_reservation(keys=[IDLE_DEADLINES], args=['invalid', '{}', 'lab', 0, 'student', -1, '', 'robot'])
        self.assertFalse(self.redis.exists('lde:reservations:invalid'))
        self.assertEqual(self.redis.lrange('lde:resources:robot:queues:0', 0, -1), ['legacy', 'disabled'])
        self.assertFalse(self.redis.exists(IDLE_DEADLINES))

        self.redis.zadd(IDLE_DEADLINES, {'missing': 0, 'legacy': 0})
        # A legacy owner whose claim flag is missing must never be treated as abandoned.
        self.redis.set('lde:resources:robot:assigned', 'legacy')
        self.assertEqual(self.queue_wait(args=['sweep']), 2)
        self.assertFalse(self.redis.exists(IDLE_DEADLINES, 'lde:reservations:missing'))
        self.assertEqual(self.redis.hget('lde:reservations:legacy', 'status'), 'pending')
        self.assertEqual(self.redis.get('lde:resources:robot:assigned'), 'legacy')

    def test_authenticated_http_poll_renews_until_deadline_and_cannot_revive_wait(self):
        from unittest.mock import patch
        from tests.views.test_external import ExternalTestCase
        from labdiscoveryengine.scheduling.sync import web_api

        ExternalTestCase.setUpClass()
        self.addCleanup(ExternalTestCase.tearDownClass)
        case = ExternalTestCase()
        # Disabled by default; deployments that want it (ILB) configure it explicitly.
        with patch.dict(case.app.config, RESERVATION_QUEUE_IDLE_TIMEOUT=120), \
                patch.object(web_api, 'redis_store', self.redis), \
                patch.object(web_api, 'is_mongo_active', return_value=False), \
                patch.dict(web_api.sync_lua_scripts._SCRIPT_INSTANCES):
            web_api.sync_lua_scripts.initialize_web_lua_scripts()
            payload = dict(laboratory='dummy', resources=['fpga-1'], userIdentifier='student',
                           backUrl='https://example.invalid')
            created = case.client.post('/external/v1/reservations/', json=payload, headers=case._auth_headers())
            self.assertEqual(created.status_code, 200)
            identifier = created.json['reservation_id']
            path = '/external/v1/reservations/' + identifier
            now = self.redis.time()[0]
            near_deadline = now + 5
            self.redis.zadd(IDLE_DEADLINES, {identifier: near_deadline})

            self.assertEqual(case.client.get(path).status_code, 401)
            self.assertIsNone(web_api.get_reservation_status('other-account', identifier))
            self.assertEqual(web_api.sync_lua_scripts.get_reservation_status(identifier).status, 'queued')
            self.assertEqual(self.redis.zscore(IDLE_DEADLINES, identifier), near_deadline)
            response = case.client.get(path, headers=case._auth_headers())
            self.assertEqual(response.json['status'], 'queued')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertGreater(self.redis.zscore(IDLE_DEADLINES, identifier), now + 100)

            self.redis.zadd(IDLE_DEADLINES, {identifier: now - 1})
            expired = case.client.get(path, headers=case._auth_headers())
            self.assertEqual(expired.json['status'], 'finished')
            self.assertIn('expired', expired.json['message'])
            self.assertIsNone(self.redis.zscore(IDLE_DEADLINES, identifier))
            self.assertFalse(self.redis.exists('lde:resources:fpga-1:queues:0'))

    def test_unassigned_cancel_finishes_without_releasing_another_owner(self):
        key = 'lde:reservations:waiting'
        self.redis.hset(key, mapping={'generation': self.run, 'status':'queued', 'metadata':'{}'})
        self.redis.sadd(key+':resources', 'resource-1')
        self.redis.set('lde:resources:resource-1:assigned', 'active-owner')
        self.assertEqual(self.queue_wait(args=['cancel', 'waiting']), 1)
        self.assertEqual(self.redis.hget(key, 'status'), 'finished')
        self.assertEqual(self.redis.get('lde:resources:resource-1:assigned'), 'active-owner')

    def test_cancel_after_assignment_preserves_owner_and_requests_cleanup(self):
        key='lde:reservations:owned'
        self.redis.hset(key,mapping={'generation': self.run, 'status':'pending', ':assigned':'1'})
        self.redis.sadd(key+':resources','resource-1')
        self.redis.set('lde:resources:resource-1:assigned','owned')
        self.queue_wait(args=['cancel', 'owned'])
        self.assertEqual(self.redis.hget(key,'status'),'cancelling')
        self.assertEqual(self.redis.get('lde:resources:resource-1:assigned'),'owned')

    def test_uncertain_or_missing_ownership_evidence_never_fast_finishes(self):
        for extra, resource_set, resource_owner in [({'start_attempted':'1'},True,False),({'session_id':'unknown'},True,False),({},False,False),({},True,True)]:
            self.redis.flushdb();key='lde:reservations:uncertain'
            self.redis.hset(key,mapping=dict(generation=self.run,status='pending',**extra))
            if resource_set:self.redis.sadd(key+':resources','resource-1')
            if resource_owner:self.redis.set('lde:resources:resource-1:assigned','uncertain')
            self.queue_wait(args=['cancel', 'uncertain'])
            self.assertEqual(self.redis.hget(key,'status'),'cancelling')

    def test_cancel_cannot_revive_terminal_state_or_create_missing_hash(self):
        for state in ('finished','broken','unavailable'):
            key='lde:reservations:'+state;self.redis.hset(key,'status',state)
            self.queue_wait(args=['cancel', state])
            self.assertEqual(self.redis.hget(key,'status'),state)
        self.assertEqual(self.queue_wait(args=['cancel', 'missing']),0)
        self.assertFalse(self.redis.exists('lde:reservations:missing'))

    def test_cancel_wins_before_allocation_without_claiming_hardware(self):
        key='lde:reservations:waiting';self.redis.hset(key,mapping={'generation': self.run, 'status':'pending','metadata':'{}'})
        self.redis.sadd(key+':resources','resource-1')
        self.redis.zadd('lde:resources:resource-1:queues:priorities',{'normal':0})
        self.redis.rpush('lde:resources:resource-1:queues:normal','waiting')
        self.queue_wait(args=['cancel', 'waiting'])
        assign=self.redis.register_script((ROOT/'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        self.assertFalse(assign(args=['resource-1']))
        self.assertFalse(self.redis.exists('lde:resources:resource-1:assigned'))

    def test_quarantined_owner_blocks_next_allocation(self):
        assign = self.redis.register_script((ROOT / 'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        self.redis.set('lde:resources:resource-1:assigned', 'old-owner')
        self.redis.zadd('lde:resources:resource-1:queues:priorities', {'normal': 0})
        self.redis.rpush('lde:resources:resource-1:queues:normal', 'next-request')
        self.assertFalse(assign(args=['resource-1']))
        self.assertEqual(self.redis.lrange('lde:resources:resource-1:queues:normal', 0, -1), ['next-request'])
        self.assertEqual(self.redis.get('lde:resources:resource-1:assigned'), 'old-owner')

    def test_new_assignment_does_not_expire_into_reallocation(self):
        assign = self.redis.register_script((ROOT / 'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        self.redis.zadd('lde:resources:resource-1:queues:priorities', {'normal': 0})
        self.redis.rpush('lde:resources:resource-1:queues:normal', 'request-1')
        self.redis.hset('lde:reservations:request-1',mapping={'generation': self.run, 'status':'pending','metadata':'{}'})
        self.assertEqual(assign(args=['resource-1']), 'request-1')
        self.assertEqual(self.redis.ttl('lde:resources:resource-1:assigned'), -1)

    def test_expired_and_terminal_queue_entries_are_skipped_without_ghost_hashes(self):
        assign=self.redis.register_script((ROOT/'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        self.redis.zadd('lde:resources:resource-1:queues:priorities', {'normal':0})
        self.redis.rpush('lde:resources:resource-1:queues:normal','expired','finished','valid')
        self.redis.hset('lde:reservations:finished',mapping={'generation': self.run, 'status':'finished','metadata':'{}'})
        self.redis.hset('lde:reservations:valid',mapping={'generation': self.run, 'status':'pending','metadata':'{}'})
        self.assertEqual(assign(args=['resource-1']),'valid')
        self.assertFalse(self.redis.exists('lde:reservations:expired'))
        self.assertFalse(self.redis.hexists('lde:reservations:finished',':assigned'))

    def test_claim_persists_metadata_and_cleanup_reinstates_retention(self):
        import asyncio
        import json
        from unittest.mock import patch
        from tests.test_async_processor_cleanup import build_processor, processor_module
        from labdiscoveryengine.scheduling.sync import web_api
        store=self.redis; processor=build_processor(); key=processor.reservation_keys.base()
        processor.generation=self.run
        store.hset(key,mapping={'generation': self.run, 'status':'queued','metadata':json.dumps({'user_identifier':'owner'})})
        store.expire(key,1)
        store.sadd(key+':resources','resource-1'); store.expire(key+':resources',1)
        claim_key='lde:external-request:'+processor.reservation_id
        store.setex(claim_key,60,'fingerprint')
        store.zadd('lde:resources:resource-1:queues:priorities',{'normal':0})
        store.rpush('lde:resources:resource-1:queues:normal',processor.reservation_id)
        assign=store.register_script((ROOT/'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        self.assertEqual(assign(args=['resource-1']),processor.reservation_id)
        self.assertEqual(store.ttl(key),-1); self.assertEqual(store.ttl(key+':resources'),-1)
        self.assertEqual(store.ttl(claim_key),-1)
        # Admission remains controllable after the independent user index expires.
        with patch.object(web_api, 'redis_store', store), patch.dict(web_api.sync_lua_scripts._SCRIPT_INSTANCES):
            web_api.sync_lua_scripts.initialize_web_lua_scripts()
            self.assertTrue(web_api._owns_reservation('owner',processor.reservation_id))
            self.assertFalse(web_api._owns_reservation('other',processor.reservation_id))
            self.assertFalse(web_api.cancel_reservation('other',processor.reservation_id))
            self.assertTrue(web_api.cancel_reservation('owner',processor.reservation_id))
        self.assertEqual(store.hget(key,'status'),'cancelling')
        class Adapter:
            async def eval(self,*args): return store.eval(*args)
        with patch.object(processor_module,'aioredis_store',Adapter()):
            asyncio.run(processor.deassign(None))
        self.assertFalse(store.exists(processor.resource_keys.assigned()))
        self.assertGreater(store.ttl(key),3500)
        self.assertGreater(store.ttl(key+':resources'),3500)
        self.assertGreater(store.ttl(claim_key),604700)

    def test_valid_request_is_exclusive_across_pool_resources(self):
        assign=self.redis.register_script((ROOT/'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
        key='lde:reservations:pooled'
        self.redis.hset(key,mapping={'generation': self.run, 'status':'pending','metadata':'{}'})
        for resource in ('a','b'):
            self.redis.zadd('lde:resources:'+resource+':queues:priorities',{'normal':0})
            self.redis.rpush('lde:resources:'+resource+':queues:normal','pooled')
        self.assertEqual(assign(args=['a']),'pooled')
        self.assertFalse(assign(args=['b']))
        self.assertFalse(self.redis.exists('lde:resources:b:assigned'))

    def test_status_reports_actual_assignment_not_candidate(self):
        self.redis.hset('lde:reservations:ready-1', mapping=dict(generation=self.run,status='ready',resource='resource-2',url='https://lab.invalid'))
        result=self.script(args=['ready-1'])
        self.assertEqual(result[5], 'resource-2')

    def test_atomic_replay_claim_excludes_competing_admissions_and_old_hashes(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from labdiscoveryengine.views import external
        with patch.object(external,'redis_store',self.redis):
            with ThreadPoolExecutor(max_workers=8) as workers:
                outcomes=list(workers.map(lambda _: external.claim_external_request('race','fingerprint'),range(16)))
            self.assertEqual(outcomes.count(1),1)
            self.assertEqual(outcomes.count(0),15)
            self.assertEqual(external.claim_external_request('race','different'),-1)
            self.redis.hset('lde:reservations:old',mapping={'generation': self.run, 'status':'broken','metadata':'old'})
            self.assertEqual(external.claim_external_request('old','new'),-2)
            self.assertEqual(self.redis.hget('lde:reservations:old','metadata'),'old')

    def test_real_external_late_replay_does_not_reset_owned_state(self):
        import asyncio
        import json
        from unittest.mock import patch
        from tests.views.test_external import ExternalTestCase
        from labdiscoveryengine.views import external
        from labdiscoveryengine.scheduling.sync import web_api
        from labdiscoveryengine.scheduling.asyncio import processor as pm
        from labdiscoveryengine.utils import lde_config
        from labdiscoveryengine.scheduling.data import ReservationRequest
        store=self.redis
        ExternalTestCase.setUpClass()
        case=ExternalTestCase()
        old_scripts=web_api.sync_lua_scripts._SCRIPT_INSTANCES.copy()
        try:
            with patch.object(external,'redis_store',store),patch.object(web_api,'redis_store',store),patch.object(web_api,'is_mongo_active',return_value=False):
                web_api.sync_lua_scripts.initialize_web_lua_scripts()
                body=dict(laboratory='dummy',resources=['fpga-1'],userIdentifier='tester',backUrl='https://offline.invalid',requestId='late-replay-123456789')
                first=case.client.post('/external/v1/reservations/',json=body,headers=case._auth_headers())
                self.assertEqual(first.status_code,200)
                identifier=first.json['reservation_id'];key='lde:reservations:'+identifier
                claim_key='lde:external-request:'+identifier
                assign=store.register_script((ROOT/'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text())
                self.assertEqual(assign(args=['fpga-1']),identifier)
                self.assertEqual(store.ttl(claim_key),-1)
                store.hset(key,mapping=dict(generation=self.run,status='ready',session_id='original-session',resource='fpga-1',url='https://offline.invalid',start_attempted='1'))
                # Simulate an old deployment's expired seven-day replay key.
                store.pexpire(claim_key,1);time.sleep(.02)
                for payload,expected in ((body,200),(dict(body,userIdentifier='different'),409)):
                    result=case.client.post('/external/v1/reservations/',json=payload,headers=case._auth_headers())
                    self.assertEqual(result.status_code,expected)
                    self.assertEqual(store.hget(key,'status'),'ready')
                    self.assertEqual(store.ttl(key),-1)
                # Defense in depth even if some other caller bypasses HTTP claim.
                with self.assertRaises(redis.ResponseError):
                    web_api.sync_lua_scripts.store_reservation(ReservationRequest.fromdict(json.loads(store.hget(key,'metadata'))))
                class Adapter:
                    def __getattr__(self,name):
                        async def method(*a,**k): return getattr(store,name)(*a,**k)
                        return method
                class Lab:
                    starts=0
                    finished=[]
                    async def __aenter__(self): return self
                    async def __aexit__(self,*a): pass
                    async def start(self,request): self.starts+=1; raise AssertionError('Second start')
                    async def get_should_finish(self,session): return -1
                    async def finish(self,session): self.finished.append(session);return -1
                processor=pm.ResourceReservationProcessor(lde_config.resources['fpga-1'],identifier);lab=Lab()
                with patch.object(pm,'aioredis_store',Adapter()),patch.object(pm,'is_mongo_active',return_value=False),patch.object(processor,'get_client',return_value=lab):
                    asyncio.run(processor.process())
                self.assertEqual(lab.starts,0)
                self.assertEqual(lab.finished,['original-session'])
                self.assertFalse(store.exists('lde:resources:fpga-1:assigned'))
        finally:
            web_api.sync_lua_scripts._SCRIPT_INSTANCES=old_scripts
            ExternalTestCase.tearDownClass()
