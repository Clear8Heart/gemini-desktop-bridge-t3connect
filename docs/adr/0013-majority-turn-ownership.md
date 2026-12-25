# Require a majority to grant turn ownership across API entry nodes

Independent API entry nodes can receive the same retry while a previous submission is still being processed. In the three-Mac pool, at least two members must agree on a new execution grant or transfer. We accept reduced availability during a partition to avoid two nodes acting on the same request or bound Native Task.

## Consequences

- Tie the caller-scoped idempotency key from ADR 0011 to a durable turn ID. Record the owner, renewable lease, increasing ownership version and last heartbeat. Check the current version before dispatching effects and reject superseded owners. A pair of independent local locks does not provide this guarantee.
- Without a majority, defer new grants and transfers. Continue observing existing work where possible. Client disconnects do not cancel a turn.
- A majority can grant ownership but cannot establish that Gemini never received a previous submission. Lease expiry, a lost heartbeat or a missing reply alone never authorize resubmission. Reconcile against the previous owner and native history first. Preserve partial file changes for review before recovery.
- For a confirmed unsent turn, reselect only an eligible node. Honor explicit pins and account boundaries throughout recovery. See [scheduling and recovery](../scheduling-0.3.md).
