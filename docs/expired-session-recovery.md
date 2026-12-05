# Expired session recovery

The default for a resource without this configuration is an indefinite terminal
assignment when LDE cannot confirm cleanup. To opt in on a physical resource in
`resources.yml`, configure:

```yaml
robot-1:
  # Other resource fields omitted.
  expired_session_recovery:
    grace_seconds: 600
    checker_laboratory: private-robot-checker
    readiness_check: native-idle
    checker_check: robotchecker
  healthchecks:
    native-idle:
      type: json-success
      idle_only: true
      recovery_only: true
      url: http://127.0.0.1:8000/native-idle
    robotchecker:
      type: robotchecker
      url: https://checker.example.invalid/status/robot-1/
```

`grace_seconds` defaults to 600 when the policy is present. Use
`expired_session_recovery: {grace_seconds: infinite}` to explicitly retain
terminal holds indefinitely. The policy belongs to the physical resource so its
student and checker aliases share the same ownership.

The passive readiness endpoint must return both `success: true` and `idle: true`
only when the native lab is safe to book, including when a previous start reply
was lost. A generic liveness or hardware health endpoint is insufficient. Verify
the native owner, start and cleanup lifecycle before enabling the policy. Keep
the checker laboratory accessible only to the checker credentials and configure
it to bypass the ordinary health filter.

`recovery_only: true` keeps the idle endpoint out of ordinary health checks.

The worker waits until the stored session deadline plus the grace period. When
there is no native session ID it also waits past the initialization deadline by
the same margin. Only terminal assignments marked during an opted-in start can
transfer. An existing maintenance marker, a real booking or a changed Redis
generation preserves the hold. This policy is for resources with the standard
ownership store. Managed lab recovery and serial recovery use their separate
ownership protocol. The new policy cannot be combined with those protocols or
with `recover_rejected_starts` on the same resource.

After transfer, only the configured checker can acquire the resource. Student
queue entries retain their original order. LDE requires both confirmed native
disposal of that checker reservation and a positive checker response with the
matching `reservation_sha256` before reopening. A manual checker success or a
cached result from a different booking cannot clear this restriction. Rollback
to an older LDE keeps the checker-only hold closed. Complete or reconcile an
in-progress handoff before removing the pilot configuration.
