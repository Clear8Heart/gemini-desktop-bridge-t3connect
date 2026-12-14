# Gemini Desktop Bridge

## Agent skills

### Issue tracker

Issues are tracked as local markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five canonical triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

## Host & Signing Guardrails

- **Do not break TCC Accessibility when rebuilding `Gemini Desktop Bridge.app`**: always sign with the host's existing designated requirement and certificate leaf SHA-1:
  - `deemac`: `Project MCP Local Code Sign` (`26CBECF56A8BAB8F2BA25F35E22E9FBAA8CA8904`)
  - `win-mac`: `Gemini Desktop Bridge Local Code Sign` (`9F5D879511021CA3A5EF37E26A06B395C7B2F3F6` in `System.keychain`; do not use `build-gemini-bridge-native`'s mismatched `Gemini Bridge Local` cert)
- **Never run `script/build_and_run.sh` on `win-mac`**; `win-mac` runs `Gemini.app` under `maclator` (`local.gemini.native`) and `BridgeDaemon` under `local.gemini-desktop-bridge.native`.
- **Host steady-state differences**: `deemac` registers 50 tools at steady state in Gemini 1.153.4; `win-mac` registers 57 cold / 77 warm. Do not hardcode a single fixed tool count threshold in `BridgeGate`.
