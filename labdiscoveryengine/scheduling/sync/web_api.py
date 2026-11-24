"""
Methods that should be called from the web interface (not running in asyncio, and not using asyncio libraries)
"""

import datetime
import json
import os
import time
from typing import List, Dict, Optional

from flask import Flask
from flask_redis import FlaskRedis

from labdiscoveryengine.scheduling.keys import ReservationKeys, ResourceKeys, UserKeys
from labdiscoveryengine import mongo

from redis.exceptions import WatchError

from labdiscoveryengine.recovery.cold_start import (
    AdmissionGenerationError, GENERATION_KEY, admission_generation,
)

from ..data import ReservationRequest, ReservationStatus, ResourceHealth
from ..trusted_data import validate_request
from ..redis_scripts import ScriptNames, SCRIPT_FILES

from labdiscoveryengine.utils import is_mongo_active, lde_config

redis_store = FlaskRedis(decode_responses=True)


class SyncLuaScripts:
    _SCRIPT_INSTANCES = {
        # Name of the script (ScriptName): instance of th escript
    }

    def _run_lua_script(self, script_name: str, keys: List[str] = None, args: List[str] = None):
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

        return script_instance(keys=keys, args=args)
    
    def initialize_web_lua_scripts(self):
        """
        Loads all the lua scripts that are needed for the web interface,
        and store their hash in _SCRIPT_HASHES
        """
        for script_name, script_file in SCRIPT_FILES.items():
            with open(script_file, 'r') as f:
                script_content = f.read()
                self._SCRIPT_INSTANCES[script_name] = redis_store.register_script(script_content)

    def store_reservation(self, reservation_request: ReservationRequest, generation=None):
        """
        Stores a reservation in the redis database in a single transaction
        """
        reservation_id = reservation_request.identifier
        reservation_metadata = json.dumps(reservation_request.todict())
        laboratory = reservation_request.laboratory
        priority = reservation_request.priority
        resources = reservation_request.resources
        user_identifier = reservation_request.user_identifier

        args = [reservation_id, reservation_metadata, laboratory, priority, user_identifier]
        # resources is passed as a list after
        if generation:
            args.append(generation)
        args.extend(resources)

        if generation:
            if not self._run_lua_script(ScriptNames.store_reservation, keys=[GENERATION_KEY], args=args):
                raise AdmissionGenerationError('Laboratory restarted before queuing')
        else:
            self._run_lua_script(ScriptNames.store_reservation, args=args)

    def get_reservation_status(self, reservation_id: str) -> ReservationStatus:
        """
        Get the reservation status in an adequate class
        """
        result = self._run_lua_script(ScriptNames.get_reservation_status, args=[reservation_id])
        status, external_session_id, position, url, message, assigned_resource = result
        return ReservationStatus(status=status, reservation_id=reservation_id, external_session_id=external_session_id, position=position, url=url, message=message, assigned_resource=assigned_resource)

sync_lua_scripts = SyncLuaScripts()


def get_resource_health(resource_name: str) -> ResourceHealth:
    return ResourceHealth.fromdict(
        resource=resource_name,
        data=redis_store.hgetall(ResourceKeys(resource_name).health()),
    )


def get_all_resource_health() -> Dict[str, ResourceHealth]:
    return {
        resource_name: get_resource_health(resource_name)
        for resource_name in lde_config.resources
    }


def initialize_web(app: Flask):
    """
    Initializes the web interface
    """
    if os.environ.get('LAB_RECOVERY_MANAGED') == '1':
        if not app.config.get('LAB_RECOVERY_STATE_FILE'):
            raise RuntimeError('Managed scheduler requires a recovery receipt')
        from labdiscoveryengine.recovery.redis_connection import FencedRedisProvider
        redis_store.provider_class = FencedRedisProvider
    redis_store.init_app(app)

    sync_lua_scripts.initialize_web_lua_scripts()
    

