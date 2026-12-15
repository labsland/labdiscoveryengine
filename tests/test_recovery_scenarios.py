"""Recovery without operator commands, against a real Redis and simulated laboratories.

Redis is configured like the installer's verified store: every write is fsynced and a
truncated last write is accepted. The laboratories reject a start received more than 30 s
after its timestamp, end each session at timestamp + length, and answer their /healthcheck
while connected. Their reopen_after covers the longest session and its tunnel.

Four boards: one in a session with a tunnel, one healthy, one in maintenance and one
disconnected. Four losses: a half-written last write, a confirmed owner lost, an empty
database and an older copy of the same database.
"""
import asyncio
import base64
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from aiohttp import ClientSession, web
import redis
import redis.asyncio

from labdiscoveryengine.data import JsonSuccessHealthcheck, Resource
from labdiscoveryengine.scheduling import maintenance
from labdiscoveryengine.scheduling.asyncio import client as client_module
from labdiscoveryengine.scheduling.asyncio import healthcheck_worker as checks
from labdiscoveryengine.scheduling.asyncio import processor as processor_module
from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
from labdiscoveryengine.scheduling.asyncio import resource_worker
from labdiscoveryengine.scheduling.data import ReservationRequest

TESTS = Path(__file__).resolve().parent
LUA = TESTS.parent / 'labdiscoveryengine/lua'
BOARDS = {'session': 'weblablib', 'healthy': 'weblablib',
          'maintenance': 'labdiscoverylib', 'disconnected': 'labdiscoverylib'}
MAX_TIME, TUNNEL = 180, 30
REOPEN_AFTER = 240  # covers MAX_TIME + TUNNEL


class Store:
    """A disposable Redis configured like the installer's verified store."""
    def __init__(self, folder):
        self.folder = Path(folder)
        self.data, self.socket, self.copies = self.folder / 'data', str(self.folder / 'redis.sock'), 0

    def start(self):
        self.data.mkdir(exist_ok=True)
        self.log = (self.folder / 'redis.log').open('ab')
        self.process = subprocess.Popen(
            ['redis-server', '--port', '0', '--unixsocket', self.socket, '--dir', str(self.data),
             '--appendonly', 'yes', '--appendfsync', 'always', '--aof-load-truncated', 'yes', '--save', ''],
            stdout=self.log, stderr=self.log)
        self.sync = redis.Redis(unix_socket_path=self.socket, decode_responses=True)
        for _ in range(250):
            try:
                if self.sync.ping():
                    return self.sync.info('server')['run_id']
            except redis.ConnectionError:
                time.sleep(.02)
        raise RuntimeError('Disposable Redis did not start')

    def kill(self):
        self.sync.close()
        self.process.kill()
        self.process.wait(timeout=10)
        self.log.close()

    def copy(self):
        self.copies += 1
        target = self.folder / ('copy-%d' % self.copies)
        # Redis 6 writes a single AOF. Redis 7+ stores a manifest and segments.
        # The socket and log are outside this disposable data directory.
        shutil.copytree(self.data, target)
        return target

    def restore(self, copy):
        self.wipe()
        shutil.copytree(copy, self.data)

    def cut_last_write(self):
        last = self.data / 'appendonly.aof'
        if not last.is_file():
            last = sorted((self.data / 'appendonlydir').glob('*.incr.aof'))[-1]
        last.write_bytes(last.read_bytes()[:-5])

    def wipe(self):
        shutil.rmtree(self.data)


class Clock:
    """One clock for LDE and the laboratories; the tests move it forward."""
    offset = 0.0

    def time(self):
        return time.time() + self.offset

    def monotonic(self):
        return time.monotonic() + self.offset


class Board:
    """One board of a laboratory."""
    def __init__(self, clock, user_stays=.5, tunnel=0):
        self.clock, self.user_stays, self.tunnel = clock, user_stays, tunnel
        self.connected, self.lose_next_answer = True, False
        self.sessions, self.overlaps, self.health_queries = {}, [], 0

    def users(self):
        return [session['user'] for session in self.sessions.values()]

    def busy(self):
        now = self.clock.time()
        return any(not s['closed'] and s['until'] > now for s in self.sessions.values())

    def start(self, body):
        if 'server_initial_data' in body:
            data = body['server_initial_data']
            user, stamp = data['reservation_id'], data['priority.queue.slot.start.timestamp']
            length = data['priority.queue.slot.length']
        else:
            user, length = body['request']['ldeReservationId'], body['schedule']['length']
            stamp = datetime.datetime.fromisoformat(body['schedule']['start']).timestamp()
        now = self.clock.time()
        if now - stamp > 30:
            return None  # Too late: an earlier start can no longer act.
        if self.busy():
            self.overlaps.append(user)
        session = 's%d' % (len(self.sessions) + 1)
        self.sessions[session] = dict(user=user, end=stamp + length, until=stamp + length + self.tunnel,
                                      leaves=None if self.user_stays is None else now + self.user_stays,
                                      closed=False)
        return session


