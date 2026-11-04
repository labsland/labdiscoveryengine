Public recovery contract
========================

LDE coordinates reservation safety across execution or storage restarts. Its
recovery library does not require any particular laboratory hardware, component
layout, backend implementation, deployment tool or process manager.

The standalone ``lde-recovery`` distribution exports ``lde_recovery``; the LDE web
application exposes the same source as ``labdiscoveryengine.recovery``. It can be
built and tested without private repositories or packages. Redis is the only
standalone runtime dependency; Flask and deployment tooling are not required.

Adapter responsibilities
------------------------

Implement the structural ``RecoveryAdapter`` contract in ``contract.py`` and pass the
object to ``Coordinator(adapter, persistent_directory)``. ``resources`` is a stable
sequence of resource identifiers. LDE never inspects the adapter's topology.
An implementation may control one process, multiple devices, or an external
service. It need not have a controller, programmer or separate backend process.

The coordinator closes durable admission before invoking these phases:

1. Validate generation, fence scheduler and shared-storage writers.
2. Interrupt previous active ownership; do not resume interrupted sessions.
3. Hold each resource, fence its old execution, retire its scoped pending work.
4. Restore and verify an implementation-defined baseline.
5. Release only the matching hold and permit assignment to verified resources.

Identity and baseline values must be JSON-serializable. An identity changes when
execution ownership changes. Adapters must raise on failure or uncertainty;
``verify`` returning means the baseline has actually been established. Repeating a
phase after a crash must be safe. An adapter must not interpret an empty store,
a living process or a successful HTTP response alone as proof of a cold boundary.

A failed resource stays excluded while independent resources can recover. A
shared generation change closes all admission. Independent maintenance ownership
must not be overridden. ``DependenciesUnavailable`` requests dependency recovery
behind a durable closed receipt; it does not authorize clearing storage.

Public supporting contracts
---------------------------

- ``state``: atomic journals, locking and trusted receipt reads.
- ``admission.snapshot``: fail-closed receipt validation, optionally for a resource.
  Applications choose their own HTTP routes and session integration.
- ``scheduler``: atomic LDE ownership transitions. These use LDE's reservation
  schema but contain no hardware or component semantics.
- ``ownership``: guards for late scheduler processors.
- ``redis_connection``: generation-bound Redis connections, including reconnects
  and pipelines. Launch generation bindings are supplied by the caller.

Deployment adapters own executable paths, host transports, process containment,
component commands, hardware/configuration schemas, migration and rollback.
They depend on this contract; this library never imports or discovers them.

Verification
------------

``tests/test_lab_recovery.py`` exercises the coordinator with an independent adapter
and no component packages, including crash boundaries, stale identities and
per-resource isolation. ``tests/test_recovery_public_boundary.py`` prevents private
integration modules and dependencies from entering the public recovery package.
``tests/test_lab_recovery_redis.py`` checks real Redis assignment/interruption races.

Generation and admission
------------------------

``generation()`` returns a JSON object with ``boot`` (the host boot ID) and ``stores``
(a mapping from store names to Redis ``INFO server`` run IDs, including ``scheduler``).
For example: ``{"boot": "host-boot-id", "stores": {"scheduler": "redis-run-id"}}``.
Extra JSON fields may bind adapter configuration. The coordinator validates and
snapshots this shape before touching services. Resource membership must be stable
within a generation; a topology change must change the generation too.

``admission.snapshot(path, stores, resource)`` reads a trusted version-1 receipt,
checks the local boot ID, exact store names and current Redis run IDs, and requires
a managed phase, started scheduler and ready resource before returning its epoch.
The ``stores`` argument maps the same names to Redis URLs. Failure closes admission.
Applications must provide their own routing/session integration and provision the
root-owned receipt directory; they do not need any particular deployment adapter.

``LAB_RECOVERY_EXPECTED_REDIS_STORES`` supplies launch bindings to ``fenced_redis`` as
JSON: ``[{"identity": {"host": "127.0.0.1", "port": 6379, "db": 0}, "run_id": "<40 lowercase hex characters>"}]``.
For Unix sockets, identity is ``{"path": "/path/to/redis.sock", "db": 0}``.
Each connection must match exactly one binding; ``localhost`` normalizes to
``127.0.0.1``. Bindings must be established by the launcher before application
initialization. A changed run ID rejects reconnection and requires recovery.