def add_reservation(reservation_request: ReservationRequest, generation=None) -> ReservationStatus:
    validate_request(reservation_request, config=lde_config)
    candidate_resources = list(reservation_request.resources)
    if reservation_request.features:
        feature_filtered_resources = []
        for resource_name in candidate_resources:
            resource = lde_config.resources.get(resource_name)
            if not resource:
                continue

            if all(feature in resource.features for feature in reservation_request.features):
                feature_filtered_resources.append(resource_name)
        candidate_resources = feature_filtered_resources

    from flask import current_app, has_app_context
    recovery_file = current_app.config.get('LAB_RECOVERY_STATE_FILE') if has_app_context() else None
    if has_app_context() and current_app.config.get('COLD_START_RECOVERY'):
        generation = generation or admission_generation(redis_store)
        candidate_resources = [name for name in candidate_resources if not redis_store.exists(
            ResourceKeys(name).base() + ':recovery-hold')]
    if recovery_file:
        from pathlib import Path
        try:
            from labdiscoveryengine.recovery.state import trusted_read
            recovery = trusted_read(recovery_file)
            candidate_resources = [name for name in candidate_resources
                if recovery.get('phase') == 'managed' and recovery.get('scheduler_identity') and
                   recovery.get('resources', {}).get(name, {}).get('phase') == 'ready']
        except (OSError, ValueError, TypeError):
            candidate_resources = []
        if not candidate_resources:
            _store_terminal_reservation(reservation_request, ReservationKeys.states.broken,
                                        'Laboratory recovering; please reserve again')
            return sync_lua_scripts.get_reservation_status(reservation_request.identifier)
    laboratory = lde_config.laboratories[reservation_request.laboratory]
    if not laboratory.bypass_resource_health:
        broken_health = []
        healthy_or_unknown_resources = []
        for resource_name in candidate_resources:
            health = get_resource_health(resource_name)
            if health.is_broken:
                broken_health.append(health)
            else:
                healthy_or_unknown_resources.append(resource_name)

        if broken_health and not healthy_or_unknown_resources:
            messages = [
                f"{health.resource}: {health.message or 'checker reported the resource as broken'}"
                for health in broken_health
            ]
            message = "; ".join(messages) or "No resource is currently available"
            _store_terminal_reservation(
                reservation_request=reservation_request._replace(resources=candidate_resources),
                status=ReservationKeys.states.broken,
                message=message,
                generation=generation,
            )
            return ReservationStatus(
                status=ReservationKeys.states.broken,
                reservation_id=reservation_request.identifier,
                message=message,
            )

        candidate_resources = healthy_or_unknown_resources

    if not candidate_resources:
        message = "No resource is currently available"
        _store_terminal_reservation(
            reservation_request=reservation_request._replace(resources=[]),
            status=ReservationKeys.states.unavailable,
            message=message,
            generation=generation,
        )
        return ReservationStatus(
            status=ReservationKeys.states.unavailable,
            reservation_id=reservation_request.identifier,
            message=message,
        )

    reservation_request = reservation_request._replace(resources=candidate_resources)

    if is_mongo_active():
        mongo.db.sessions.insert_one({
            "reservation_id": reservation_request.identifier,
            "user": reservation_request.user_identifier,
            "user_role": reservation_request.user_role,
            "group": reservation_request.group,
            "laboratory": reservation_request.laboratory,
            "resources": reservation_request.resources,
            "assigned_resource": None,
            "features": reservation_request.features,
            "priority": reservation_request.priority,
            "start_reservation": datetime.datetime.now(datetime.timezone.utc),
            "start": None,
            "min_end": None,
            "max_end": None,
            "queue_duration": None,
            "min_duration": None,
            "max_duration": None,
            "end_reservation": None,
        })

    if generation:
        sync_lua_scripts.store_reservation(reservation_request, generation)
    else:
        sync_lua_scripts.store_reservation(reservation_request)
    return sync_lua_scripts.get_reservation_status(reservation_request.identifier)


def _store_terminal_reservation(reservation_request: ReservationRequest, status: str, message: str, generation=None):
    reservation_id = reservation_request.identifier
    reservation_keys = ReservationKeys(reservation_id)
    user_reservations_key = UserKeys(reservation_request.user_identifier).reservations()
    metadata = json.dumps(reservation_request.todict())

    with redis_store.pipeline() as pipeline:
        if generation:
            pipeline.watch(GENERATION_KEY, 'lde:running', reservation_keys.base())
            if (pipeline.info('server')['run_id'] != generation or
                    pipeline.get(GENERATION_KEY) != generation or pipeline.get('lde:running') != 'true'
                    or pipeline.exists(reservation_keys.base())):
                raise AdmissionGenerationError('Laboratory restarted or reservation already exists')
            pipeline.multi()
        pipeline.hset(reservation_keys.base(), mapping={
            ReservationKeys.parameters.status: status,
            ReservationKeys.parameters.laboratory: reservation_request.laboratory,
            ReservationKeys.parameters.metadata: metadata,
            ReservationKeys.parameters.message: message,
        })
        pipeline.expire(reservation_keys.base(), 3600)
        pipeline.sadd(user_reservations_key, reservation_id)
        pipeline.expire(user_reservations_key, 3600)
        pipeline.publish(reservation_keys.channel(), status)
        try:
            pipeline.execute()
        except WatchError as error:
            raise AdmissionGenerationError('Laboratory changed before recording reservation') from error

