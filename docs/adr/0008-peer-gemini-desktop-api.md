# Serve Gemini Desktop clients from any participating Mac

For 0.3.0, the API Bridge will serve multiple clients using the existing signed-in Gemini Desktop installations. Each Mac can be both an API Entry Node and an Execution Node, so a new request can enter through another reachable Mac when the usual entry is offline. Automatic placement retains the pool’s weights, standby behavior and conversation bindings. Explicit API node selection is strict under ADR 0011. The legacy ACP preference behavior is documented in ADR 0005.

## Consequences

- Use the Gemini Desktop subscription and local desktop capabilities. This decision excludes an automatic fallback to the paid Google Gemini API and routing to unrelated providers.
- All entry nodes must prevent duplicate submissions and enforce a single writer for a bound task. Losing the connection to an execution node after submission leaves the turn uncertain until reconciled. Another entry node must not submit it again on that evidence alone.
- Quitting the menu bar leaves background services running. Draining a node stops new work while allowing existing turns to finish. Stopping the Bridge is a separate explicit action.
- The production ACP route through `win-mac` stays available during migration. Peer entry is a design target, not a claim about the current release.
