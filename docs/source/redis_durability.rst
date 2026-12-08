Redis durability and recovery
=============================

Production requirement
----------------------

LDE uses Redis for queues, reservation metadata, ownership and lifecycle state.
This is operational state, not a reconstructible cache. Production deployments
must provide persistent Redis storage and a fail-closed recovery procedure.
Setting ``REDIS_URL`` does not configure persistence. Disposable development/test
Redis must never control physical laboratories.

Recommended baseline:

* Dedicated Redis process or equivalent isolated managed database on durable
  storage. Logical database numbers do not isolate persistence.
* AOF enabled with ``appendfsync everysec`` or ``always``; periodic snapshots for
  backups. Snapshots alone can lose substantial recent state.
* ``maxmemory-policy noeviction``: expose capacity errors rather than silently
  losing ownership. Monitor memory, disk, AOF write/rewrite and snapshot failures.
* Restricted access and tested backups: metadata can contain personal information
  and session credentials. One persistent process is not high availability.

Every-second fsync can lose recent writes during a crash. Even synchronous
persistence cannot atomically commit both Redis and a physical lab's HTTP side
effects. Stored state must not be mistaken for proof of hardware state.

Recovery after a restart
------------------------

Every start of the Redis server is a new generation (its ``run_id``). LDE never
serves or starts anything from a previous generation, and needs no operator
step after a restart, a truncated AOF, an empty database or an old copy:

#. Reservations created in another generation report ``broken`` ("Laboratory
   restarted; please reserve again") and their queue entries are discarded. A
   retried ``requestId`` creates a new reservation identifier, so late replies
   for the old one cannot act on the new one. A request admitted just before a
   restart is not stored after it: the client gets HTTP 503 and retries.
#. The scheduler stops the previous generation's workers and reapplies
   persistent maintenance before admitting anything.
#. Every resource stays withdrawn, keeping any recovered owner, until its
   laboratory proves it free in the current generation (see
   ``docs/idle-readiness-health.md``). Resources become available one by one,
   as soon as each is proven free.

Persistence (``appendfsync always``) reduces how often this happens; it is not
required for safety. Stored state is never taken as proof of hardware state:
only the laboratory's answer is.

Planned migration
-----------------

Drain users and stop all writers before copying a scheduler database. Preserve
values/types and absolute expirations, verify the copy and retain restricted
rollback artifacts. Switch web and workers together. Never run two schedulers
with independent ownership copies for the same boards. Once new reservations
begin, rollback requires another drain/reconciliation; never restore an old
snapshot over live ownership. Do not use ``FLUSHDB``/``FLUSHALL`` for recovery.

References
----------

* `Redis persistence <https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/>`_
* `Logical databases <https://redis.io/docs/latest/commands/select/>`_
