# Keep API access local by default and authorize each client

A client that can start a native task may cause operations on another Mac. The API Bridge will listen on loopback by default, with optional access over Tailscale on each Mac and no general LAN or public listener. Each client will authenticate independently. All valid task credentials use the same capability policy. Keys identify clients for revocation and session ownership. There are no per-key tool profiles or read-only, developer and full-access tiers. Under the Task-only decision in ADR 0010, legacy chat-only credentials have no task grant.

## Remote administration

Only an authenticated Paired Mac can request remote administration. A model API key alone cannot change scheduling, restart services, install releases or restore backups. Device pairing does not authorize cross-account history transfer or remote changes to macOS privacy grants.

## Consequences

Joining the private network grants no task permissions. Forwarding work preserves the caller’s identity, task ownership and any active suspension. The console can temporarily pause file operations for a client without defining a new capability tier. Authorization for management commands and macOS permissions on each destination Mac remain in force.
