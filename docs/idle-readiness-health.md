# Idle-only readiness checks

`json-success` checks may opt in to `idle_only: true` when an endpoint reports
not-ready during legitimate initialization, use, or cleanup. For example, PD-LS
reports failure while restoring the default FPGA bitstream. Caching that sample
as idle hardware failure can incorrectly reject the next reservation.

```yaml
healthchecks:
  readiness:
    type: json-success
    url: http://backend/healthcheck
    timeout: 5
    idle_only: true
```

If any configured JSON check opts in, the regular composite health sample
runs only while the resource is unassigned and outside maintenance. Skipping
the sample preserves the previous result and timestamp. The separate
[reopening check](#reopening-a-withdrawn-resource) can query the laboratory
after its waiting period even if a failed reservation still owns the resource.

Redis WATCH guards the ownership key across the HTTP checks and final atomic
health write. An assignment change, including an acquire/release cycle, discards
the sample. Real idle failures still mark the resource broken. The default is
false; existing configurations and robot-only checkers retain their behavior.

The worker waits 30 seconds between rounds. The option leaves cleanup,
ownership and the withdrawal period unchanged.

## A failure while a request is queued

The scheduler checks the most recent published health again when it claims
the resource. A `broken` result drops only this resource from the pending
request. The existing queues of other candidates remain usable. If none
remain, the client receives `unavailable` and can reserve again. A new
healthy result makes the resource eligible for new requests.

A laboratory configured with `bypass_resource_health` keeps its exemption
even on a shared resource. Ownership, maintenance and verification in the
current Redis generation still apply. The scheduler does not probe the
device during assignment or move sessions that have already started.

## Reopening a withdrawn resource

A resource is withdrawn whenever LDE cannot confirm that a session ended (a
start with an unknown outcome, a cleanup that failed) and, for every resource,
at the start of each Redis generation. Its owner stays assigned meanwhile.

Nothing proves that a session ended, so the resource first waits the
`reopen_after` of its laboratories (the largest one if several share it),
counted from its withdrawal or from the start of the generation, without
asking its laboratory. The default is `DEFAULT_REOPEN_AFTER`, 600 seconds:

```yaml
# laboratories.yml
robot-lab:
  max_time: 300
  reopen_after: 900   # seconds; 0 does not wait; never keeps it withdrawn
  resources: [robot-1]
```

Then all of its checks must pass twice, the second one asked at least 60
seconds after the first one arrived, with the same owner and generation and no
maintenance. The previous owner is released in the same atomic step. During
maintenance the laboratory is not asked at all. A resource with no checks
reopens 60 seconds after the wait. This applies with or without an owner, even
one whose session could not be confirmed finished. LDE warns when it reopens.
If it fails again after reopening, the wait grows: 5 minutes, doubling with
each failure up to one hour, or its `reopen_after` if that is longer. With `never` the resource stays withdrawn
with a warning until its configuration changes to a number of seconds and LDE
restarts. A restart of LDE starts the wait again.
Laboratories must reject any start received more than 30 seconds after the
time it carries (`priority.queue.slot.start.timestamp` for weblablib,
`schedule.start` for labdiscoverylib).
When the wait is shorter than the longest `max_time` of those laboratories, LDE
warns at configuration load that the resource may reopen while an earlier
session is still open, and keeps starting.

The native-idle proof (`recovery_only: true`), `recover_rejected_starts` and
`expired_session_recovery` were retired. LDE refuses to load a configuration
that still names any of them, rather than run without the gate it expects.

## RobotChecker and public admission

On robots whose automatic course requires an LDE booking, configure a
`robotchecker` healthcheck with `admission_lab` (the existing private test
laboratory) and `token_env` (the service environment variable holding the
RobotChecker API token). Use an HTTPS status endpoint for the exact alias
without query parameters. Include an idle-only passive `json-success` probe.
Grant the private laboratory only to the checker. A normal laboratory must
never bypass health.

Only the passive checks prove technical release after the configured wait.
The generation, maintenance, ownership and two-sample rules still apply.
Reverification marks public health broken atomically until the automatic
course result and the passive checks pass. An absent, malformed, manual or
unreachable result prevents public use. Check connectivity and availability
of the checker before enabling this policy.

A test start invalidates the previous result. Until the matching reservation
digest is reported by the checker, ordinary requests cannot claim the robot.
The idle worker discards samples overlapping a reservation. The checker may
retry using its private laboratory after release. Health bypass cannot remove
an ownership hold or bypass maintenance. The result is the last published
verdict and has no age guarantee. Keep checking that the scheduled tests run.
