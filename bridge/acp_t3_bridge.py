"""T3 MCP override context helpers extracted from acp.py."""

from __future__ import annotations

import server
import t3_adapter


def _extract_t3_mcp_override(params):
    """Extract live T3 MCP credentials from _meta.t3Mcp (remote/pool) or mcpServers (local)."""
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if isinstance(meta, dict):
        t3_meta = meta.get("t3Mcp")
        if isinstance(t3_meta, dict) and t3_meta.get("endpoint") and t3_meta.get("authorization"):
            return dict(t3_meta)
    servers = params.get("mcpServers")
    if isinstance(servers, list):
        env = {}
        for item in servers:
            if not isinstance(item, dict) or item.get("name") != "t3-code":
                continue
            for entry in item.get("env") or []:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    env[entry["name"]] = entry.get("value")
        endpoint = str(env.get("T3_ACP_MCP_ENDPOINT") or "").strip()
        auth = str(env.get("T3_ACP_MCP_AUTHORIZATION") or "").strip()
        if endpoint and auth:
            return {"endpoint": endpoint, "authorization": auth, "source": "mcp_servers"}
    return None


def save_t3_acp_mcp_context(
    *,
    override=None,
    thread_id=None,
    support_dir=None,
    state_path=None,
    t3_cli=None,
):
    support = server.SUPPORT if support_dir is None else support_dir
    target_state = (support / "t3-acp-mcp.json") if state_path is None else state_path
    cli = t3_adapter.DEFAULT_T3_CLI if t3_cli is None else t3_cli
    return t3_adapter.save_t3_acp_mcp_context(
        support,
        target_state,
        t3_cli=cli,
        override=override,
        thread_id=thread_id,
    )