class Laboratories:
    def __init__(self, clock):
        self.boards = {name: Board(clock) for name in BOARDS}
        self.boards['session'] = Board(clock, user_stays=None, tunnel=TUNNEL)
        app = web.Application()
        for prefix, finish in (('weblab', 'POST'), ('ldl', 'DELETE')):
            app.router.add_post('/{board}/%s/sessions/' % prefix, self.start)
            app.router.add_get('/{board}/%s/sessions/{session}/status' % prefix, self.status)
            app.router.add_route(finish, '/{board}/%s/sessions/{session}' % prefix, self.finish)
        app.router.add_get('/{board}/healthcheck', self.health)
        self.runner = web.AppRunner(app)

    def board(self, request):
        return self.boards[request.match_info['board']]

    async def start(self, request):
        board = self.board(request)
        if not board.connected:
            raise web.HTTPServiceUnavailable()
        session = board.start(await request.json())
        if session is None:
            return web.json_response({'success': False, 'error': True})
        if board.lose_next_answer:
            board.lose_next_answer = False
            raise web.HTTPBadGateway()  # Started, but LDE never learns it.
        return web.json_response({'url': 'https://lab.invalid/' + session, 'session_id': session})

    async def status(self, request):
        board = self.board(request)
        session, now = board.sessions[request.match_info['session']], board.clock.time()
        end = min(session['end'], session['leaves'] or session['end'])  # The user may leave earlier.
        return web.json_response({'should_finish': -1 if session['closed'] or now >= end else end - now})

    async def finish(self, request):
        self.board(request).sessions[request.match_info['session']]['closed'] = True
        return web.json_response({'should_finish': -1})

    async def health(self, request):
        board = self.board(request)
        board.health_queries += 1
        if not board.connected:
            raise web.HTTPServiceUnavailable()
        return web.json_response({'success': True})


class Current:
    """The scheduler's Redis connection, replaced at each restart."""
    target = None

    def __getattr__(self, name):
        return getattr(self.target, name)


