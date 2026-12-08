"""Real Redis races against the exact production allocation Lua; no deployment."""
import concurrent.futures
import importlib.util
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import redis

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('maintenance', ROOT / 'labdiscoveryengine/scheduling/maintenance.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
ASSIGN = (ROOT / 'labdiscoveryengine/lua/assign_reservation_to_resource.lua').read_text()

@unittest.skipUnless(shutil.which('redis-server'), 'Requires disposable Redis')
class MaintenanceRedis(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
        self.proc = subprocess.Popen(['redis-server', '--port', str(port), '--bind', '127.0.0.1',
            '--dir', self.tmp.name, '--save', '', '--appendonly', 'no'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.r = redis.Redis(port=port, decode_responses=True, socket_timeout=1)
        for _ in range(100):
            try: self.r.ping(); break
            except redis.ConnectionError: time.sleep(.02)
        else: self.fail('Redis failed to start')
        self.owner = 'a' * 32
        self.resource = 'board-1'; self.base = 'lde:resources:board-1'
    def tearDown(self):
        self.r.close(); self.proc.terminate(); self.proc.wait(timeout=5); self.tmp.cleanup()
    def queue(self, resource=None, reservation='student', verified=True):
        base = f'lde:resources:{resource}' if resource else self.base
        run_id = self.r.info('server')['run_id']
        if verified:
            self.r.set(base + ':verified', run_id)
        self.r.hset(f'lde:reservations:{reservation}', mapping={'status': 'pending', 'metadata': '{}', 'generation': run_id})
        self.r.zadd(base + ':queues:priorities', {'1': 1})
        self.r.rpush(base + ':queues:1', reservation)
    def assign(self): return self.r.eval(ASSIGN, 0, self.resource)
    def test_acquire_persistent_separate_key(self):
        self.assertTrue(m.acquire(self.r, self.resource, self.owner))
        self.assertEqual(self.r.ttl(self.base + ':maintenance'), -1)
        self.assertIsNone(self.r.get(self.base + ':assigned'))
        self.assertTrue(m.acquire(self.r, self.resource, self.owner))  # repeating it is safe
        self.assertFalse(m.acquire(self.r, self.resource, 'b' * 32))
        self.assertTrue(m.owned(self.r, self.resource, self.owner))
    def test_existing_assignment_and_foreign_maintenance_preserved(self):
        for suffix in ['assigned', 'maintenance']:
            self.r.flushdb(); self.r.set(self.base + ':' + suffix, 'foreign')
            self.assertFalse(m.acquire(self.r, self.resource, self.owner))
            self.assertFalse(m.release_verified(self.r, self.resource, self.owner))
            self.assertEqual(self.r.get(self.base + ':' + suffix), 'foreign')
    def test_existing_queue_is_not_consumed_or_displaced(self):
        self.queue(); self.assertFalse(m.acquire(self.r, self.resource, self.owner))
        self.assertEqual(self.r.lrange(self.base + ':queues:1', 0, -1), ['student'])
    def test_arriving_queue_waits_until_verified_owner_release(self):
        self.assertTrue(m.acquire(self.r, self.resource, self.owner)); self.queue()
        for _ in range(3): self.assertIsNone(self.assign())
        self.assertEqual(self.r.lrange(self.base + ':queues:1', 0, -1), ['student'])
        self.assertFalse(m.release_verified(self.r, self.resource, 'b' * 32))
        self.assertTrue(m.release_verified(self.r, self.resource, self.owner))
        # Ending maintenance withdraws it: only the usual rule reopens it.
        self.assertIsNone(self.r.get(self.base + ':verified'))
        self.assertIsNone(self.assign())
        self.r.set(self.base + ':verified', self.r.info('server')['run_id'])
        self.assertEqual(self.assign(), 'student')
    def test_ending_maintenance_leaves_a_restored_owner_to_the_usual_rule(self):
        from labdiscoveryengine.scheduling.ownership import REOPEN
        m.acquire(self.r, self.resource, self.owner); self.r.set(self.base + ':assigned', 'old-copy')
        self.assertFalse(m.owned(self.r, self.resource, self.owner))
        run_id = self.r.info('server')['run_id']
        self.assertEqual(self.r.eval(REOPEN, 1, self.base, run_id, 'old-copy', ''), -1)
        self.assertTrue(m.release_verified(self.r, self.resource, self.owner))
        self.assertIsNone(self.r.get(self.base + ':maintenance'))
        self.assertEqual(self.r.get(self.base + ':assigned'), 'old-copy')
        # A proof from before the maintenance no longer matches; a new one does.
        self.assertEqual(self.r.eval(REOPEN, 1, self.base, run_id, 'old-copy', ''), 0)
        self.assertEqual(self.r.eval(REOPEN, 1, self.base, run_id, 'old-copy', '1'), 1)
        self.assertIsNone(self.r.get(self.base + ':assigned'))
    def test_repeating_an_acquisition_never_reports_an_owned_board_idle(self):
        folder = self.tmp.name
        for resource, where in ((self.resource, None), ('board-2', folder)):
            base = 'lde:resources:' + resource
            self.assertTrue(m.acquire(self.r, resource, self.owner, where))
            self.r.set(base + ':assigned', 'old-copy')  # e.g. a restored assignment
            with self.assertRaises(m.ResourceNotIdle):
                m.acquire(self.r, resource, self.owner, where)
            self.assertEqual(self.r.get(base + ':maintenance'), self.owner)  # still held
            self.assertFalse(m.owned(self.r, resource, self.owner))
        self.assertEqual(m.read_records(folder), {'board-2': self.owner})
    def test_crashed_coordinator_new_client_cannot_take_over(self):
        m.acquire(self.r, self.resource, self.owner)
        r2 = redis.Redis(connection_pool=self.r.connection_pool)
        self.assertFalse(m.acquire(r2, self.resource, 'b' * 32)); self.queue()
        self.assertIsNone(self.assign()); self.assertEqual(self.r.get(self.base + ':maintenance'), self.owner)
    def test_admission_and_acquire_race_never_both_win(self):
        for _ in range(40):
            self.r.flushdb(); barrier = threading.Barrier(2)
            def request():
                barrier.wait(); self.queue(); return self.assign()
            def maintenance():
                barrier.wait(); return m.acquire(self.r, self.resource, self.owner)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                student, held = pool.submit(request), pool.submit(maintenance)
                assigned, acquired = student.result(), held.result()
            self.assertFalse(acquired and assigned)
            if acquired:
                self.assertEqual(self.r.lrange(self.base + ':queues:1', 0, -1), ['student'])
            else: self.assertEqual(assigned, 'student')
    def test_resource_unverified_in_this_generation_never_admits(self):
        self.queue(verified=False)
        self.assertIsNone(self.assign())
        self.r.set(self.base + ':verified', '0' * 40)  # verified by a previous Redis generation
        self.assertIsNone(self.assign())
        self.assertEqual(self.r.lrange(self.base + ':queues:1', 0, -1), ['student'])
        self.r.set(self.base + ':verified', self.r.info('server')['run_id'])
        self.assertEqual(self.assign(), 'student')
    def test_invalid_identifiers_never_write(self):
        for name, owner in [('bad:resource', self.owner), (self.resource, ''), (self.resource, '../owner')]:
            with self.assertRaises(ValueError): m.acquire(self.r, name, owner)
        self.assertEqual(self.r.dbsize(), 0)

    def test_group_rejects_an_invalid_or_repeated_member_without_writing(self):
        for resources in ([], (self.resource, self.resource), (self.resource, 'bad:resource')):
            with self.subTest(resources=resources):
                with self.assertRaises(ValueError):
                    m.acquire_group(self.r, resources, self.owner)
                self.assertEqual(self.r.dbsize(), 0)

    def test_group_acquisition_preserves_a_busy_member_and_leaves_peers_unlocked(self):
        colleague = 'board-2'
        base = f'lde:resources:{colleague}'
        for suffix in ('assigned', 'maintenance'):
            with self.subTest(suffix=suffix):
                key = f'{base}:{suffix}'
                self.r.set(key, 'existing')
                self.assertFalse(m.acquire_group(self.r, (self.resource, colleague), self.owner))
                self.assertFalse(m.owned(self.r, self.resource, self.owner))
                self.assertEqual(self.r.get(key), 'existing')
                self.r.delete(key)
        self.queue(colleague)
        self.assertFalse(m.acquire_group(self.r, (self.resource, colleague), self.owner))
        self.assertFalse(m.owned(self.r, self.resource, self.owner))
        self.assertEqual(self.r.lrange(f'{base}:queues:1', 0, -1), ['student'])

    def test_group_holds_only_its_members_and_releases_waiting_work(self):
        selected = (self.resource, 'board-2')
        self.assertTrue(m.acquire_group(self.r, selected, self.owner))
        for resource in selected:
            self.assertTrue(m.owned(self.r, resource, self.owner))
            self.queue(resource, f'student-{resource}')
            self.assertIsNone(self.r.eval(ASSIGN, 0, resource))
        self.queue('board-3', 'student-unaffected')
        self.assertEqual(self.r.eval(ASSIGN, 0, 'board-3'), 'student-unaffected')
        for resource in selected:
            self.assertFalse(m.release_verified(self.r, resource, 'b' * 32))
            self.assertTrue(m.release_verified(self.r, resource, self.owner))
            self.assertIsNone(self.r.eval(ASSIGN, 0, resource))
            self.r.set(f'lde:resources:{resource}:verified', self.r.info('server')['run_id'])
            self.assertEqual(self.r.eval(ASSIGN, 0, resource), f'student-{resource}')

    # Durable maintenance: saved before it is confirmed, reapplied at every Redis generation.

    def reapply(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        import redis.asyncio
        from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
        async def run():
            client = redis.asyncio.Redis(port=self.r.connection_pool.connection_kwargs['port'], decode_responses=True)
            try:
                with patch.object(scheduler_redis, 'aioredis_store', client), \
                     patch.object(scheduler_redis, 'current_app', SimpleNamespace(config={'MAINTENANCE_STATE_DIR': self.tmp.name})):
                    await scheduler_redis.reapply_maintenance()
            finally:
                await client.aclose()
        asyncio.run(run())

    def test_durable_maintenance_survives_loss_of_the_reservation_redis(self):
        folder = self.tmp.name
        self.assertTrue(m.acquire_group(self.r, [self.resource, 'board-2'], self.owner, folder))
        self.assertEqual(m.read_records(folder), {self.resource: self.owner, 'board-2': self.owner})
        self.r.flushdb()  # empty database, truncated AOF or old copy: same outcome
        self.reapply()
        for resource in (self.resource, 'board-2'):
            self.assertTrue(m.owned(self.r, resource, self.owner))
        self.queue()
        self.assertIsNone(self.assign())
        self.assertFalse(m.release_verified(self.r, self.resource, 'b' * 32, folder))
        self.assertEqual(m.read_records(folder)[self.resource], self.owner)
        self.assertTrue(m.release_verified(self.r, self.resource, self.owner, folder))
        self.assertEqual(m.read_records(folder), {'board-2': self.owner})
        self.r.flushdb()
        self.reapply()
        self.assertIsNone(self.r.get(self.base + ':maintenance'))
        self.assertTrue(m.owned(self.r, 'board-2', self.owner))

    def test_refused_maintenance_leaves_no_durable_record(self):
        folder = self.tmp.name
        self.r.set(self.base + ':assigned', 'student')
        self.assertFalse(m.acquire_group(self.r, ['board-2', self.resource], self.owner, folder))
        self.assertEqual(m.read_records(folder), {})
        self.assertIsNone(self.r.get('lde:resources:board-2:maintenance'))
        self.r.delete(self.base + ':assigned')
        self.assertTrue(m.acquire(self.r, self.resource, self.owner, folder))
        self.assertFalse(m.acquire(self.r, self.resource, 'b' * 32, folder))
        self.assertEqual(m.read_records(folder), {self.resource: self.owner})

    def test_concurrent_requests_leave_exactly_the_winner_recorded(self):
        folder = self.tmp.name
        owners = [format(i, '032x') for i in range(1, 9)]
        for _ in range(10):
            self.r.flushdb()
            for path in Path(folder).glob('*.maintenance'): path.unlink()
            barrier = threading.Barrier(len(owners))
            def request(owner):
                barrier.wait(); return m.acquire(self.r, self.resource, owner, folder)
            with concurrent.futures.ThreadPoolExecutor(len(owners)) as pool:
                won = [owner for owner, ok in zip(owners, pool.map(request, owners)) if ok]
            self.assertLessEqual(len(won), 1)
            records = m.read_records(folder)
            if won:
                self.assertEqual(records, {self.resource: won[0]})
                self.assertEqual(self.r.get(self.base + ':maintenance'), won[0])
            else:
                self.assertEqual(records, {})
        self.assertEqual(sorted(p.name for p in Path(folder).iterdir() if p.suffix == '.tmp'), [])

    def test_restoring_never_replaces_another_owner_and_includes_adapter_journals(self):
        from labdiscoveryengine.scheduling.serial_recovery import save
        folder = Path(self.tmp.name)
        m.save(folder / (self.resource + '.maintenance'), dict(resource=self.resource, owner=self.owner))
        save(folder / 'board-2.json', dict(resource='board-2', owner='c' * 32, phase='acquired'))
        save(folder / 'board-3.json', dict(resource='board-3', owner='d' * 32, phase='closed'))
        self.r.set(self.base + ':maintenance', 'e' * 32)
        self.reapply()
        self.assertEqual(self.r.get(self.base + ':maintenance'), 'e' * 32)
        self.assertEqual(self.r.get('lde:resources:board-2:maintenance'), 'c' * 32)
        self.assertIsNone(self.r.get('lde:resources:board-3:maintenance'))

    def test_an_earlier_attempt_reapplied_before_its_acquisition_never_leaves_hidden_maintenance(self):
        folder = self.tmp.name
        m._create(folder, self.resource, self.owner)  # an attempt whose outcome is unknown...
        self.reapply()  # ...reapplied by a new generation before it reached Redis
        self.assertTrue(m.acquire(self.r, self.resource, self.owner, folder))  # repeating it succeeds
        self.assertEqual(m.read_records(folder), {self.resource: self.owner})
        self.assertEqual(self.r.eval(m.RELEASE, 1, self.base, self.owner), 1)  # 'off' stopped before its record...
        self.assertTrue(m.release_verified(self.r, self.resource, self.owner, folder))  # ...so it can be repeated
        self.assertEqual(m.read_records(folder), {})
        self.assertFalse(m.release_verified(self.r, self.resource, self.owner, folder))
        # Refused (a member is busy): neither the records nor the reapplied token remain.
        m._create(folder, self.resource, self.owner); self.reapply(); self.queue('board-2')
        self.assertFalse(m.acquire_group(self.r, [self.resource, 'board-2'], self.owner, folder))
        self.assertEqual(m.read_records(folder), {})
        self.assertIsNone(self.r.get(self.base + ':maintenance'))

    def test_a_restored_copy_never_outlives_or_overrides_the_records(self):
        from labdiscoveryengine.scheduling.ownership import REOPEN
        folder = self.tmp.name
        raw = redis.Redis(port=self.r.connection_pool.connection_kwargs['port'])
        self.assertTrue(m.acquire(self.r, 'board-2', 'c' * 32))  # an external adapter's, no record
        self.assertTrue(m.acquire(self.r, self.resource, self.owner, folder))  # maintenance A
        copy = {key: raw.dump(key) for key in raw.keys('*')}
        def restore():
            raw.flushdb()
            for key, value in copy.items(): raw.restore(key, 0, value)
        self.assertTrue(m.release_verified(self.r, self.resource, self.owner, folder))
        restore()  # the copy still holds A, which ended
        self.reapply()
        self.assertIsNone(self.r.get(self.base + ':maintenance'))
        self.assertEqual(self.r.get('lde:resources:board-2:maintenance'), 'c' * 32)  # never touched
        self.assertEqual(m.read_records(folder), {})
        # The usual rule reopens it, with proofs of the new cycle only.
        run_id, cycle = self.r.info('server')['run_id'], self.r.get(self.base + ':maintenance-cycle')
        self.assertEqual(self.r.eval(REOPEN, 1, self.base, run_id, '', ''), 0)
        self.assertEqual(self.r.eval(REOPEN, 1, self.base, run_id, '', cycle), 1)
        # A newer maintenance B on disk replaces A from the copy, and ends with its own token.
        token = 'b' * 32
        self.assertTrue(m.acquire(self.r, self.resource, token, folder))
        restore()
        self.reapply()
        self.assertEqual(self.r.get(self.base + ':maintenance'), token)
        self.assertTrue(m.release_verified(self.r, self.resource, token, folder))
        self.assertEqual(m.read_records(folder), {})
        raw.close()

    def test_reapplication_waits_for_a_running_command(self):
        folder = self.tmp.name
        m._create(folder, self.resource, self.owner)
        with m.locked(folder):
            thread = threading.Thread(target=self.reapply); thread.start()
            time.sleep(.3)
            self.assertIsNone(self.r.get(self.base + ':maintenance'))
        thread.join(5)
        self.assertEqual(self.r.get(self.base + ':maintenance'), self.owner)

    def test_a_damaged_record_withdraws_only_its_resource(self):
        folder = Path(self.tmp.name)
        m.save(folder / 'board-2.maintenance', dict(resource='board-2', owner=self.owner))
        (folder / (self.resource + '.maintenance')).write_text('{"resource": "board-1", "ow')
        (folder / 'not:a-resource.maintenance').write_text('{}')
        # A journal naming its resource and owner, but no phase.
        (folder / 'board-3.json').write_text('{"resource": "board-3", "owner": "%s"}' % ('d' * 32))
        records = m.read_records(folder)
        self.assertEqual(set(records), {self.resource, 'board-2'})
        self.reapply()
        token = records[self.resource]
        self.assertEqual(self.r.get(self.base + ':maintenance'), token)
        self.assertEqual(self.r.get('lde:resources:board-2:maintenance'), self.owner)
        self.assertEqual(self.r.get('lde:resources:board-3:maintenance'), 'damaged-journal')
        self.assertTrue(m.release_verified(self.r, self.resource, token, str(folder)))
        self.assertFalse((folder / (self.resource + '.maintenance')).exists())
        # A repaired journal replaces LDE's mark (the adapter owns it again), or ends it.
        from labdiscoveryengine.scheduling.serial_recovery import save
        base, adapter = 'lde:resources:board-3', 'd' * 32
        save(folder / 'board-3.json', dict(resource='board-3', owner=adapter, phase='acquired'))
        self.reapply()
        self.assertEqual(self.r.get(base + ':maintenance'), adapter)
        self.assertTrue(m.owned(self.r, 'board-3', adapter))
        (folder / 'board-3.json').write_text('{"resource": "board-3"}')  # damaged again
        self.reapply()
        self.assertEqual(self.r.get(base + ':maintenance'), adapter)  # the adapter's mark is never replaced
        self.r.eval(m.RELEASE, 1, base, adapter)
        self.reapply()
        self.assertEqual(self.r.get(base + ':maintenance'), 'damaged-journal')
        cycle = self.r.get(base + ':maintenance-cycle')
        save(folder / 'board-3.json', dict(resource='board-3', owner=adapter, phase='closed'))
        self.reapply()
        self.assertIsNone(self.r.get(base + ':maintenance'))
        self.assertEqual(int(self.r.get(base + ':maintenance-cycle')), int(cycle) + 1)  # back to the usual checks

    def test_command_line_withdraws_and_returns_a_resource(self):
        import os
        from unittest.mock import patch
        from click.testing import CliRunner
        from labdiscoveryengine import cli, create_app
        port = self.r.connection_pool.connection_kwargs['port']
        def app(_name):
            application = create_app('testing')
            application.config.update(REDIS_URL=f'redis://127.0.0.1:{port}/0', MAINTENANCE_STATE_DIR=self.tmp.name)
            return application
        runner = CliRunner()
        with patch.object(cli, 'create_app', app), patch.dict(os.environ, FLASK_CONFIG='testing'):
            result = runner.invoke(cli.lde, ['maintenance', 'on', self.resource])
            self.assertEqual(result.exit_code, 0, result.output)
            token = result.output.strip()
            self.assertTrue(m.owned(self.r, self.resource, token))
            self.assertIn(f'{self.resource} {token}', runner.invoke(cli.lde, ['maintenance', 'list']).output)
            self.assertNotEqual(runner.invoke(cli.lde, ['maintenance', 'on', self.resource]).exit_code, 0)
            self.assertNotEqual(runner.invoke(cli.lde, ['maintenance', 'off', self.resource, 'b' * 32]).exit_code, 0)
            self.assertEqual(runner.invoke(cli.lde, ['maintenance', 'off', self.resource, token]).exit_code, 0)
        self.assertIsNone(self.r.get(self.base + ':maintenance'))
        self.assertEqual(m.read_records(self.tmp.name), {})

if __name__ == '__main__': unittest.main()
