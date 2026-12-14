"""Media handling — ToolResult, MediaHandler interface, workspace image scanning."""

import logging
import mimetypes
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Matches ![alt text](workspace://path/to/file.ext)
_WORKSPACE_IMG_RE = re.compile(r"!\[([^\]]*)\]\(workspace://([^)]+)\)")


@dataclass
class EndTurnConfirm:
    """End-of-turn action: show confirmation buttons and wait for user response.

    When a tool returns ToolResult(end_turn=EndTurnConfirm(...)), the agent
    loop presents buttons via the event bus. If approved, the loop continues
    (model chains into next phase). If denied, the turn ends.

    on_approve/on_deny: optional async callbacks invoked by the agent loop
    after the user responds. Use for state transitions that should happen
    before the model sees the result (e.g., advancing project state).
    """

    message: str = ""
    approve_label: str = "Approve"
    deny_label: str = "Deny"
    on_approve: Callable[[], Any] | None = None
    on_deny: Callable[[], Any] | None = None


@dataclass
class WidgetRequest:
    """Rich-rendering hint attached to a ToolResult.

    Phase 1 renders inline widgets in the web UI; Mattermost and
    terminal fall back to ToolResult.text. Phase 2 adds the
    ``on_response`` callback for input widgets (``accepts_input=true``)
    which returns the synthetic user message to inject after the user
    submits. ``response_message`` is reserved for future use (e.g., a
    "waiting" placeholder shown to the user during the pause).
    """

    widget_type: str  # registered widget name
    data: dict  # conforms to widget.data_schema
    target: str = "inline"  # "inline" | "canvas" (Phase 3)
    on_response: Callable[[dict], str] | None = None
    response_message: str | None = None


@dataclass
class WidgetInputPause:
    """Agent-loop signal for an input-widget pause.

    Returned by the tool-execution path as the ``end_turn`` signal when a
    tool emits a widget with ``accepts_input=True`` and ``end_turn=True``.
    The agent loop detects this sentinel and routes to the input-widget
    pause path (request_confirmation with action_type=WIDGET_RESPONSE).
    Parallel to ``EndTurnConfirm`` — only one per batch wins.
    """

    tool_call_id: str
    widget_payload: dict  # {widget_type, target, data}


class TerminationReason(StrEnum):
    """Why an agent turn ended before a normal final response.

    ``ToolResult.termination_reason`` carries one of these, or ``None``
    for a normal completion. String-valued so existing string comparisons
    and any JSON round-trip keep working; the enum makes a typo'd reason
    impossible to construct. The turn-settle precedence (``cancelled`` >
    ``failed`` > ``completed``, issue #1000) is expressed once in
    conversation_manager's ``_turn_settle_outcome``.
    """

    CANCELLED = "cancelled"  # user cancel: the loop observed it, or the task was cancelled
    ERROR = "error"  # turn raised an unexpected exception (manager's except branch)
    MAX_ITERATIONS = "max_iterations"  # hit the tool-iteration limit without a final response
    LOOP_BREAKER = "loop_breaker"  # loop-breaker hard stop after repeated failures
    SKILL_ACTIVATION_FAILED = "skill_activation_failed"  # unattended turn with a denied skill activation


class ToolStatus(StrEnum):
    """Outcome of a tool call, as a structured field on ``ToolResult``.

    Populated by the execution path (``execute_tool`` / ``_to_tool_result``,
    via :func:`derive_tool_status`) so consumers read this instead of re-parsing
    the legacy ``[error: ...]`` / ``[cancelled...]`` text prefixes (#1331).
    String-valued so JSON round-trips and existing string comparisons keep
    working (mirrors ``TerminationReason``). The values match the outcome
    strings already produced by ``tool_telemetry.infer_outcome`` and
    ``audit_log.infer_outcome``.
    """

    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"
    # A denial is the guard working, not the tool breaking (#2395): the request
    # was refused rather than attempted, so it must not count as a failure for
    # the per-tool circuit breaker. Denials keep the legacy ``[error:`` text
    # prefix (pinned for LoopBreaker / cleanup / scheduled-activity refusal
    # markers, #2289) but classify to this distinct outcome.
    DENIED = "denied"
    # A deterministic pre-flight refusal (#2472): the guard declined the
    # request before anything ran. Like a denial it must not count as a
    # failure for the per-tool circuit breaker, but unlike DENIED it is not
    # an approval decision — nothing was asked of a human or a judge.
    # Refusals keep the legacy ``[error:`` text prefix and set this status
    # explicitly at the refusal site; text derivation has no marker for them,
    # so the explicit status is the contract consumers read.
    REFUSED = "refused"
    # An ask's deadline passed with no answer (#2406). Like a denial it moves
    # neither breaker counter — nobody engaged, so the tool did not break —
    # but unlike DENIED a human never said no: silence is not consent. The
    # leading ``[no answer`` text marker is the model-facing distinction.
    TIMED_OUT = "timed_out"


# Legacy cancellation markers, matched case-insensitively against the result's
# leading text. Covers every phrasing the codebase has produced: [cancelled...]
# and [tool interrupted...] (tools), [Agent turn cancelled by user] (agent loop /
# tool_execution), and [subagent cancelled: ...] (subagent_cancel). The marker's
# case must not matter, so matching is done on a lowercased prefix.
_CANCELLED_PREFIXES = (
    "[cancelled",
    "[tool interrupted",
    "[agent turn cancelled",
    "[subagent cancelled",
)

# Refusal markers: the guard declined the request rather than the tool failing
# (#2395). Checked before the generic ``[error`` marker so a denial classifies
# to :attr:`ToolStatus.DENIED` and never counts as a breaker failure.
_DENIAL_MARKERS = (
    "[error: command denied",  # shell / shell_background_start approval gate
    "[error: denied",  # shell_patterns / shell_guidance (denied on unattended turn)
    "denied by user",  # skill / email / vault / http approval declines
    "denied on an unattended turn",  # the same gates, unattended path
    "denied by the ssh rulebook",  # ssh rulebook
    "requires explicit confirmation",  # unattended writes that need a human
)

# Timeout markers (#2406): an ask's deadline passed with no answer. Distinct
# from denial (a human engaged and said no) and from success; checked against
# the leading text like the other markers.
_TIMEOUT_MARKERS = (
    "[no answer",  # send_ask blocking mode timed out without a human answer
)


def derive_tool_status(text: str | None) -> ToolStatus:
    """Map a tool result's text prefix to a structured :class:`ToolStatus`.

    The single source of truth for the legacy text conventions: a
    ``[cancelled...]`` / ``[tool interrupted...]`` prefix is a cancellation, a
    ``[no answer...]`` prefix is an ask timeout (:attr:`ToolStatus.TIMED_OUT`,
    #2406), a refusal marker is a denial (:attr:`ToolStatus.DENIED`), an
    ``[error...`` prefix is an error (case-insensitive — extensions/mentions
    capitalizes the marker), and anything else succeeded. Used to populate
    :attr:`ToolResult.status`; consumers should read that field rather than
    re-parsing text.

    A denial keeps its legacy ``[error:`` text prefix — that marker is pinned
    for ``LoopBreaker``, cleanup, and scheduled-activity refusal detection
    (#2289) — but classifies distinctly so the per-tool circuit breaker does not
    count a working guard as a tool failure (#2395).

    The derivation is a pure function of the result text (status is not
    persisted with archived tool messages), so it must recognize every legacy
    phrasing, including those in pre-existing conversation history.
    """
    # Only the leading marker can decide; slice before lowercasing so large
    # outputs (e.g. shell results) don't pay for a full-string copy. The window
    # is wide enough to reach a refusal marker that sits mid-message, such as
    # ``[error: vault_write to 'x' was denied by user]``.
    t = (text or "").lstrip()[:160].lower()
    if t.startswith(_CANCELLED_PREFIXES):
        return ToolStatus.CANCELLED
    if t.startswith(_TIMEOUT_MARKERS):
        return ToolStatus.TIMED_OUT
    if t.startswith("[error"):
        if any(marker in t for marker in _DENIAL_MARKERS):
            return ToolStatus.DENIED
        return ToolStatus.ERROR
    return ToolStatus.SUCCESS


@dataclass
class ToolResult:
    """Result from a tool execution — text plus optional media attachments."""

    text: str
    media: list[dict] = field(default_factory=list)
    display_text: str | None = None
    display_short_text: str | None = None
    data: dict | None = None
    # UI-only metadata (purpose, approval decision/tier/reason). Never appended
    # to the model-visible text; `data` remains the structured model output.
    details: dict | None = None
    # In-session editor/wiki links for the tool row: [{"kind": "workspace"|"vault",
    # "path"|"page": str, "label": str}]. Never part of the model-visible text.
    links: list[dict] = field(default_factory=list)
    # Serializable descriptors for media rendered in place (#2044):
    # [{"type": "image"|"audio"|"video"|"file", "filename": str,
    #   "content_type": str, "path": str, "size": int}], where path is
    # workspace-relative. Raw `media` bytes never travel on a transport
    # payload; in-place transports (web) read this instead. Populated by
    # process_tool_media() or directly by tools that reference a workspace
    # file (file_share).
    media_items: list[dict] = field(default_factory=list)
    # end_turn: True = end turn with final no-tools LLM call.
    # EndTurnConfirm = show confirmation buttons; approved → continue, denied → end.
    # WidgetInputPause = pause on input widget, resume with user selection.
    # The agent loop promotes input-widget end_turn=True to WidgetInputPause
    # inside _resolve_widget.
    end_turn: bool | EndTurnConfirm | WidgetInputPause = False
    widget: WidgetRequest | None = None
    termination_reason: TerminationReason | None = None
    thinking: str | None = None
    # Grounded-answer sources carried with the delivered text (#2255):
    # [{"uri": str, "title": str}]. Empty for ungrounded turns.
    citations: list[dict] = field(default_factory=list)
    # Structured timeout tags (#1569) so transports can render a loud
    # watchdog failure without parsing `text`.
    timed_out: bool = False
    timeout_sec: float | None = None
    # Structured call outcome (#1331): success / error / cancelled / denied.
    # Derived from the text prefix at construction (see __post_init__) so
    # consumers read this instead of re-parsing [error: ...] / [cancelled...]
    # text. Set explicitly to override the derivation (e.g. a tool that knows
    # its own outcome).
    status: ToolStatus | None = None

    def __post_init__(self) -> None:
        # Derive the outcome from the text prefix unless a caller set it
        # explicitly. This keeps every ToolResult — wherever constructed (tool
        # bodies, execute_tool's early returns, the tool_execution fallbacks) —
        # carrying a meaningful status, so consumers never see None.
        if self.status is None:
            self.status = derive_tool_status(self.text)

    @classmethod
    def from_text(cls, text: str) -> "ToolResult":
        """Create a text-only ToolResult."""
        return cls(text=text)


@dataclass
class MediaSaveResult:
    """Result from saving a media item via a MediaHandler."""

    workspace_ref: str | None = None  # workspace:// path for text injection
    file_id: str | None = None  # platform file ID (Mattermost)
    saved_filename: str | None = None  # actual filename after dedup


class MediaHandler:
    """Interface for channel-specific media operations.

    Subclass for each channel type (Mattermost, terminal, web, etc.).
    """

    # Whether extract_workspace_media() should strip workspace:// refs from
    # the agent's final text. Mattermost sets True (needs extraction + upload).
    # Web and Terminal set False (refs render in-place).
    strips_workspace_refs: bool = True

    # Whether this handler uploads media to an external platform (e.g. Mattermost).
    # Handlers that store files locally (LocalFileMediaHandler) set this to False.
    uploads_to_platform: bool = True

    async def save_media(self, conv_id: str, filename: str, data: bytes, content_type: str) -> MediaSaveResult:
        """Save media and return a result describing where it went.

        Subclasses implement channel-specific behavior:
        - Web/Terminal: save to conversation uploads, return workspace_ref
        - Mattermost: upload to API, return file_id
        """
        raise NotImplementedError

    async def upload_file(self, channel_id: str, filename: str, data: bytes, content_type: str) -> str:
        """Upload raw bytes, return an opaque file reference."""
        raise NotImplementedError

    async def send_with_media(
        self, channel_id: str, message: str, media_refs: list[str], root_id: str | None = None
    ) -> str:
        """Send a message with attached media references."""
        raise NotImplementedError

    def format_attachment_card(
        self, title: str, text: str, image_url: str | None = None, thumb_url: str | None = None
    ) -> dict:
        """Build a rich attachment card structure."""
        card = {"title": title, "text": text}
        if image_url:
            card["image_url"] = image_url
        if thumb_url:
            card["thumb_url"] = thumb_url
        return card


def media_render_kind(content_type: str | None) -> str:
    """Classify a media item for in-place rendering: image, audio, video, or file.

    Mirrors the workspace route's inline-display rule: SVG stays a download
    because inline SVG can execute script (#2044). Audio and video are
    embeddable; everything else renders as a labelled download row.
    """
    ct = (content_type or "").lower()
    if ct.startswith("image/") and ct != "image/svg+xml":
        return "image"
    if ct.startswith("audio/"):
        return "audio"
    if ct.startswith("video/"):
        return "video"
    return "file"


def media_uploads_to_platform(handler: "MediaHandler | None") -> bool:
    """Return True when ``handler`` uploads media to an external platform.

    Local handlers (web, terminal) render workspace-path descriptors in place.
    Sending them raw bytes would duplicate the file into the conversation's
    uploads directory, so only external upload channels need the bytes.
    """
    if handler is None:
        return False
    if isinstance(handler, LocalFileMediaHandler):
        return False
    return bool(getattr(handler, "uploads_to_platform", True))


def extract_workspace_media(text: str, workspace_path: Path) -> tuple[str, list[dict]]:
    """Scan text for workspace:// image references and extract them.

    Returns (cleaned_text, media_items) where workspace refs are stripped
    from the text and corresponding files are read into media items.
    Public URL images (https://, http://) are left untouched.
    """
    media = []
    missing = []

    def _replace(match):
        _alt = match.group(1)  # captured but not used (stripped from output)
        path = match.group(2)
        full_path = workspace_path / path

        if not full_path.exists():
            log.warning(f"Workspace image not found: {path}")
            missing.append(path)
            return ""  # strip the broken ref

        try:
            data = full_path.read_bytes()
            content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            media.append(
                {
                    "type": "file",
                    "filename": full_path.name,
                    "data": data,
                    "content_type": content_type,
                }
            )
            return ""  # strip the ref (file will be attached)
        except OSError as e:
            log.warning(f"Cannot read workspace image {path}: {e}")
            return ""

    cleaned = _WORKSPACE_IMG_RE.sub(_replace, text)
    # Clean up any resulting blank lines from stripped refs
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    return cleaned, media


# -- Terminal media handler ----------------------------------------------------


class LocalFileMediaHandler(MediaHandler):
    """Media handler for terminal and web UI — saves to conversation uploads."""

    uploads_to_platform: bool = False

    def __init__(self, config, strips_workspace_refs: bool = False):
        self.config = config
        self.strips_workspace_refs = strips_workspace_refs

    async def save_media(self, conv_id, filename, data, content_type):
        """Save media to conversation uploads, return workspace ref."""
        import asyncio

        from .attachments import save_attachment

        result = await asyncio.to_thread(save_attachment, self.config, conv_id, filename, data, content_type)
        return MediaSaveResult(
            workspace_ref="workspace://" + result["path"],
            saved_filename=result["filename"],
        )

    async def upload_file(self, channel_id, filename, data, content_type):
        """Legacy — not used with per-tool-call processing."""
        raise NotImplementedError

    async def send_with_media(self, channel_id, message, media_refs, root_id=None):
        """Not applicable in local file mode."""
        return ""


# -- Mattermost media handler -------------------------------------------------

MAX_FILES_PER_POST = 10


class MattermostMediaHandler(MediaHandler):
    """Media handler for Mattermost — uploads files via API, attaches to posts."""

    strips_workspace_refs = True

    def __init__(self, http_client, channel_id: str = ""):
        self._http = http_client
        self._channel_id = channel_id

    async def save_media(self, conv_id, filename, data, content_type):
        """Upload media to Mattermost, return file_id."""
        file_id = await self.upload_file(self._channel_id, filename, data, content_type)
        return MediaSaveResult(file_id=file_id)

    async def upload_file(self, channel_id, filename, data, content_type):
        """Upload a file to Mattermost, return the file_id."""
        import io

        resp = await self._http.post(
            f"/files?channel_id={channel_id}",
            files={"files": (filename, io.BytesIO(data), content_type)},
        )
        resp.raise_for_status()
        file_infos = resp.json().get("file_infos", [])
        if not file_infos:
            raise RuntimeError("Mattermost file upload returned no file_infos")
        return file_infos[0]["id"]

    async def send_with_media(self, channel_id, message, media_refs, root_id=None) -> str:
        """Send a message with file_ids attached. Handles overflow (>10 files)."""
        if not media_refs:
            # No media — plain send
            resp = await self._http.post(
                "/posts",
                json={
                    "channel_id": channel_id,
                    "message": message,
                    **({"root_id": root_id} if root_id else {}),
                },
            )
            resp.raise_for_status()
            return resp.json().get("id")

        # First batch: message + first 10 files
        first_batch = media_refs[:MAX_FILES_PER_POST]
        body = {
            "channel_id": channel_id,
            "message": message,
            "file_ids": first_batch,
        }
        if root_id:
            body["root_id"] = root_id
        resp = await self._http.post("/posts", json=body)
        resp.raise_for_status()
        first_post_id = resp.json().get("id")

        # Overflow: remaining files in batches, as thread replies
        remaining = media_refs[MAX_FILES_PER_POST:]
        thread_root = root_id or first_post_id
        while remaining:
            batch = remaining[:MAX_FILES_PER_POST]
            remaining = remaining[MAX_FILES_PER_POST:]
            resp = await self._http.post(
                "/posts",
                json={
                    "channel_id": channel_id,
                    "message": "",
                    "file_ids": batch,
                    "root_id": thread_root,
                },
            )
            resp.raise_for_status()

        return first_post_id


async def upload_and_collect(handler: MediaHandler, channel_id: str, media_items: list[dict]) -> list[str]:
    """Upload file media items via handler, return list of file_ids.

    URL-type items are skipped (handled differently by the caller).
    """
    file_ids = []
    for item in media_items:
        if item.get("type") == "file":
            try:
                file_id = await handler.upload_file(
                    channel_id,
                    item["filename"],
                    item["data"],
                    item["content_type"],
                )
                file_ids.append(file_id)
            except Exception as e:
                log.error(f"Failed to upload {item['filename']}: {e}")
    return file_ids
