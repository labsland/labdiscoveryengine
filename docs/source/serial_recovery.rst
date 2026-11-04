Maintenance recovery journals
=============================

LDE exposes maintenance ownership and persistent journals for external recovery
adapters. Acquisition yields to assignments, queues and in-flight health probes.
Allocation checks the non-expiring ``:maintenance`` key before popping a queue;
maintained resources remain unavailable to normal discovery.

The scheduler accepts ``SERIAL_RECOVERY_STATE_DIR`` and a comma-separated
``SERIAL_RECOVERY_RESOURCES`` list. Before publishing its Redis-epoch capability,
it restores unfinished recovery and health-probe intentions from durable journals.
Old epochs cannot allocate. A probe records durable intent and revalidates its
captured epoch/token before sending HTTP. Canceling a client does not prove the
remote operation stopped. Completed probes close their own journals and
compare-delete their own markers.

``labdiscoveryengine.scheduling.serial_recovery`` retains journal read/write helpers
for compatibility. It no longer provides a recovery CLI: invoking it with
``python -m`` exits unsuccessfully with migration guidance. Deployment owners must
replace old service invocations with their chosen external adapter. Importing the
journal helpers does not execute a recovery operation or load a private adapter.

External adapters own device protocols, backend occupancy checks, process launch,
qualification and reconciliation. A lost response or unknown operation outcome
must preserve the journal and maintenance fence. Do not expire ownership or
mutate reservations merely to unblock a resource. Update scheduler code only when
all allocation writers honor this contract and existing probe intentions have
been accounted for.
