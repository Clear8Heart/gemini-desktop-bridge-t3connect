# Keep turns independent of connections and honor explicit node selection

A standard client can resend the entire history without identifying a conversation, and a long-running task can outlive the connection that started it. The API Bridge will support both standalone requests and explicit API Sessions. A durable turn ID identifies work independently of its client connection or current Native Task.

## Consequences

- With a session identifier, scope the binding to the authenticated client and allow at most one current Native Task. Without one, treat the supplied history as a standalone request. Never infer a binding from a shared credential, `user` or prompt similarity.
- Keep standard streaming and non-streaming responses. The native API provides submission, status, event replay, input and cancellation through `/v1/turns` and the corresponding per-turn resources. Disconnecting leaves work running. Explicit cancellation addresses a specific turn. Use a caller-scoped idempotency key to deduplicate retries across entry nodes, and resume events from a cursor.
- Treat an explicit API target such as `gemini-neon@lamac` as a Pinned Execution Node. If unavailable, report that condition without submitting on another Mac. Requests without an explicit target remain eligible for automatic placement subject to binding and single-writer rules. Keep the default model list free of node-specific duplicates.
- This narrows the soft preference described in ADR 0005 for new API requests. The existing ACP route retains its documented behavior during migration. Changing a task’s execution environment must not silently change the workspace of an explicitly pinned turn.
