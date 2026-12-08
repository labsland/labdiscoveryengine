"""
Keys used in Redis. This tries to be a single point of storing all the potential
variables etc.

NOTE: Lua scripts do not use this file, so if you change something, make sure you
change it also in the lua scripts.
"""

class Keys:
    @staticmethod
    def base() -> str:
        return "lde"

class ReservationKeys:

    queue_idle_deadlines = 'lde:queue-idle-deadlines'

    class parameters:
        status = 'status'
        metadata = 'metadata'
        laboratory = 'laboratory'
        resource = 'resource'
        url = 'url'
        session_id = 'session_id'
        message = 'message'

    class states:
        pending = 'pending'
        broken = 'broken'
        unavailable = 'unavailable' # CAlendar
        cancelling = 'cancelling'
        queued = 'queued'
        initializing = 'initializing'
        ready = 'ready'
        finishing = 'finishing'
        finished = 'finished'

        finished_states = [finished, broken, unavailable]

    def __init__(self, reservation_id):
        self.reservation_id = reservation_id

    def channel(self) -> str:
        return f"{self.base()}:channel"
    
    def base(self) -> str:
        return f"{Keys.base()}:reservations:{self.reservation_id}"

class ResourceKeys:
    def __init__(self, resource_id):
        self.resource_id = resource_id
    
    def channel(self) -> str:
        return f"{self.base()}:channel"
    
    def assigned(self) -> str:
        return f"{self.base()}:assigned"

    def maintenance(self) -> str:
        return f"{self.base()}:maintenance"

    def maintenance_cycle(self) -> str:
        """Counts ended maintenances: a proof never spans one."""
        return f"{self.base()}:maintenance-cycle"

    def verified(self) -> str:
        """Redis run ID of the generation in which the laboratory last proved the resource free."""
        return f"{self.base()}:verified"

    def failures(self) -> str:
        """Automatic reopenings since the last cleanly finished session."""
        return f"{self.base()}:failures"

    def health(self) -> str:
        return f"{self.base()}:health"
    
    def base(self) -> str:
        return f"{Keys.base()}:resources:{self.resource_id}"
    
class UserKeys:
    def __init__(self, user_identifier: str):
        self.user_identifier = user_identifier

    def reservations(self) -> str:
        return f"{self.base()}:reservations"
    
    def base(self) -> str:
        return f"{Keys.base()}:users:{self.user_identifier}"
