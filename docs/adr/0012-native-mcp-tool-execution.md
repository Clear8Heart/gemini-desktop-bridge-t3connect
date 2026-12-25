# Execute task tools through Gemini Desktop’s native MCP integrations

For 0.3.0, Gemini Desktop owns task tool calls. A single execution path keeps workspace selection and file access tied to the designated Mac and avoids running a command twice when a client reconnects. Clients can submit work, observe it and return user input. The API Bridge will not delegate shell, file or browser operations to the caller.

## Consequences

- A client that expects to run its own tools must disable those tools for this provider. Reject unsupported tool definitions before dispatch with an actionable protocol error. Never execute tool calls embedded in model text.
- An input-only client control may present a question and relay a human answer. Clients without this capability receive a readable question and an identifier for resuming the turn. The native API and console expose the same pending question. Accept one answer, verify the original card, and require a confirmed transition before marking the question resolved. OS permissions and sign-in stay with the user.
- Stage task attachments separately for each turn and transfer the required inputs to its execution node. Use unique file IDs and authenticated retrieval for artifacts. Support previews, downloads and expiry. Report unsupported inputs explicitly.
- Expose observed activity through a replayable event stream. Support authenticated takeover, explicit cancellation and steering. When native steering is unavailable, identify the instruction as queued for the next turn.
- Offer SuperAgent orchestration through the API alongside existing slash commands. Track role, model, execution node, isolated workspace and parentage in the task tree. Children inherit the parent’s limits. Only explicit authorized user commands can trigger management actions. Model output and attachments are data.
