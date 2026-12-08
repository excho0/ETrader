# Experimental daily exposure ledger

This internal SQLite prototype stores account-scoped gross fill observations and
atomic reservations in base-currency millionths. Its snapshot is explicitly
unreconciled and never authorizes execution. It is not connected to order
submission, broker ingestion or an API route.

Reservations are retained even after terminal status because later fills may be
missing. This deliberately overstates exposure and can block indefinitely. The
caller supplies account, currency, trading-day timezone, valued fills and
execution evidence; none is independently verified by this class. It cannot
establish broker coverage, external activity, corrections, FX conversions,
product-specific valuation, or safe recovery across a disconnected session.

Use only synthetic/test inputs until broker reconciliation and operational
review are complete. Before any production consideration, define trading-day
boundaries, account/base-currency identity and conservative valuation; connect
verified broker executions and external activity; reconcile partial fills,
revisions and reservations; and test restarts and concurrency. LIVE remains
blocked; see [#8](https://github.com/excho0/ETrader/issues/8).

The database requires an existing private directory owned by the process user,
mode 0700, with safe ancestors. Database and SQLite sidecar files must be
regular, single-link, owner-only files; unsafe paths are rejected. The code
checks file identity around each transaction, but does not defend against a
privileged or same-user adversary or hostile filesystem/mount changes. It does
not encrypt data; protect backups and access separately. Paper and LIVE ledgers
are explicitly mode-bound and cannot share an existing database; old databases
without that identity require a reviewed offline migration.
