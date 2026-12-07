# External resource discovery and exact selection

`GET /external/v1/laboratories/<laboratory>/resources` uses existing HTTP Basic
external-user authentication. The laboratory must belong to that principal;
unauthorized and missing laboratories both return 404. Responses are `no-store`.

Version 1 returns `laboratory`, `revision`, `observed_at` (Unix seconds),
`max_time`, `selection_safe`, `capabilities` and `resources`. Each resource contains
canonical `id`, `label`, `features`, coarse `state`, `health`, `health_checked_at`.
Only that laboratory's configured members appear. No credentials, service URLs,
other users or reservation identifiers are exposed. Internal routing/configuration
changes affect the opaque revision. A maximum of 1000 resources is supported.
Capabilities include `resource_selection`, `assigned_resource` and
`idempotent_admission`; clients requiring retry-safe admission must check all three.

Discovery reads Redis snapshots, not physical probes. Missing ownership is reported
as `unknown`, not proven idle. A retained broken/unknown owner is unavailable.
Health-bypass laboratories report `selection_safe=false`. Inventory is advisory:
clients must still reserve via the existing API with a nonempty singleton
`resources` list and any required `features`. An empty list still means the whole
pool for backward compatibility, so exact clients must never send one.

Reservation status includes `assigned_resource` when the scheduler records actual
assignment. It is not an echo of the requested resource. Existing clients can
ignore this additive response field.

Optional POST `requestId` (16–128 URL-safe alphanumeric/underscore/hyphen characters)
provides idempotent external admission. IDs are scoped to the external account and
bound to the complete JSON payload. Matching repeats return the same reservation
status, conflicting parameters return 409. A claim with uncertain admission also
returns 409 and must be reconciled, not retried using a new ID. Unassigned claims
are retained seven days; ownership/quarantine makes the claim persistent, and
verified release starts a new seven-day retention window. Clients must not reuse
expired IDs. The atomic claim also checks retained reservation state: even if an
older guard expired, existing state is never overwritten. Matching retained
fingerprints recover status; old state without a fingerprint returns 409 for
reconciliation. The storage script independently rejects duplicate IDs, and a
start-attempt marker prevents a stale pending state from initializing again.
Requests without `requestId` retain their
existing behavior. Failed authentication/admission validation occurs before claim.

## Ownership and rollout

The allocation Lua script checks resource ownership before consuming any queue.
Ownership has no TTL; verified cleanup releases only the matching owner atomically.
Lost start responses, interrupted initialization, missing metadata and uncertain
cleanup keep ownership and mark `reconciliation_required`. Restart and cancellation
do not release an unknown session. Malformed cleanup responses are not success.

Unassigned queue requests retain the existing one-hour expiry. Allocation skips
expired/terminal entries without recreating their hashes; it atomically makes an
assigned request's metadata/resource set persistent. The external account can
still poll/cancel its request from retained metadata after the legacy user-index
TTL expires. Verified release reinstates one-hour retention for terminal records;
quarantines remain persistent until explicit reconciliation. Missing cleanup state
is never interpreted as "already finished".

Cleanup accepts successful HTTP with an explicit finite numeric `should_finish`,
or the supported LDL/WebLabLib `{"message":"Deleted"}` acknowledgement. Positive
values require more waiting; negative values acknowledge completion. HTTP errors,
error flags, malformed data, `Not found` and `Unknown op` are uncertain, not
completion. This validates the library's acknowledgement, not the physical quality
of a lab's own disposal hook. Hardware restoration must still be qualified for
each lab. Legacy servers reporting only `Not found` need review; do not bypass
quarantine merely to preserve their old apparent availability.

Upgrade web and workers coherently after draining existing requests. Do not mix
older schedulers that ignore retained owners with the new quarantine behavior.
Persist/backup scheduler Redis: total data loss cannot be reconciled automatically
with physical hardware and requires admission to stop until ownership is verified.

Quarantined resources need explicit operator investigation of the exact lab and
session before reconciliation. Never delete an owner merely because a queue is
waiting. There is deliberately no force-release endpoint in this change.

Tests include isolated Redis Lua allocation/status, scoped discovery, idempotent
admission, lost startup, malformed cleanup, restart cancellation and stale-owner
release. They use vendor-neutral fake resources, not live equipment.

## Queue inactivity

New requests can wait up to one hour before assignment. During that time, each
authenticated status GET renews a queue inactivity deadline, which defaults to
120 seconds (`RESERVATION_QUEUE_IDLE_TIMEOUT`). Poll more frequently than the
configured limit. Set it to `0` to keep only the one-hour limit for new requests.
A request that stops polling is removed from all its candidate queues and
reports `finished` with an expiry message until the original request record
expires. An idempotent POST replay does not renew the deadline.

Queue inactivity applies until the scheduler claims a resource. It never
cancels a claimed session or releases a resource's ownership. Existing requests
created without an inactivity deadline keep their original TTL.

## Independent session deadlines

Resource assignment atomically records `initialization_deadline` using Redis
server time. `RESERVATION_INITIALIZATION_TIMEOUT` defaults to 300 seconds and must
be finite and positive. Queue waiting time is separate: the existing queue TTL
still applies before assignment. The worker records `session_deadline` once,
using the request's finite positive `max_time`, immediately before backend start;
initialization therefore consumes session time as it does in the backend schedule.
Restarting a worker never renews either recorded deadline. Pre-upgrade records
without these fields receive a one-time bound when a new worker processes them;
a coordinated cold upgrade already terminates old sessions.

The worker bounds start and status waits independently of backend replies,
including `should_finish=0`. Status polling also checks the persisted deadlines,
so a worker lost after assignment cannot leave a user waiting forever. Expiry is
latched in `deadline_expired` and hides the session URL and backend session ID.
A known session that uses its time budget reports `finishing` until cleanup
succeeds, then `finished`. Initialization timeouts, invalid deadlines and
failed cleanup report `broken`. A late ready response cannot revive the user session.

This marker does **not** release the hardware assignment or erase cleanup state.
A live worker disposes a known backend session and releases ownership only after
confirmed cleanup. An uncertain start or cleanup remains quarantined for the
existing recovery procedure. Ownership, epoch, Redis-generation, process and
maintenance protections are unchanged. No new service or scheduler is required.

### Redis deadline script compatibility

The assignment and status scripts enable effect replication before their first
write. Redis 4 rejects writes after `TIME` in its default script-replication mode;
effect replication also makes AOF replay preserve the original deadline and
terminal expiry marker. Keep this call ahead of queue/ownership mutations.
Run `tests/test_deadline_replication.py` and `tests/test_reservation_deadlines.py`
with Redis 4.0.9 and the current Redis binary on `PATH`; each test uses its own
local server. Existing cleanup, ownership, epoch and Redis-identity guards remain
required. A successful deadline test does not qualify a production rollout.
