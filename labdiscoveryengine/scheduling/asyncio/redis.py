import logging
import os
from typing import List

from flask import current_app
from redis.asyncio.client import Redis

from labdiscoveryengine.scheduling.redis_scripts import ScriptNames, SCRIPT_FILES
from labdiscoveryengine.utils import create_proxied_instance

logger = logging.getLogger(__name__)

aioredis_store: Redis = create_proxied_instance(Redis)
# Run ID of the Redis generation whose previous work the scheduler has retired.
current_generation = ''


async def initialize_redis():
    redis_obj = await Redis.from_url(current_app.config['REDIS_URL'], decode_responses=True)
    aioredis_store.set_proxied_object(redis_obj)
    await async_lua_scripts.initialize_asyncio_lua_scripts()


async def reapply_maintenance():
    """Restore durable maintenance before any resource can reopen in this generation,
    and end recorded maintenance whose record is gone (a restored copy of Redis)."""
    from labdiscoveryengine.scheduling import maintenance
    from labdiscoveryengine.scheduling.serial_recovery import read_pending_journals
    folder = maintenance.state_folder(current_app.config)
    if not os.path.isdir(folder):
        return
    prefix = 'lde:resources:'
    with maintenance.locked(folder):  # no maintenance command runs meanwhile
        records = {resource: (owner, 'recorded') for resource, owner in maintenance.read_records(folder).items()}
        for state in read_pending_journals(folder):  # journals of external recovery adapters
            # LDE's own mark for a damaged journal is recorded, so a repaired journal replaces or ends it.
            records.setdefault(state['resource'], (state['owner'], 'recorded' if state.get('damaged') else ''))
        for base in await aioredis_store.hkeys(maintenance.RECORDED):
            if base.startswith(prefix):
                records.setdefault(base[len(prefix):], ('', ''))
        for resource, (owner, kind) in sorted(records.items()):
            current, ended = await aioredis_store.eval(maintenance.RECONCILE, 1, prefix + resource, owner, kind)
            if ended:
                logger.warning('[%s] Ended a maintenance restored without its record (an earlier copy of '
                               'Redis); the resource reopens when its laboratory proves it free', resource)
            elif owner and current != owner:
                # Never replace an adapter's maintenance: the resource stays in maintenance either way.
                logger.error('[%s] Maintenance by %s found while restoring %s; keeping it', resource, current, owner)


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

    async def assign_reservation_to_resource(self, resource_name: str, health_bypass_labs=()):
        """
        Atomically assign the next queued reservation of this generation, if any
        """
        return await self._run_lua_script(ScriptNames.assign_reservation_to_resource,
                                         args=[resource_name,
                                               current_app.config.get('RESERVATION_INITIALIZATION_TIMEOUT', 300),
                                               *health_bypass_labs])

    async def expire_idle_reservations(self):
        return await self._run_lua_script(ScriptNames.manage_queue_wait, args=['sweep'])

async_lua_scripts = AsyncLuaScripts()
