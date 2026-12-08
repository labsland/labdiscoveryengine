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

If any configured JSON check opts in, the resource's **entire composite health
sample** is taken only while unassigned. Checks are not selectively omitted and
the remaining checks are not mistaken for a full healthy result. Existing health
and its original timestamp remain unchanged while assigned or quarantined.

Redis WATCH guards the ownership key across the HTTP checks and final atomic
health write. An assignment change, including an acquire/release cycle, discards
the sample. Real idle failures still mark the resource broken. The default is
false; existing configurations and robot-only checkers retain their behavior.

This is not ownership or cleanup enforcement. Persistent ownership, failed-cleanup
quarantine, and backend cleanup confirmation still govern admission. This option
does not make failed cleanup healthy, remove owners, or shorten cleanup. An idle
sample is retried on the regular health-check interval (currently30 seconds).

## Proving a resource free (`recovery_only`)

A resource is withdrawn whenever LDE cannot confirm that a session ended (a
start with an unknown outcome, a cleanup that failed) and, for every resource,
at the start of each Redis generation. Its owner stays assigned meanwhile.

A `json-success` check with `idle_only: true` and `recovery_only: true` is the
laboratory's proof that the resource is free. LDE queries it only while the
resource is withdrawn, never for ordinary health:

```yaml
healthchecks:
  native-idle:
    type: json-success
    url: http://backend/healthcheck/native-idle
    timeout: 5
    idle_only: true
    recovery_only: true
```

The endpoint must be passive and answer HTTP 200 with `{"success": true,
"idle": true}` only when the resource has no session, access or pending work,
is restored, and no start can still act on it. Laboratories must reject any
start received more than 30 seconds after the time it carries
(`priority.queue.slot.start.timestamp` for weblablib, `schedule.start` for
labdiscoverylib) and end every session by themselves when its slot is over.

LDE reopens the resource after two "free" answers, the second one asked at
least 60 seconds after the first one arrived, if its owner, the Redis
generation and the absence of maintenance did not change in between. The
previous owner is released in the same atomic step. During maintenance the
laboratory is not asked at all.
If it fails again after reopening, LDE waits longer each time (5 minutes,
doubling up to one hour) and warns in the log and in the resource health.
A laboratory that does not answer keeps the resource withdrawn until it does.

A resource without such a check cannot prove that a session ended, so it
first waits the `reopen_after` of its laboratories (the largest one if several
share it), counted from its withdrawal or from the start of the generation,
without asking its laboratory. The default is `DEFAULT_REOPEN_AFTER`, 600 seconds:

```yaml
# laboratories.yml
robot-lab:
  max_time: 300
  reopen_after: 900   # seconds; 0 does not wait; never keeps it withdrawn
  resources: [robot-1]
```

Then the same rule applies to its ordinary checks: all of them must pass twice,
60 seconds apart, with the same owner and generation and no maintenance. A
resource with no checks reopens 60 seconds after the wait. This applies with
or without an owner, even one whose session could not be confirmed finished.
LDE warns when it reopens. With `never` the resource stays withdrawn with a
warning until its configuration changes (a number of seconds, or a native-idle
check) and LDE restarts. A restart of LDE starts the wait again.
When the wait is shorter than the longest `max_time` of those laboratories, LDE
warns at configuration load that the resource may reopen while an earlier
session is still open, and keeps starting.
