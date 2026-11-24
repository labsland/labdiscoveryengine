import secrets
import hashlib
import json
import re
from typing import List, Optional
from flask import Blueprint, current_app, jsonify, g, request

from labdiscoveryengine.utils import lde_config
from labdiscoveryengine.recovery.cold_start import AdmissionGenerationError, admission_generation

from labdiscoveryengine.scheduling.data import ReservationRequest, ReservationStatus
from labdiscoveryengine.scheduling.sync.discovery import discover_resources
from labdiscoveryengine.scheduling.sync.web_api import redis_store, sync_lua_scripts
from labdiscoveryengine.scheduling.keys import ReservationKeys
from labdiscoveryengine.scheduling.trusted_data import validate_server_data, TrustedDataError
from labdiscoveryengine.scheduling.sync.web_api import add_reservation, cancel_reservation, get_reservation_status

external_v1_blueprint = Blueprint('external', __name__)


def claim_external_request(identifier, fingerprint, generation=None):
    """Claim once, including after an older replay key expires beside an owner.

    An existing reservation is never admission scratch space. A retained hash
    without a matching fingerprint (including old deployments) needs manual
    reconciliation, not overwrite. Claim and existence check must be atomic.
    """
    return redis_store.eval("""
        if ARGV[2] ~= '' then
            local run = string.match(redis.call('INFO','server'), 'run_id:(%x+)')
            if run ~= ARGV[2] or redis.call('get','lde:cold-start-generation') ~= run
                or redis.call('get','lde:running') ~= 'true' then return -3 end
        end
        local existing = redis.call('get', KEYS[1])
        if existing then
            if existing == ARGV[1] then return 0 else return -1 end
        end
        if redis.call('exists', KEYS[2]) == 1 then
            if redis.call('hget', KEYS[2], 'external_request_fingerprint') == ARGV[1] then
                return 0
            end
            return -2
        end
        redis.call('set', KEYS[1], ARGV[1], 'EX', 604800)
        return 1
    """, 2, 'lde:external-request:' + identifier,
        ReservationKeys(identifier).base(), fingerprint, generation or '')


