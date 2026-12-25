# Give the Terminal Host a dedicated identity before migrating clients to HTTP

Gemini Bridge 0.2.2 ships one app, yet macOS attributed a Documents folder prompt from a file search to the shared Node executable that launched the tool. For 0.3.0 we will bundle the Node runtime, give the Terminal Host a stable signed identity, and verify file access attribution on each Mac before migrating ACP clients to the API Bridge. This adds packaging and signing work, but keeps terminal file access separate from the Bridge Daemon’s existing Accessibility grant.

## Consequences

- Check the responsible process in macOS privacy logs for both direct file operations and child commands. A signed bundle alone does not establish attribution.
- Default to access for the folders needed on each Mac. Full Disk Access is an optional, explicit choice for that Mac’s dedicated Terminal Host. A missing grant on one Mac must not cause the Bridge to request a grant for a shared Node executable.
- Distinguish permission checks from visible prompts and folder access from Full Disk Access in diagnostics. Show the user which Mac and which executable are responsible. A folder grant alone does not confine arbitrary shell commands to that folder.
- The console will list allowed folders and their read or write policy per Mac, support adding and removing folders, and show the last observable denied operation, responsible process and reason. Keep configured access distinct from verified access. Report unknown status when the OS cannot provide evidence.
- Keep ACP available during the transition. Changing the client protocol alone leaves the Terminal Host’s file access unchanged.
