import abc
import datetime
import math
import aiohttp
from typing import Optional, Tuple

from labdiscoveryengine.data import Resource
from labdiscoveryengine.scheduling.data import ReservationRequest
from labdiscoveryengine.scheduling.keys import ResourceKeys

from labdiscoveryengine.utils import lde_config

class LaboratoryStartRejected(Exception):
    """The laboratory explicitly rejected the start. Cleanup is unconfirmed."""


class AbstractResourceClient:
    """
    HTTP client wrapper for LabDiscoveryLib and WebLabLib (backwards compatibility) 
    """

    __meta__ = abc.ABCMeta

    def __init__(self, resource: Resource, recovery_epoch: Optional[str] = None):
        self.resource = resource
        self.base_url = resource.url
        if self.base_url.endswith('/'):
            self.base_url = self.base_url[:-1]
        self.resource_keys = ResourceKeys(resource.identifier)
        self.auth = aiohttp.BasicAuth(resource.login, resource.password)
        headers = {}
        # Captured by the atomic assignment, never inferred from current readiness.
        if recovery_epoch:
            headers['X-Lab-Recovery-Epoch'] = recovery_epoch
        self.client_session: Optional[aiohttp.ClientSession] = aiohttp.ClientSession(
            auth=self.auth, headers=headers, connector=aiohttp.TCPConnector(keepalive_timeout=2)
        )

    async def __aenter__(self):
        await self.client_session.__aenter__()
        return self
    
    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.client_session.__aexit__(exc_type, exc_value, traceback)

    @staticmethod
    def create(resource: Resource) -> "AbstractResourceClient":
        """
        Create a client for the given resource
        """
        if resource.api.startswith('weblablib'):
            return WebLabLibResourceClient(resource)
        else:
            return LabDiscoveryLibResourceClient(resource)

    @abc.abstractmethod
    def _get_url(self, path: str):
        "Get the URL using the proper suffix"

    @abc.abstractmethod
    def _get_start_body(self, reservation_request: ReservationRequest) -> dict:
        "Create the body for the POST /sessions/ request in the appropriate format"
    
    async def start(self, reservation_request: ReservationRequest) -> Tuple[str, str]:
        """
        Start a reservation in labdiscoverylib
        """
        url = self._get_url("/sessions/")

        from labdiscoveryengine.scheduling.trusted_data import validate_request
        validate_request(reservation_request, self.resource, config=lde_config)
        body = self._get_start_body(reservation_request)

        async with self.client_session.post(url, json=body) as response:
            response.raise_for_status()
            result: dict = await response.json()
        
        if not isinstance(result, dict):
            raise ValueError('Invalid laboratory start response')
        if result.get('error') or result.get('success', True) == False:
            # A laboratory may echo private context in its error. Never log it.
            # Both libraries omit the session fields on rejection. Zero is a valid native ID.
            if (response.status == 200 and not response.history
                    and result.get('error', True) is True and result.get('success', False) is False
                    and result.get('url') is None and result.get('session_id') is None):
                raise LaboratoryStartRejected('Laboratory rejected session initialization')
            raise ValueError('Ambiguous laboratory start response')
        
        url = result.get('url')
        ldl_session_id = result.get('session_id')
        if type(ldl_session_id) is int:
            ldl_session_id = str(ldl_session_id)
        if not all(isinstance(value, str) and value.strip() for value in (url, ldl_session_id)):
            raise ValueError('Laboratory start response missing URL or session ID')
        return url, ldl_session_id
    
    async def get_should_finish(self, session_id: str) -> int:
        """
        Return the time left in the lab
        """
        url = self._get_url(f"/sessions/{session_id}/status")

        # Polling is idempotent. A proxy may close an idle pooled connection
        # just as it is reused; retry once without abandoning the reservation.
        # Session creation and other mutations are deliberately not replayed.
        for attempt in range(2):
            try:
                async with self.client_session.get(url) as response:
                    response.raise_for_status()
                    result: dict = await response.json()
                value = result.get('should_finish') if isinstance(result, dict) else None
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or result.get('error')
                        or result.get('success') is False):
                    raise aiohttp.ClientError('Invalid laboratory status response')
                return value
            except aiohttp.ServerDisconnectedError:
                if attempt:
                    raise
    
    delete_on_finish = True

    async def finish(self, session_id: str) -> float:
        """
        Call dispose on the laboratory. If the laboratory has not finished
        cleaning resources, it will return {"should_finish": 10} with a
        positive number, and we should wait fo that one and call again
        until it is a negative number.
        """
        url = self._get_url(f"/sessions/{session_id}")

        if self.delete_on_finish:
            async with self.client_session.delete(url) as response:
                response.raise_for_status()
                result: dict = await response.json()
        else:
            body = {
                "action": "delete"
            }
            async with self.client_session.post(url, json=body) as response:
                response.raise_for_status()
                result: dict = await response.json()

        if not isinstance(result, dict) or result.get('error') or result.get('success') is False or result.get('error_code'):
            raise ValueError('Laboratory rejected cleanup')
        if 'should_finish' in result:
            value = result['should_finish']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError('Invalid cleanup completion value')
            return value
        # Both supported libraries explicitly return Deleted after waiting for
        # disposal. Not found / Unknown op / arbitrary JSON are not completion.
        if result.get('message') == 'Deleted':
            return -1
        raise ValueError('Laboratory cleanup completion is unconfirmed')
        