@external_v1_blueprint.after_request
def private_external_response(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@external_v1_blueprint.route('/laboratories/<laboratory>/resources')
def laboratory_resources(laboratory):
    # Check scope before lookup: do not disclose unauthorized laboratory names.
    if (laboratory not in lde_config.external_users[g.external_username].laboratories
            or laboratory not in lde_config.laboratories):
        return jsonify(success=False, message='Laboratory not available'), 404
    return jsonify(success=True, **discover_resources(laboratory))

@external_v1_blueprint.before_request
def before_request():
    # Check authentication
    if request.authorization is None:
        return jsonify(success=False, message='Unauthorized'), 401, {'WWW-Authenticate': 'Basic realm="Login Required"'}
    
    external_username = request.authorization.username
    external_password = request.authorization.password

    if external_username not in lde_config.external_users:
        return jsonify(success=False, message='Unauthorized'), 401, {'WWW-Authenticate': 'Basic realm="Login Required"'}
    
    if not lde_config.external_users[external_username].check_password_hash(external_password):
        return jsonify(success=False, message='Unauthorized'), 401, {'WWW-Authenticate': 'Basic realm="Login Required"'}
    
    g.external_username = external_username    

@external_v1_blueprint.route('/')
def index():
    response = dict(success=True, message=f'Hi {g.external_username}!')
    if current_app.config.get('COLD_START_RECOVERY'):
        try:
            response['requestGeneration'] = admission_generation(redis_store)
        except AdmissionGenerationError:
            return jsonify(success=False, code='recovering', message='Laboratory is recovering'), 503
    return jsonify(**response)

@external_v1_blueprint.route('/reservations/', methods=['GET', 'POST'])
def reservations():
    """
    Either get the current list of reservations (for this external user) or add a new reservation.

    If GET, it will receive a simple list:
    {
        "reservations": ["reservation1", "reservation2", "reservation3"]
    }

    If POST, it will expect:
    {
        'laboratory': 'dummy',
        'resources': ['dummy-1'], # optional, if the user wants a particular resource or any of the resources
        'features': ['feature1', 'feature2'], #  optional, if the user wants a subset of the laboratory defined by features
        'userIdentifier': 'asdfafadfa' # anonymous user identifier of the user in the third-party system
    }
    """
    if request.method == 'POST':
        request_data = request.get_json(force=True, silent=True)
        if not isinstance(request_data, dict):
            return jsonify(success=False, message='Expected a JSON object'), 400
        laboratory: Optional[str] = request_data.get('laboratory')
        if not laboratory:
            return jsonify(success=False, code='invalid-request', message='Missing laboratory'), 400
        
        if laboratory not in lde_config.laboratories:
            # This would usually be a security issue, as external users will know the full list of laboratories (secret or not)
            # However, in 99% of the cases, the LDE host trusts the external system, and it can help debugging distributed systems
            return jsonify(success=False, code='invalid-request', message=f'Laboratory {laboratory} does not exist'), 400
        
        resources: Optional[str] = request_data.get('resources') or [] # Ok if empty

        for resource in resources:
            if not isinstance(resource, str):
                return jsonify(success=False, code='invalid-request', message=f'Invalid resource (must be string): {resource}'), 400

        laboratory_resources = set(lde_config.laboratories[laboratory].resources)
        if not resources:
            # If it adds no resources, it means that all resources are valid
            resources = list(laboratory_resources)
        else:
            invalid_resources = [resource for resource in resources if resource not in laboratory_resources]
            if invalid_resources:
                invalid_resources_text = ", ".join(sorted(invalid_resources))
                return jsonify(
                    success=False,
                    code='invalid-request',
                    message=f'Resources not in laboratory {laboratory}: {invalid_resources_text}',
                ), 400

        user_identifier = request_data.get('userIdentifier')
        if not user_identifier:
            return jsonify(success=False, code='invalid-request', message='Missing userIdentifier'), 400
        
        features: List[str] = request_data.get('features') or []
        if not isinstance(features, list):
            return jsonify(success=False, code='invalid-request', message='Invalid features (must be list)'), 400
        
        for feature in features:
            if not isinstance(feature, str):
                return jsonify(success=False, code='invalid-request', message=f'Invalid feature (must be string): {feature}'), 400

        if laboratory not in lde_config.external_users[g.external_username].laboratories:
            return jsonify(success=False, code='invalid-request', message=f'User {g.external_username} is not authorized to reserve in {laboratory}'), 400
        
        back_url = request_data.get('backUrl')
        if not back_url:
            return jsonify(success=False, code='invalid-request', message='Missing backUrl'), 400
        
        lab_max_time = lde_config.laboratories[laboratory].max_time
        max_time = request_data.get('maxTime', lab_max_time)

        # max_time cannot be higher than max time of the laboratory
        max_time = min(max_time, lab_max_time)
        
        locale: Optional[str] = request_data.get('locale') or 'en'
        user_full_name = request_data.get('userFullName')
        client_initial_data = request_data.get('clientInitialData')
        if client_initial_data is not None and not isinstance(client_initial_data, dict):
            return jsonify(success=False, code='invalid-request', message='Invalid clientInitialData (must be object)'), 400

        try:
            server_initial_data = validate_server_data(request_data.get('serverInitialData'),
                g.external_username, laboratory, resources)
        except TrustedDataError as error:
            return jsonify(success=False, code='invalid-server-data', message=str(error)), 400

        identifier = secrets.token_urlsafe()
        request_id = request_data.get('requestId')
        generation = None
        if current_app.config.get('COLD_START_RECOVERY'):
            try:
                generation = admission_generation(redis_store)
            except AdmissionGenerationError:
                return jsonify(success=False, code='recovering', message='Laboratory is recovering'), 503
            if not request_id or request_data.get('requestGeneration') != generation:
                return jsonify(success=False, code='stale-request-generation',
                               message='Laboratory restarted; please reserve again'), 409
        if request_id is not None:
            if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', request_id):
                return jsonify(success=False, message='Invalid requestId'), 400
            identifier = hashlib.sha256((g.external_username + ':' + request_id).encode()).hexdigest()
            fingerprint = hashlib.sha256(json.dumps(request_data, sort_keys=True).encode()).hexdigest()
            # Claim before invoking admission. An interrupted claim must NEVER
            # repeat admission: status may exist even if the HTTP response was lost.
            claim = (claim_external_request(identifier, fingerprint, generation) if generation
                     else claim_external_request(identifier, fingerprint))
            if claim != 1:
                if claim == -3:
                    return jsonify(success=False, code='stale-request-generation',
                                   message='Laboratory restarted; please reserve again'), 409
                if claim == -1:
                    return jsonify(success=False, message='requestId was used for different parameters'), 409
                if claim == -2:
                    return jsonify(success=False, message='Retained reservation needs reconciliation'), 409
                status = sync_lua_scripts.get_reservation_status(identifier)
                if not status.status:
                    return jsonify(success=False, message='Request outcome is uncertain; reconciliation required'), 409
                return jsonify(success=True, **status.todict())

        reservation_request = ReservationRequest(
            identifier=identifier,
            group=None,
            laboratory=laboratory,
            resources=resources,
            features=features,
            external_user_identifier=user_identifier,
            user_identifier=g.external_username, 
            user_full_name=user_full_name,
            user_role='external',
            back_url=back_url,
            max_time=max_time,
            locale=locale,
            client_initial_data=client_initial_data,
            server_initial_data=server_initial_data or None,
        )

        try:
            if generation:
                reservation_status = add_reservation(reservation_request, generation)
            else:
                reservation_status = add_reservation(reservation_request=reservation_request)
        except AdmissionGenerationError:
            return jsonify(success=False, code='stale-request-generation',
                           message='Laboratory restarted; please reserve again'), 409

        response_data = reservation_status.todict()
        response_data.setdefault('message', 'Reservation added')
        return jsonify(success=True, **response_data)
    
    return jsonify(success=True, message='Not implemented')

@external_v1_blueprint.route('/reservations/<reservation_id>', methods=['GET'])
def reservation_get(reservation_id: str):
    """
    Get the current reservation status
    """
    previous_status = request.args.get("previous_status")
    previous_position = request.args.get("previous_position")
    if previous_position:
        try:
            previous_position = int(previous_position)
        except Exception as err:
            previous_position = None
    
    if previous_status:
        previous_reservation_status = ReservationStatus(status=previous_status, reservation_id=reservation_id, position=previous_position)
    else:
        previous_reservation_status = None

    # Max time is the maximum time the user is willing to wait if the state is the same
    # as the previous state. Otherwise, it does not affect the call and the result is returned
    # immediately
    default_max_time = 20
    try:
        max_time_waiting = float(request.args.get('max_time') or default_max_time)
    except:
        max_time_waiting = default_max_time

    max_time_waiting = min(max_time_waiting, default_max_time) # max_time cannot be higher than default_max_time

    reservation_status = get_reservation_status(g.external_username, reservation_id, previous_reservation_status=previous_reservation_status, max_time=max_time_waiting)
    if not reservation_status:
        return jsonify(success=False, message='Reservation not found'), 404

    return jsonify(success=True, **reservation_status.todict())

@external_v1_blueprint.route('/reservations/<reservation_id>', methods=['DELETE'])
def reservation_delete(reservation_id: str):
    """
    Cancel the reservation
    """
    result = cancel_reservation(g.external_username, reservation_id)
    return jsonify(success=True, cancelled=result)
