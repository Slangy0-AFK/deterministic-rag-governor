# Production storage adapter design

SQLite remains the default for small, single-instance deployments. The current
implementation directly uses SQLite and is not safe to run as a multi-node
service with a shared database file. WAL mode does not provide distributed
coordination.

Before enabling multiple governor instances, introduce a storage boundary and
implement it with a transactional production database. The adapter must provide
the following semantics rather than only matching the current SQL operations:

- **Agent budget:** atomically reserve a unit only when sufficient balance is
  available. Refund a reservation on generation failure, and make reserve and
  refund operations idempotent by request ID so retries cannot double-charge or
  double-refund.
- **Rate limiting:** atomically enforce the per-agent rolling window across all
  instances; rejected requests must not consume a slot.
- **Caches:** store answer and retrieval entries with a document-version
  fingerprint, and never return an entry for a different version.
- **Audit log:** append entries in one globally ordered sequence, with the
  previous hash and new entry committed atomically. Concurrent appends must not
  fork the chain.
- **Checkpoints:** read a consistent entry count and chain head, and verify an
  externally retained checkpoint against the corresponding log prefix.
- **Migrations and recovery:** version the schema, document backup/restore, and
  preserve audit verification across upgrades and restores.

The adapter should expose domain operations for these transactions, not a
generic connection that lets request handlers implement their own locking.
Keep the SQLite implementation behind the same contract for local deployments.
The production backend should be selected explicitly by configuration and
validated with multi-connection concurrency and failure-recovery tests before
multi-node rollout.

Regardless of backend, store audit checkpoints outside the governor's
administrative boundary in append-only or immutable storage. A hash chain stored
only beside its log cannot independently detect a privileged rewrite of the
entire database.
