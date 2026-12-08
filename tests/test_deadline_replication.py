"""Run with Redis 4 and current Redis on PATH; no shared server is used."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

import redis

LUA = Path(__file__).resolve().parents[1] / 'labdiscoveryengine/lua'


@unittest.skipUnless(shutil.which('redis-server'), 'redis-server required')
class DeadlineReplication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='lde-deadline-aof-')
        self.addCleanup(self.tmp.cleanup)
        self.server = None
        self.store = None
        self.addCleanup(self.stop)
        self.socket = str(Path(self.tmp.name) / 'redis.sock')
        self.start()

    def start(self):
        self.server = subprocess.Popen(
            ['redis-server', '--port', '0', '--unixsocket', self.socket,
             '--save', '', '--appendonly', 'yes', '--appendfsync', 'always',
             '--dir', self.tmp.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.store = redis.Redis(unix_socket_path=self.socket, decode_responses=True)
        for _ in range(100):
            try:
                if self.store.ping():
                    return
            except redis.ConnectionError:
                time.sleep(.02)
        self.fail('Private Redis failed to start')

    def stop(self):
        if self.store is not None:
            self.store.close()
            self.store = None
        if self.server is not None:
            self.server.terminate()
            self.server.wait(timeout=5)
            self.server = None

    def script(self, name, args):
        return self.store.eval((LUA / name).read_text(), 0, *args)

    def test_claim_expiry_and_restart_follow_the_generation(self):
        r = self.store
        key = 'lde:reservations:test'
        resource = 'lde:resources:test'
        run_id = r.info('server')['run_id']
        r.hset(key, mapping={'status': 'pending', 'metadata': '{}', 'generation': run_id})
        r.expire(key, 3600)
        r.sadd(key + ':resources', 'test')
        r.expire(key + ':resources', 3600)
        r.set('lde:external-request:test', 'fingerprint', ex=3600)
        r.zadd(resource + ':queues:priorities', {'normal': 0})
        r.rpush(resource + ':queues:normal', 'test')
        # Nothing is assigned until the laboratory proved the resource free.
        self.assertIsNone(self.script('assign_reservation_to_resource.lua', ['test']))
        r.set(resource + ':verified', run_id)
        # Omitted timeout exercises the established 300-second default.
        before = r.time()[0]
        self.assertEqual(self.script('assign_reservation_to_resource.lua', ['test']), 'test')
        deadline = r.hget(key, 'initialization_deadline')
        self.assertTrue(before + 299 <= float(deadline) <= r.time()[0] + 301)
        self.assertEqual(r.llen(resource + ':queues:normal'), 0)
        self.assertEqual(r.hget(key, ':assigned'), '1')
        self.assertEqual(r.get(resource + ':assigned'), 'test')
        for retained in (key, key + ':resources', 'lde:external-request:test', resource + ':assigned'):
            self.assertEqual(r.ttl(retained), -1)

        # An expired deadline is replayed as an effect, never re-run TIME during AOF load.
        r.hset(key, mapping={'status': 'ready', 'session_id': 'test-session',
                             'url': 'https://offline.invalid', 'initialization_deadline': 1})
        pubsub = r.pubsub()
        try:
            pubsub.subscribe(key + ':channel')
            pubsub.get_message(timeout=1)
            self.assertEqual(self.script('get_reservation_status.lua', ['test'])[:4],
                             ['broken', None, None, None])
            message = pubsub.get_message(timeout=1)
            self.assertIsNotNone(message)
            self.assertEqual(message['data'], 'deadline-expired')
        finally:
            pubsub.close()
        self.assertEqual(r.hget(key, 'deadline_expired'), 'initialization_deadline')

        # A restart replays the same data under a new generation: the owner is
        # kept (the resource stays withdrawn) and the session is never revived.
        self.stop()
        self.start()
        r = self.store
        self.assertNotEqual(r.info('server')['run_id'], run_id)
        self.assertEqual(r.hget(key, 'initialization_deadline'), '1')
        self.assertEqual(r.hget(key, 'deadline_expired'), 'initialization_deadline')
        self.assertEqual(r.get(resource + ':assigned'), 'test')
        self.assertEqual(r.ttl(key), -1)
        r.hset(key, mapping={'status': 'ready', 'initialization_deadline': time.time() + 300,
                             'session_deadline': time.time() + 300})
        r.hdel(key, 'deadline_expired')
        self.assertEqual(self.script('get_reservation_status.lua', ['test'])[:5],
                         ['broken', None, None, None, 'Laboratory restarted; please reserve again'])
        # Even without an owner, the previous verification and queue admit nothing.
        r.delete(resource + ':assigned')
        r.hset('lde:reservations:old', mapping={'status': 'pending', 'metadata': '{}', 'generation': run_id})
        r.rpush(resource + ':queues:normal', 'old')
        self.assertIsNone(self.script('assign_reservation_to_resource.lua', ['test']))
        self.assertEqual(r.lrange(resource + ':queues:normal', 0, -1), ['old'])
        r.set(resource + ':verified', r.info('server')['run_id'])
        self.assertIsNone(self.script('assign_reservation_to_resource.lua', ['test']))
        self.assertFalse(r.hexists('lde:reservations:old', ':assigned'))

    def test_legacy_records_without_deadlines_keep_status_semantics(self):
        self.assertEqual(self.script('get_reservation_status.lua', ['missing']), [None] * 6)
        key = 'lde:reservations:legacy'
        self.store.hset(key, mapping={'status': 'ready', 'session_id': 'session', 'url': 'https://offline.invalid',
                                      'generation': self.store.info('server')['run_id']})
        self.assertEqual(self.script('get_reservation_status.lua', ['legacy'])[:4],
                         ['ready', 'session', None, 'https://offline.invalid'])
        self.assertFalse(self.store.hexists(key, 'deadline_expired'))
        # Records written before generations existed are never recovered.
        self.store.hdel(key, 'generation')
        self.assertEqual(self.script('get_reservation_status.lua', ['legacy'])[:4],
                         ['broken', None, None, None])
        self.assertFalse(self.store.hexists(key, 'deadline_expired'))

    def test_queue_idle_deadline_and_renewal_survive_aof_restart(self):
        index = 'lde:queue-idle-deadlines'
        self.store.eval((LUA / 'store_reservation.lua').read_text(), 1, index,
                        'waiting', '{}', 'lab', 0, 'student', 120, '', 'resource')
        initial = self.store.zscore(index, 'waiting')
        self.assertIsNotNone(initial)
        self.script('manage_queue_wait.lua', ['poll', 'waiting'])
        renewed = self.store.zscore(index, 'waiting')
        self.assertGreater(renewed, initial)

        self.stop()
        self.start()

        self.assertEqual(self.store.zscore(index, 'waiting'), renewed)
        self.assertEqual(self.store.hget('lde:reservations:waiting', 'status'), 'pending')
        self.assertEqual(self.store.lrange('lde:resources:resource:queues:0', 0, -1), ['waiting'])
