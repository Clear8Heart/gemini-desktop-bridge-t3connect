# Remove Gemini Connected Folder Coupling from Bridge Turns

> **Status**: Superseded (2026-12-14) — File and directory access is handled exclusively via the Terminal Bridge MCP; all `sharedFolder` UI picker automation in `ComposerActions.swift` has been retired, and `shared-folders` returns an empty ready list for backward compatibility.

Automatically applying `default_shared_folder()` whenever `directory` and `shared_folder` were omitted forced Bridge turns through Gemini's Connected Folder picker. That introduced UI races, picker errors, and project-context drift. Bridge turns now use the Terminal Bridge for host file and directory access. New tasks omit both `directory` and `shared_folder`. The old fields remain readable for historical callers and explicit legacy requests.

## Considered Options

- **Apply `default_shared_folder()` on new turns**: Keeps the old picker workflow, but still makes every new task depend on Gemini UI state.
- **Use the Terminal Bridge for file access (chosen)**: Removes Connected Folder picker calls from normal ACP turns, keeps text and directory operations available through MCP, and leaves explicit legacy fields available for migration.
