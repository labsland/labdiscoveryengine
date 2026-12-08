Maintenance
===========

Maintenance withdraws idle resources without a synthetic reservation. Allocation
checks the non-expiring ``:maintenance`` key before popping a queue, maintained
resources are unavailable to discovery, and a resource under maintenance never
reopens, even if its laboratory reports it free (LDE warns instead).

.. code-block:: shell

   lde maintenance on fpga-1 fpga-2     # prints the token
   lde maintenance list
   lde maintenance off fpga-1 <token>   # it reopens once its laboratory proves it free

Acquisition yields to assignments and queued work. The resource and token are
saved in ``MAINTENANCE_STATE_DIR`` (by default ``maintenance/`` inside the
deployment directory) before maintenance is confirmed, and deleted after it
ends. At every Redis generation the scheduler reapplies these records before
admitting anything, so maintenance survives an empty database, a truncated AOF
or an old copy. Redis also notes which maintenance comes from a record, so a
maintenance restored from an old copy after its record was deleted ends (the
resource then reopens by the usual rule), and a newer record replaces it. A lock
on the folder keeps commands and reapplication apart. If a command fails midway,
``list`` shows any record it left, and repeating ``off`` with the same token is
safe.

Ending maintenance withdraws the resource, even if it was serving before: it
reopens, releasing any owner restored from an old copy, only by the usual rule
(:doc:`redis_durability`), and no proof gathered before the maintenance counts.
A damaged record keeps only its own resource in maintenance; ``list`` shows the
token that ends it.

External recovery adapters may use ``labdiscoveryengine.scheduling.maintenance``
directly (``acquire``, ``owned``, ``release_verified``; pass the folder for the
same durability) and keep their own journals in the same folder
(``SERIAL_RECOVERY_STATE_DIR`` is accepted as its former name): unfinished
journals (``<resource>.json`` with a phase other than ``closed`` or ``skipped``)
are reapplied the same way, and a journal without a valid resource, owner or
phase keeps only its own resource in maintenance (token ``damaged-journal``);
once the journal is repaired, the next generation gives the resource back to the
adapter, or to the usual checks if the journal is closed. The reapplication
never ends or replaces an adapter's maintenance. Repeating ``acquire`` with the same token
may find an earlier owner (for example restored from an old copy): it then
raises ``ResourceNotIdle``, the maintenance stays held, and the adapter must not
intervene. A lost response or unknown operation outcome must preserve the
journal. Adapters own device protocols, backend occupancy checks
and reconciliation; LDE ownership alone does not prove a backend idle.
