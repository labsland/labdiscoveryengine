"""Public, structural contract for recovery of independently implemented labs.

Implementations own deployment topology and physical operations. Values returned
as identities/baselines must be JSON-serializable; identities must change when
execution ownership changes. Methods raise on uncertainty instead of reporting
success. No inheritance, plugin registration, process manager or hardware role
is required.
"""
import json
from typing import Any, Protocol, Sequence


def validate_generation(value):
    """Return a JSON snapshot of the host and named Redis store generation.

    Extra fields may bind adapter configuration. No component schema is assumed.
    """
    if not isinstance(value, dict) or not isinstance(value.get('boot'), str) or not value['boot']:
        raise ValueError('Generation requires a nonempty host boot identity')
    stores = value.get('stores')
    if (not isinstance(stores, dict) or not stores.get('scheduler') or
            any(not isinstance(k, str) or not k or not isinstance(v, str) or not v
                for k, v in stores.items())):
        raise ValueError('Generation requires named Redis run IDs including scheduler')
    return json.loads(json.dumps(value, allow_nan=False))


class RecoveryAdapter(Protocol):
    resources: Sequence[str]

    def generation(self) -> dict:
        """Return {boot: host boot ID, stores: {scheduler: Redis run ID, ...}}.

        Validate storage or raise DependenciesUnavailable. Additional JSON fields
        may bind configuration; resource membership must remain stable within a
        generation. See validate_generation for the shared admission contract.
        """
        ...

    def ensure_dependencies(self, epoch: str) -> None:
        """Fence writers before recovering unavailable dependencies; preserve data."""
        ...

    def fence_scheduler(self, epoch: str) -> None:
        """Stop assignment and prove all previous scheduler execution has ended."""
        ...

    def fence_central(self, resource: str, epoch: str) -> None:
        """Prove the resource's writers to shared ownership storage have stopped."""
        ...

    def interrupt_sessions(self, epoch: str) -> None:
        """Terminate previous ownership after the global fence; never resume it."""
        ...

    def hold(self, resource: str, epoch: str) -> None:
        """Exclude assignment, respecting independent maintenance ownership."""
        ...

    def fence(self, resource: str, epoch: str) -> None:
        """Stop all old resource execution and prove quiescence, including children."""
        ...

    def interrupt_resource_sessions(self, resource: str, epoch: str) -> None:
        """Terminate the active owner's reservation, preserving unassigned requests."""
        ...

    def retire(self, resource: str, epoch: str) -> None:
        """Retire only fenced, explicitly owned work; preserve unrelated work."""
        ...

    def restore(self, resource: str, epoch: str) -> Any:
        """Establish the resource-specific baseline and return its evidence."""
        ...

    def verify(self, resource: str) -> Any:
        """Verify the baseline and return the current execution identity."""
        ...

    def ready_identity(self, resource: str) -> Any:
        """Return current execution identity or raise when readiness is uncertain."""
        ...

    def release(self, resource: str, epoch: str) -> None:
        """Atomically release only this epoch's hold, after all checks succeed."""
        ...

    def scheduler_identity(self) -> Any:
        """Return the scheduler execution identity or raise on uncertainty."""
        ...

    def start_scheduler(self, epoch: str) -> Any:
        """Start assignment while preserving resource exclusions; return identity."""
        ...
