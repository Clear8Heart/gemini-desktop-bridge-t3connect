# Ship Bridge runtimes together and update one Mac at a time

Gemini Bridge 0.3.0 will include its own Node and Python runtimes and all Bridge service dependencies. This increases package size and makes Bridge responsible for runtime updates, but an installed release no longer depends on a source checkout, Homebrew, Command Line Tools or the developer’s choice of runtime. Gemini Desktop still requires separate installation and sign-in, and project commands still use the user's development environment.

## Consequences

- Keep one application and one installer. Include the native console, signed desktop helper, Terminal Host, Desktop Commander, Terminal MCP, API Bridge, SuperAgent, initial configuration and migration tools. Preserve per-host signing requirements from ADR 0007. Build and signing tools belong on build machines.
- Check for releases automatically. Installation requires confirmation unless the user has opted into idle updates. A paired console may coordinate the rollout. Each Mac verifies its matching release, architecture, signature and hashes locally.
- Back up before replacement, drain one node, and ensure the remaining nodes can still form the majority required by ADR 0013. Do not replace a node with active, unresolved or uncertain work. Verify service health and rejoin the pool before draining the next node. On failure, restore the affected node, verify recovery and halt the rollout.
- Retain the three most recent verified versions for rollback on each Mac. Restoration remains local to that Mac and must preserve live project files and Gemini Desktop conversations.