@unittest.skipUnless(shutil.which('redis-server'), 'redis-server required')
class RecoveryScenarios(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='lde-scenarios-')
        self.state = str(Path(self.tmp.name) / 'maintenance')
        self.clock = clock = Clock()
        self.labs = Laboratories(clock)
        await self.labs.runner.setup()
        await web.TCPSite(self.labs.runner, '127.0.0.1', 0).start()
        base = 'http://127.0.0.1:%d/' % self.labs.runner.addresses[0][1]
        self.resources = {name: Resource(
            identifier=name, url=base + name, login='lde', password='lde', features=[], cameras=[], api=api,
            healthchecks=[JsonSuccessHealthcheck('pdls', base + name + '/healthcheck', timeout=2, idle_only=True)])
            for name, api in BOARDS.items()}
        laboratory = SimpleNamespace(identifier='boards', category='test', resources=list(BOARDS),
                                     max_time=MAX_TIME, reopen_after=REOPEN_AFTER)
        config = SimpleNamespace(laboratories={'boards': laboratory}, resources=self.resources)

        class Now(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.fromtimestamp(clock.time(), tz)

        self.current = Current()
        self.patches = [patch.object(module, 'lde_config', config) for module in (client_module, checks)]
        self.patches += [patch.object(module, 'aioredis_store', self.current)
                         for module in (processor_module, checks, scheduler_redis)]
        self.patches += [
            patch.object(processor_module, 'is_mongo_active', return_value=False),
            patch.object(checks, 'time', SimpleNamespace(monotonic=clock.monotonic)),
            patch.object(client_module, 'datetime', SimpleNamespace(datetime=Now, timezone=datetime.timezone)),
            patch.object(scheduler_redis, 'current_app', SimpleNamespace(config={'MAINTENANCE_STATE_DIR': self.state})),
            patch.object(scheduler_redis, 'current_generation', '')]
        for item in self.patches:
            item.start()
        self.store = Store(self.tmp.name)
        await self.follow(self.store.start())

    async def asyncTearDown(self):
        await self.current.target.aclose()
        self.store.kill()
        await self.labs.runner.cleanup()
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    async def follow(self, run_id):
        """What LDE's runner does at each new Redis generation."""
        if self.current.target is not None:
            await self.current.target.aclose()
        self.current.target = redis.asyncio.Redis(unix_socket_path=self.store.socket, decode_responses=True)
        await scheduler_redis.reapply_maintenance()
        scheduler_redis.current_generation = self.run_id = run_id
        self.workers = {name: checks.ResourceHealthchecksWorker(name) for name in BOARDS}

    def lua(self, name, *args):
        return self.store.sync.register_script((LUA / name).read_text())(args=list(args))

    def enqueue(self, identifier, board, max_time=5):
        request = ReservationRequest(identifier=identifier, laboratory='boards', features=[], resources=[board],
                                     user_identifier=identifier, user_role='student', locale='en',
                                     max_time=max_time, back_url='https://back.invalid')
        self.lua('store_reservation.lua', identifier, json.dumps(request.todict()), 'boards',
                 request.priority, identifier, '', board)
        return request

    def assign(self, board):
        return self.lua('assign_reservation_to_resource.lua', board, 300)

    def processor(self, board, identifier):
        return processor_module.ResourceReservationProcessor(self.resources[board], identifier)

    async def until(self, condition):
        for _ in range(500):
            if condition():
                return
            await asyncio.sleep(.02)
        self.fail('Condition not reached')

    async def run_session(self, board, identifier):
        """A user is assigned the board, starts on it and leaves; the board is released."""
        self.assertEqual(self.assign(board), identifier)
        await asyncio.wait_for(self.processor(board, identifier).process(), 15)
        self.assertIn(identifier, self.labs.boards[board].users())
        self.assertEqual(self.store.sync.hget('lde:reservations:' + identifier, 'status'), 'finished')
        self.assertIsNone(self.store.sync.get('lde:resources:%s:assigned' % board))

    async def withdrawn(self):
        """One round of the health workers: the boards still withdrawn."""
        return {name for name, worker in self.workers.items() if await worker.check_hold()}

    async def reopen(self, *names):
        """Two passing answers at least 60 s apart reopen the boards."""
        self.assertTrue(set(names) <= await self.withdrawn())
        self.clock.offset += 61
        self.assertFalse(set(names) & await self.withdrawn())

    async def scenario(self, loss):
        sync, boards = self.store.sync, self.labs.boards
        for name in BOARDS:
            sync.set('lde:resources:%s:verified' % name, self.run_id)  # All reopened earlier.
        token = uuid.uuid4().hex
        self.assertTrue(maintenance.acquire(sync, 'maintenance', token, folder=self.state))

        # An earlier student uses the healthy board; an older copy is taken during that session.
        self.enqueue('earlier-student', 'healthy')
        self.assertEqual(self.assign('healthy'), 'earlier-student')
        earlier = asyncio.ensure_future(self.processor('healthy', 'earlier-student').process())
        await self.until(lambda: sync.hget('lde:reservations:earlier-student', 'status') == 'ready')
        older = self.store.copy()
        await asyncio.wait_for(earlier, 15)
        before_owner = self.store.copy()

        # A student is in a session with a tunnel; another waits for the same board.
        self.enqueue('old-student', 'session', MAX_TIME)
        self.assertEqual(self.assign('session'), 'old-student')
        old = asyncio.ensure_future(self.processor('session', 'old-student').process())
        await self.until(lambda: sync.hget('lde:reservations:old-student', 'status') == 'ready')
        old.cancel()  # Its worker ends with the Redis process.
        self.enqueue('queued-student', 'session')

        # A start is on its way to the healthy board when Redis stops.
        late = self.enqueue('late-student', 'healthy')
        self.assertEqual(self.assign('healthy'), 'late-student')
        claim = self.processor('healthy', 'late-student')
        claim.generation = self.run_id
        self.assertTrue(await claim.ownership('claim', status='initializing'))
        sender = client_module.WebLabLibResourceClient(self.resources['healthy'])
        late_start = sender._get_start_body(late)
        await sender.client_session.close()
        boards['disconnected'].connected = False

        self.store.kill()
        {'half-written last write': self.store.cut_last_write,
         'confirmed owner lost': lambda: self.store.restore(before_owner),
         'empty database': self.store.wipe,
         'older copy of the same database': lambda: self.store.restore(older)}[loss]()
        await self.follow(self.store.start())

        # Nothing can be assigned, earlier sessions are closed to their users,
        # and maintenance is back even when Redis lost it.
        for name in BOARDS:
            self.assertFalse(self.assign(name))
        for user in ('earlier-student', 'old-student', 'queued-student', 'late-student'):
            state = self.lua('get_reservation_status.lua', user)
            self.assertNotIn(state[0], ('pending', 'queued', 'initializing', 'ready'))
            self.assertFalse(state[3])
        self.assertEqual(sync.get('lde:resources:maintenance:maintenance'), token)

        # Nothing reopens, and no laboratory is asked, during reopen_after.
        self.assertEqual(await self.withdrawn(), set(BOARDS))
        self.clock.offset += REOPEN_AFTER - 5
        self.assertEqual(await self.withdrawn(), set(BOARDS))
        self.assertEqual(sum(board.health_queries for board in boards.values()), 0)

        # Then the connected boards reopen by themselves, the session board only after its
        # laboratory ended the session and its tunnel, and the late start fails.
        self.clock.offset += 5
        self.assertEqual(await self.withdrawn(), set(BOARDS))
        self.clock.offset += 61
        self.assertEqual(await self.withdrawn(), {'maintenance', 'disconnected'})
        self.assertFalse(boards['session'].busy())
        self.enqueue('new-student', 'healthy')
        self.assertEqual(self.assign('healthy'), 'new-student')
        boards['healthy'].user_stays = 1
        session = asyncio.ensure_future(self.processor('healthy', 'new-student').process())
        await self.until(lambda: 'new-student' in boards['healthy'].users())
        async with ClientSession() as http:
            async with http.post(self.resources['healthy'].url + '/weblab/sessions/', json=late_start) as response:
                self.assertIs((await response.json())['success'], False)
        await asyncio.wait_for(session, 15)
        boards['healthy'].user_stays = .5
        self.enqueue('next-student', 'healthy')
        await self.run_session('healthy', 'next-student')

        self.enqueue('after-student', 'session')
        await self.run_session('session', 'after-student')

        # The disconnected board returns by itself once reconnected.
        self.assertIn('disconnected', await self.withdrawn())
        boards['disconnected'].connected = True
        await self.reopen('disconnected')
        self.enqueue('reconnected-student', 'disconnected')
        await self.run_session('disconnected', 'reconnected-student')

        # Maintenance kept its board apart, and its laboratory was never asked.
        # Its end starts the wait again.
        self.assertEqual(boards['maintenance'].health_queries, 0)
        self.assertTrue(maintenance.release_verified(sync, 'maintenance', token, folder=self.state))
        self.assertIn('maintenance', await self.withdrawn())
        self.clock.offset += REOPEN_AFTER
        await self.reopen('maintenance')
        self.enqueue('after-maintenance', 'maintenance')
        await self.run_session('maintenance', 'after-maintenance')

        for name, board in boards.items():
            self.assertEqual(board.overlaps, [], name)
            self.assertNotIn('late-student', board.users())
            self.assertNotIn('queued-student', board.users())

    async def test_worker_honors_a_new_failed_check_and_the_configured_exception(self):
        name = 'healthy'
        self.store.sync.set('lde:resources:healthy:verified', self.run_id)
        await self.workers[name].check_robotchecker_health()
        request = self.enqueue('ordinary', name)
        self.labs.boards[name].connected = False
        await self.workers[name].check_robotchecker_health()
        self.assertEqual(self.store.sync.hget('lde:resources:healthy:health', 'status'), 'broken')

        # The device can accept starts again, but its last published result is still negative.
        self.labs.boards[name].connected = True
        exempt = request._replace(identifier='exempt', laboratory='service', user_identifier='exempt')
        self.lua('store_reservation.lua', 'exempt', json.dumps(exempt.todict()), 'service',
                 exempt.priority, 'exempt', '', name)
        config = SimpleNamespace(resources=self.resources, laboratories={
            'boards': SimpleNamespace(identifier='boards', category='test', resources=[name], bypass_resource_health=False),
            'service': SimpleNamespace(identifier='service', category='test', resources=[name], bypass_resource_health=True),
        })
        await scheduler_redis.async_lua_scripts.initialize_asyncio_lua_scripts()
        with patch.object(resource_worker, 'lde_config', config), patch.object(client_module, 'lde_config', config):
            worker = resource_worker.ResourceWorker(name)
            await asyncio.wait_for(worker.process_all_existing_reservations(), 10)
        self.assertEqual(self.labs.boards[name].users(), ['exempt'])
        self.assertEqual(self.lua('get_reservation_status.lua', 'ordinary')[0], 'unavailable')
        self.assertEqual(self.lua('get_reservation_status.lua', 'exempt')[0], 'finished')

    async def test_admission_waits_for_matching_automatic_course_not_for_technical_release(self):
        import hashlib
        from labdiscoveryengine.data import RobotcheckerHealthcheck
        name = 'healthy'
        sync = self.store.sync
        worker = self.workers[name]
        key = 'lde:resources:healthy:health'
        self.resources[name].healthchecks.append(
            RobotcheckerHealthcheck('course', 'https://unused.invalid', admission_lab='service',
                                    token_env='ROBOT_TEST_TOKEN'))
        sync.hset(key, mapping={'status': 'healthy'})
        self.assertTrue(await worker.check_hold())
        self.clock.offset += REOPEN_AFTER
        self.assertTrue(await worker.check_hold())
        self.clock.offset += 61
        self.assertFalse(await worker.check_hold())
        self.assertEqual(sync.hget(key, 'status'), 'broken')
        self.assertEqual(sync.get('lde:resources:healthy:verified'), self.run_id)

        request = self.enqueue('ordinary', name)
        exempt = request._replace(identifier='course', laboratory='service', user_identifier='course')
        self.lua('store_reservation.lua', 'course', json.dumps(exempt.todict()), 'service',
                 exempt.priority, 'course', '', name)
        config = SimpleNamespace(resources=self.resources, laboratories={
            'boards': SimpleNamespace(identifier='boards', category='test', resources=[name], bypass_resource_health=False),
            'service': SimpleNamespace(identifier='service', category='test', resources=[name], bypass_resource_health=True),
        })
        await scheduler_redis.async_lua_scripts.initialize_asyncio_lua_scripts()
        with patch.object(resource_worker, 'lde_config', config), patch.object(client_module, 'lde_config', config):
            await asyncio.wait_for(resource_worker.ResourceWorker(name).process_all_existing_reservations(), 10)
        self.assertEqual(self.labs.boards[name].users(), ['course'])
        self.assertEqual(self.lua('get_reservation_status.lua', 'ordinary')[0], 'unavailable')
        self.assertEqual(self.lua('get_reservation_status.lua', 'course')[0], 'finished')
        self.assertEqual(sync.hget(key, 'test_sha256'), hashlib.sha256(b'course').hexdigest())
        self.assertEqual(sync.hget(key, 'status'), 'broken')

        # A previous success, a manual success, or a failure cannot qualify this robot.
        from unittest.mock import AsyncMock, MagicMock
        import os
        async def sample(payload):
            session = MagicMock()
            response = MagicMock(status=200)
            response.json = AsyncMock(return_value=payload)
            session.get.return_value.__aenter__ = AsyncMock(return_value=response)
            factory = MagicMock()
            factory.return_value.__aenter__ = AsyncMock(return_value=session)
            with patch.dict(os.environ, ROBOT_TEST_TOKEN='private'), patch.object(
                    checks.aiohttp, 'ClientSession', factory):
                return await worker._admission_health(self.resources[name].healthchecks[-1])
        for payload in [None, {}, {'found': False}, {'found': True, 'success': False},
                        {'found': True, 'success': True},
                        {'found': True, 'success': True, 'reservation_sha256': 'a' * 64}]:
            self.assertEqual((await sample(payload)).status, 'broken')
        good = await sample(dict(found=True, success=True, reservation_sha256=hashlib.sha256(b'course').hexdigest()))
        self.assertEqual(good.status, 'healthy')
        worker._admission_health = AsyncMock(return_value=good)
        self.labs.boards[name].connected = False
        await worker.check_robotchecker_health()
        self.assertEqual(sync.hget(key, 'status'), 'broken')
        self.labs.boards[name].connected = True
        await worker.check_robotchecker_health()
        self.assertEqual(sync.hget(key, 'status'), 'healthy')
        self.enqueue('next-student', name)
        await self.run_session(name, 'next-student')

    async def test_half_written_last_write(self):
        await self.scenario('half-written last write')

    async def test_confirmed_owner_lost(self):
        await self.scenario('confirmed owner lost')

    async def test_empty_database(self):
        await self.scenario('empty database')

    async def test_older_copy_of_the_same_database(self):
        await self.scenario('older copy of the same database')

    async def test_a_start_whose_answer_was_lost_never_shares_the_board(self):
        """4 Dec: the laboratory accepted the start, but its answer never reached LDE."""
        sync, board, worker = self.store.sync, self.labs.boards['healthy'], self.workers['healthy']
        sync.set('lde:resources:healthy:verified', self.run_id)
        board.user_stays, board.lose_next_answer = None, True
        self.enqueue('first-student', 'healthy', MAX_TIME)
        self.assertEqual(self.assign('healthy'), 'first-student')
        await asyncio.wait_for(self.processor('healthy', 'first-student').process(), 15)
        self.assertEqual(board.users(), ['first-student'])
        self.assertEqual(self.lua('get_reservation_status.lua', 'first-student')[0], 'broken')
        self.assertEqual(sync.get('lde:resources:healthy:assigned'), 'first-student')
        self.enqueue('second-student', 'healthy')
        for _ in range(3):
            self.assertFalse(self.assign('healthy'))
            self.assertTrue(await worker.check_hold())
            self.clock.offset += 50
        self.clock.offset += 100  # reopen_after covers the session: the laboratory ends it at timestamp + length.
        await self.reopen('healthy')
        board.user_stays = .5
        await self.run_session('healthy', 'second-student')
        self.assertEqual(board.overlaps, [])


@unittest.skipUnless(shutil.which('redis-server'), 'redis-server required')
class PortalRetries(unittest.TestCase):
    """Portal repeats a reservation with the same requestId; its deduplication lives in Redis too."""
    def setUp(self):
        from labdiscoveryengine import create_app
        from labdiscoveryengine.scheduling.sync import web_api
        self.tmp = tempfile.TemporaryDirectory(prefix='lde-portal-retries-')
        self.store = Store(self.tmp.name)
        self.store.start()
        with patch.dict(os.environ, LABDISCOVERYENGINE_DIRECTORY=str(TESTS / 'deployments' / 'simple')):
            self.app = create_app('testing')
        self.app.config['REDIS_URL'] = 'unix://' + self.store.socket
        # Bind the client and every script to the disposable Redis, never to a default one.
        self.connect = lambda: web_api.initialize_web(self.app)
        self.connect()
        context = self.app.app_context()
        context.push()
        self.addCleanup(context.pop)
        self.client = self.app.test_client()

    def tearDown(self):
        self.store.kill()
        self.tmp.cleanup()

    def reserve(self, status=200):
        token = base64.b64encode(b'labsland:password').decode('ascii')
        response = self.client.post('/external/v1/reservations/', headers={'Authorization': 'Basic ' + token},
            json=dict(laboratory='dummy', resources=['fpga-1'], userIdentifier='tester',
                      backUrl='https://example.invalid', requestId='portal-request-0001'))
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json().get('reservation_id')

    def test_a_restart_between_admission_and_storage_leaves_one_reservation(self):
        from labdiscoveryengine.views import external
        claim = external.claim_external_request
        def claim_then_restart(*args):
            result = claim(*args)
            self.store.kill(); self.store.start(); self.connect()
            return result
        with patch.object(external, 'claim_external_request', claim_then_restart):
            self.assertIsNone(self.reserve(status=503))  # nothing stored; Portal retries
        again = self.reserve()
        self.assertEqual(self.store.sync.lrange('lde:resources:fpga-1:queues:5', 0, -1), [again])
        self.assertEqual([key for key in self.store.sync.keys('lde:reservations:*') if key.count(':') == 2],
                         ['lde:reservations:' + again])

    def test_a_retry_returns_the_same_reservation_only_within_one_generation(self):
        first = self.reserve()
        self.assertEqual(self.reserve(), first)
        self.store.kill()
        self.store.start()
        self.connect()
        again = self.reserve()
        self.assertNotEqual(again, first)
        self.assertEqual(self.reserve(), again)
        self.assertEqual(self.store.sync.hget('lde:reservations:' + again, 'generation'),
                         self.store.sync.info('server')['run_id'])
        token = base64.b64encode(b'labsland:password').decode('ascii')
        previous = self.client.get('/external/v1/reservations/' + first, headers={'Authorization': 'Basic ' + token})
        self.assertEqual(previous.get_json()['status'], 'broken')
