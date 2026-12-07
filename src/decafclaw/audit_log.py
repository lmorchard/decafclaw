import json
import logging
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def infer_outcome(result_text: str) -> str:
    text = (result_text or "").lstrip()
    if text.startswith("[cancelled"):
        return "cancelled"
    if text.startswith("[error"):
        return "error"
    return "success"


def _bounded(value, limit: int = 500) -> str:
    """Collapse and cap a field so one record cannot grow unbounded."""
    text = " ".join(str(value or "").split())
    return text[:limit]


def sanitize_args(args: dict) -> dict:
    if not isinstance(args, dict):
        return args
    sanitized = {}
    for k, v in args.items():
        k_lower = k.lower()
        if any(sec in k_lower for sec in ("password", "token", "secret", "key", "auth")):
            sanitized[k] = "***REDACTED***"
        elif isinstance(v, str) and len(v) > 200:
            sanitized[k] = v[:200] + "... [truncated]"
        elif isinstance(v, dict):
            sanitized[k] = sanitize_args(v)
        elif isinstance(v, list):
            sanitized[k] = [sanitize_args(item) if isinstance(item, dict) else item for item in v]
        else:
            sanitized[k] = v
    return sanitized


class AuditLogSubscriber:
    def __init__(self, config):
        self.config = config
        path = config.workspace_path / config.audit_log.path
        path.parent.mkdir(parents=True, exist_ok=True)

        self.logger = logging.getLogger(f"decafclaw.audit_log.writer.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

        handler = RotatingFileHandler(
            path, maxBytes=config.audit_log.max_size_bytes, backupCount=config.audit_log.max_backups, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger.addHandler(handler)

    def append_record(self, record: dict) -> None:
        try:
            record["timestamp"] = _now_iso()
            self.logger.info(json.dumps(record))
        except Exception as exc:
            log.debug("audit log write failed: %s", exc)

    async def handle_event(self, event: dict) -> None:
        try:
            event_type = event.get("type")

            if event_type == "llm_end":
                usage = event.get("usage", {})
                self.append_record(
                    {
                        "event": "llm_call",
                        "model": event.get("model", ""),
                        "prompt_tokens": usage.get("input_tokens", 0),
                        "completion_tokens": usage.get("output_tokens", 0),
                        "duration_ms": event.get("duration_ms", 0),
                        "streaming": event.get("streaming", False),
                    }
                )
            elif event_type == "tool_end":
                result_text = event.get("result_text", "") or ""
                raw_args = event.get("args", {})
                sanitized_args = sanitize_args(raw_args)
                try:
                    args_str = json.dumps(sanitized_args)
                except Exception:
                    args_str = str(sanitized_args)

                self.append_record(
                    {
                        "event": "tool_call",
                        "tool_name": event.get("tool", ""),
                        "args": args_str,
                        "result_length": len(result_text),
                        "duration_ms": event.get("duration_ms", 0),
                        "outcome": infer_outcome(result_text),
                    }
                )
            elif event_type == "approval_decision":
                self.append_record(
                    {
                        "event": "approval_decision",
                        "conv_id": event.get("conv_id", ""),
                        # Per-invocation join key (#2209): the publisher prefers an
                        # explicit call_id; fall back to the tool_call_id that
                        # Context.publish attaches automatically.
                        "call_id": _bounded(event.get("call_id") or event.get("tool_call_id") or ""),
                        "tool": _bounded(event.get("tool", "")),
                        "command": _bounded(event.get("command", "")),
                        "cwd": _bounded(event.get("cwd", "")),
                        "decision": event.get("decision", ""),
                        "tier": event.get("tier", ""),
                        "reason": _bounded(event.get("reason", "")),
                        "rule": _bounded(event.get("rule", "")),
                        "activity": event.get("activity", ""),
                        "activity_established": event.get("activity_established"),
                    }
                )
            elif event_type == "approval_human":
                self.append_record(
                    {
                        "event": "approval_human",
                        "conv_id": event.get("conv_id", ""),
                        "call_id": _bounded(event.get("call_id") or event.get("tool_call_id") or ""),
                        "tool": _bounded(event.get("tool", "")),
                        "command": _bounded(event.get("command", "")),
                        "approved": event.get("approved", False),
                        "latency_ms": event.get("latency_ms", 0),
                        "tier": event.get("tier", ""),
                        "rule": _bounded(event.get("rule", "")),
                        "activity": event.get("activity", ""),
                        "activity_established": event.get("activity_established"),
                    }
                )
            elif event_type == "direction_shadow":
                self.append_record(
                    {
                        "event": "direction_shadow",
                        "conv_id": event.get("conv_id", ""),
                        "command": _bounded(event.get("command", "")),
                        "cwd": _bounded(event.get("cwd", "")),
                        "would_decide": event.get("would_decide", ""),
                        "tier": event.get("tier", ""),
                        "activity": event.get("activity", ""),
                        "activity_established": event.get("activity_established"),
                    }
                )
            elif event_type == "skill_activated":
                self.append_record(
                    {
                        "event": "skill_activated",
                        "identifier": event.get("skill", ""),
                    }
                )
            elif event_type == "mcp_server_connected":
                self.append_record(
                    {
                        "event": "mcp_server_connected",
                        "identifier": event.get("server", ""),
                    }
                )
            elif event_type == "mcp_server_failed":
                self.append_record(
                    {
                        "event": "mcp_server_failed",
                        "identifier": event.get("server", ""),
                    }
                )
        except Exception as exc:
            log.debug("audit log subscriber error: %s", exc)


def make_audit_log_subscriber(config) -> Callable[[dict], Awaitable[None]]:
    subscriber = AuditLogSubscriber(config)
    return subscriber.handle_event
