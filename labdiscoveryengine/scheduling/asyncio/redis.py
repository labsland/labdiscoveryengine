from typing import List

from flask import current_app
from redis.asyncio.client import Redis

from labdiscoveryengine.scheduling.redis_scripts import ScriptNames, SCRIPT_FILES
from labdiscoveryengine.utils import create_proxied_instance

aioredis_store: Redis = create_proxied_instance(Redis)
# Run ID of the Redis generation whose previous work the scheduler has retired.
current_generation = ''


async def initialize_redis():
    redis_obj = await Redis.from_url(current_app.config['REDIS_URL'], decode_responses=True)
    aioredis_store.set_proxied_object(redis_obj)
    await async_lua_scripts.initialize_asyncio_lua_scripts()


async def reapply_maintenance():
    """Restore pending maintenance journals before any resource can reopen."""
    folder = current_app.config.get('SERIAL_RECOVERY_STATE_DIR')
    if not folder:
        return
    from labdiscoveryengine.scheduling.serial_recovery import read_pending_journals
    for state in read_pending_journals(folder):
        key = 'lde:resources:' + state['resource'] + ':maintenance'
        # Never replace another maintenance owner or modify reservations.
        restored = await aioredis_store.eval("local old=redis.call('get',KEYS[1]); "
            "if old and old ~= ARGV[1] then return 0 end "
            "redis.call('set',KEYS[1],ARGV[1]); return 1", 1, key, state['owner'])
        if restored != 1:
            raise RuntimeError('Conflicting maintenance journal; reconciliation required')

class AsyncLuaScripts:
    """
    Here we have the Lua scripts that can be called from asyncio context
    """
    _SCRIPT_INSTANCES = {
        # Name of the script (ScriptName): instance of th escript
    }

    async def _run_lua_script(self, script_name: str, keys: List[str] = None, args: List[str] = None):
        """
        Runs a lua script
        """
        if script_name not in self._SCRIPT_INSTANCES:
            raise ValueError(f"Script {script_name} not found")
        
        script_instance = self._SCRIPT_INSTANCES[script_name]

        if keys is None:
            keys = []
        if args is None:
            args = []

        return await script_instance(keys=keys, args=args)
    
    async def initialize_asyncio_lua_scripts(self):
        """
        Loads all the lua scripts that are needed for the web interface,
        and store their hash in _SCRIPT_HASHES
        """
        for script_name, script_file in SCRIPT_FILES.items():
            with open(script_file, 'r') as f:
                script_content = f.read()
                self._SCRIPT_INSTANCES[script_name] = aioredis_store.register_script(script_content)

    async def assign_reservation_to_resource(self, resource_name: str):
        """
        Atomically assign the next queued reservation of this generation, if any
        """
        return await self._run_lua_script(ScriptNames.assign_reservation_to_resource,
                                         args=[resource_name,
                                               current_app.config.get('RESERVATION_INITIALIZATION_TIMEOUT', 300)])

    async def expire_idle_reservations(self):
        return await self._run_lua_script(ScriptNames.manage_queue_wait, args=['sweep'])

async_lua_scripts = AsyncLuaScripts()
