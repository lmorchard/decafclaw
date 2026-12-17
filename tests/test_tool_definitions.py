"""Tests for tool_definitions.build_tool_list allowlist/blocklist budget scoping."""

from decafclaw.tool_definitions import build_tool_list


def test_allowed_tools_not_starved_by_ungranted_budget_pressure(ctx):
    """Un-granted tools must not consume budget and crowd out allowed normal/low tools (#2624)."""
    ungranted = [
        {
            "type": "function",
            "priority": "critical",
            "function": {"name": f"global_crit_{i}", "description": "x" * 400, "parameters": {}},
        }
        for i in range(10)
    ]
    granted = [
        {
            "type": "function",
            "priority": "normal",
            "function": {"name": "ssh_exec", "description": "Run SSH command", "parameters": {}},
        },
        {
            "type": "function",
            "priority": "low",
            "function": {"name": "admin_read", "description": "Read admin file", "parameters": {}},
        },
    ]
    ctx.tools.allowed = {"ssh_exec", "admin_read"}
    ctx.config.compaction.max_tokens = 2000
    ctx.config.agent.tool_context_budget_pct = 0.5  # 1000-token budget: fits granted, blown by ungranted

    tools, deferred_text, _ = build_tool_list(ctx, all_defs=ungranted + granted)

    names = {t["function"]["name"] for t in tools}
    assert names == {"ssh_exec", "admin_read"}
    assert ctx.tools.deferred_pool == []
    assert deferred_text is None


def test_disallowed_tools_not_counted_against_budget(ctx):
    """Disallowed tools must be filtered before classification so they cannot crowd out allowed tools (#2624)."""
    all_defs = [
        {
            "type": "function",
            "priority": "critical",
            "function": {"name": f"blocked_crit_{i}", "description": "x" * 400, "parameters": {}},
        }
        for i in range(10)
    ] + [
        {
            "type": "function",
            "priority": "normal",
            "function": {"name": "kept_normal", "description": "Kept tool", "parameters": {}},
        },
    ]
    ctx.tools.disallowed = {f"blocked_crit_{i}" for i in range(10)}
    ctx.config.compaction.max_tokens = 2000
    ctx.config.agent.tool_context_budget_pct = 0.5  # 1000-token budget

    tools, deferred_text, _ = build_tool_list(ctx, all_defs=all_defs)

    names = {t["function"]["name"] for t in tools}
    assert names == {"kept_normal"}
    assert ctx.tools.deferred_pool == []
    assert deferred_text is None


def test_specialist_allowlist_keeps_all_granted_core_tools_under_default_budget(ctx):
    """Reproduces the homelab-ops specialist bug under default 20k tool budget (#2624)."""
    granted = {
        "admin_read",
        "shell",
        "ssh_background_start",
        "ssh_background_status",
        "ssh_exec",
        "wait",
        "workspace_edit",
        "workspace_read",
        "workspace_search",
        "workspace_write",
    }
    ctx.tools.allowed = set(granted)
    ctx.config.compaction.max_tokens = 1_048_576
    ctx.config.agent.tool_context_budget_pct = 0.10
    ctx.config.agent.tool_context_budget_max_tokens = 20000

    tools, deferred_text, _ = build_tool_list(ctx)

    names = {t["function"]["name"] for t in tools}
    assert names == granted
    assert ctx.tools.deferred_pool == []
    assert deferred_text is None