class LabDiscoveryLibResourceClient(AbstractResourceClient):
    """
    HTTP Client wrapper of the LDL client
    """
    def _get_url(self, path: str):
        return f"{self.resource.url}/ldl{path}"
    
    def _get_start_body(self, reservation_request: ReservationRequest) -> dict:
        now = datetime.datetime.now(datetime.timezone.utc)
        laboratory = lde_config.laboratories[reservation_request.laboratory]
        return {
            'request': {
                'locale': reservation_request.locale,
                'ldeReservationId': reservation_request.identifier,
                'user': {
                    # User data
                },
                'server': {
                    # Server data
                },
                'backUrl': reservation_request.back_url,
            },
            'laboratory': {
                'name': laboratory.identifier,
                'category': laboratory.category,
            },
            'user': {
                'username': reservation_request.external_user_identifier or reservation_request.user_identifier,
                'unique': reservation_request.unique_username,
                'fullName': reservation_request.user_full_name,
            },
            'schedule': {
                'start': now.isoformat(),
                'length': reservation_request.max_time,
            }
        }

class WebLabLibResourceClient(AbstractResourceClient):
    """
    HTTP Client wrapper of the weblablib client
    """
    # call POST on finish
    delete_on_finish = False

    def _get_url(self, path: str):
        return f"{self.resource.url}/weblab{path}"

    def _get_start_body(self, reservation_request: ReservationRequest) -> dict:
        now = datetime.datetime.now(datetime.timezone.utc)
        laboratory = lde_config.laboratories[reservation_request.laboratory]
        client_initial_data = dict(reservation_request.client_initial_data or {})
        client_initial_data.setdefault('back', reservation_request.back_url)
        client_initial_data.setdefault('back_url', reservation_request.back_url)
        client_initial_data.setdefault('backUrl', reservation_request.back_url)
        from labdiscoveryengine.scheduling.trusted_data import validate_request
        server_initial_data = validate_request(reservation_request, self.resource, config=lde_config)
        return {
            'client_initial_data': client_initial_data,
            'server_initial_data': {
                'request.locale': reservation_request.locale,
                'request.username': reservation_request.external_user_identifier or reservation_request.user_identifier,
                'request.username.unique': reservation_request.unique_username,
                'request.full_name': reservation_request.user_full_name,
                'request.experiment_id.experiment_name': laboratory.identifier,
                'request.experiment_id.category_name': laboratory.category,

                'reservation_id': reservation_request.identifier,

                'priority.queue.slot.length': reservation_request.max_time,
                'priority.queue.slot.start': now.isoformat(),
                'priority.queue.slot.start.utc': now.isoformat(),
                'priority.queue.slot.start.timestamp': now.timestamp(),
                **server_initial_data,
            },
            'back': reservation_request.back_url,
        }