def _owns_reservation(username: str, reservation_id: str) -> bool:
    # The legacy per-user index can expire independently of a long-lived owned
    # session. Retained server-written metadata is the authoritative fallback.
    if redis_store.sismember(UserKeys(username).reservations(), reservation_id):
        return True
    try:
        metadata = json.loads(redis_store.hget(ReservationKeys(reservation_id).base(), ReservationKeys.parameters.metadata) or '{}')
        return isinstance(metadata, dict) and metadata.get('user_identifier') == username
    except (TypeError, ValueError):
        return False


def get_reservation_status(username: str, reservation_id: str, previous_reservation_status: Optional[ReservationStatus] = None, max_time: float = 20) -> Optional[ReservationStatus]:
    """
    Get the reservation status. If previous_reservation_status is provided, wait until it is different, waiting at maximum of max_time seconds.
    """
    if not _owns_reservation(username, reservation_id):
        return None

    t0 = time.time()
    reservation_status: ReservationStatus = sync_lua_scripts.get_reservation_status(reservation_id)

    if not previous_reservation_status or reservation_status.has_changed_from(previous_reservation_status):
        return reservation_status

    # Wait while the reservation status is different. Instead of waits, rely on pubsub channels
    reservation_keys = ReservationKeys(reservation_id)
    with redis_store.pubsub() as pubsub:
        pubsub.subscribe(reservation_keys.channel())

        elapsed = time.time() - t0
        while elapsed < max_time and not reservation_status.has_changed_from(previous_reservation_status):
            pubsub.get_message(timeout=max_time - elapsed)
            reservation_status = sync_lua_scripts.get_reservation_status(reservation_id)
            elapsed = time.time() - t0

    return reservation_status

_CANCEL_RESERVATION_SCRIPT = """
local key = KEYS[1]
local state = redis.call('hget', key, 'status')
if not state then return 0 end
if state == 'finished' or state == 'broken' or state == 'unavailable' then return 1 end
local next_state = 'cancelling'
-- Allocation writes :assigned and the resource owner in one Lua operation.
-- Cancellation must make this decision atomically against that allocation.
-- Missing/corrupt ownership evidence is NOT proof that a session never started.
local count = redis.call('scard', key .. ':resources')
if (state == 'pending' or state == 'queued' or state == 'cancelling')
    and redis.call('hexists', key, ':assigned') == 0
    and redis.call('hexists', key, 'start_attempted') == 0
    and redis.call('hexists', key, 'session_id') == 0
    and count > 0 and count <= 1000 then
    local owned = false
    for _, resource in ipairs(redis.call('smembers', key .. ':resources')) do
        if redis.call('get', 'lde:resources:' .. resource .. ':assigned') == ARGV[1] then
            owned = true
        end
    end
    if not owned then next_state = 'finished' end
end
redis.call('hset', key, 'status', next_state)
redis.call('publish', key .. ':channel', next_state)
-- Do not delete or expire any resource owner. Finished queue entries are
-- already discarded by the allocator without acquiring physical hardware.
return 1
"""


def cancel_reservation(user_identifier: str, reservation_id: str) -> bool:
    """
    Cancel a reservation.
    """
    if not _owns_reservation(user_identifier, reservation_id):
        return False

    reservation_key = ReservationKeys(reservation_id).base()
    current_status = redis_store.hget(reservation_key, ReservationKeys.parameters.status)
    if current_status is None:
        redis_store.srem(UserKeys(user_identifier).reservations(), reservation_id)
        return False

    if current_status in ReservationKeys.states.finished_states:
        return True

    return bool(redis_store.eval(_CANCEL_RESERVATION_SCRIPT, 1, reservation_key, reservation_id))
        

def get_reservation_list(user_identifier: str, user_role: str) -> List[str]:
    pass
