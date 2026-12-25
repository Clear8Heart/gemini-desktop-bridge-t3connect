# Run every API Bridge turn in Gemini Desktop Task mode

The 0.3.0 API Bridge will expose a single execution mode so clients can use the same task lifecycle regardless of their wire protocol. OpenAI Chat Completions is the first compatibility target, followed by OpenAI Responses and Anthropic Messages, alongside the native Bridge API. A chat-shaped endpoint always uses a Native Task, even for a short question.

## Consequences

- Require task authorization before dispatch. Exclude Chat mode from the new model list. Reject explicit Chat mode, legacy `-chat` requests and chat-only credentials without creating a task or silently escalating privileges. Preserve the installed M6 adapter during migration.
- Advertise stable model names such as `gemini-helium`, `gemini-neon`, `gemini-carbon` and `gemini-auto`. Discover models from the live Task catalog. Resolve saved ACP IDs, Hydrogen and legacy task aliases to the corresponding model. Preserve existing favorites and historical bindings.
- Map `auto`, `low`, `medium`, `high` and `max` to the selected model’s actual capabilities. Reject an unsupported explicit setting. Verify the selected model and effort on the execution node before submission, including after a node change.
- Keep sync, environment selection, goals, SuperAgent, handoff, user input, attachments, steering and model changes in shared execution services. The native API covers behavior that a standard client cannot express. Validate each protocol with real clients before migrating their ACP traffic.
