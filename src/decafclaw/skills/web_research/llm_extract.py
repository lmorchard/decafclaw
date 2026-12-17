"""LLM-backed JSON extraction over fetched page content (#2618).

Runs DecafClaw's own LLM layer (``decafclaw.llm.call_llm``) over the page's
Markdown/text with a JSON Schema in the prompt, then parses and validates the
model's output. Syntax-only repair (``json_repair``) fixes near-miss JSON;
schema validation is strict — a violation raises :class:`ExtractionError`
rather than returning guessed data.
"""

import json
import logging
import re
from typing import Any

from jsonschema import ValidationError
from jsonschema import validate as validate_schema

from decafclaw.json_repair import JSONRepairError, repair_json
from decafclaw.llm import call_llm

log = logging.getLogger(__name__)

# Cap on page content sent to the model (prompt-size guard).
MAX_LLM_CONTENT_CHARS = 100_000

_SYSTEM_PROMPT = (
    "You are a precise data extraction engine. You receive page content (Markdown or plain "
    "text) and must return JSON that strictly satisfies the provided JSON Schema.\n"
    "Rules:\n"
    "- Respond with raw JSON only: no prose, no markdown fences, no commentary.\n"
    "- Use only information present in the content; never invent values.\n"
    "- If a requested field is absent from the content, use null (or an empty list for "
    "array fields)."
)


class ExtractionError(Exception):
    """The LLM output could not be parsed or did not satisfy the schema."""


def _user_prompt(content: str, json_schema: dict, instructions: str | None) -> str:
    schema_json = json.dumps(json_schema, indent=2)
    parts = [f"JSON Schema that the output must satisfy:\n{schema_json}"]
    if instructions:
        parts.append(f"Transformation instructions:\n{instructions}")
    else:
        parts.append("Extract the data described by the schema from the content below.")
    if len(content) > MAX_LLM_CONTENT_CHARS:
        content = content[:MAX_LLM_CONTENT_CHARS] + "\n\n[content truncated]"
    parts.append(f"Page content:\n---\n{content}\n---")
    return "\n\n".join(parts)


def _find_json_span(text: str) -> str:
    """Return the outermost JSON object/array span in ``text``.

    Models occasionally wrap JSON in prose or fences; scanning for the first
    ``{``/``[`` and its matching close (string-aware) recovers the payload
    without heuristics on the remainder.
    """
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        raise ExtractionError("no JSON found in the LLM response")
    start = min(starts)
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ExtractionError("the LLM response contained unbalanced JSON")


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped


def parse_llm_json(text: str) -> Any:
    """Parse JSON out of an LLM response, repairing common syntax mistakes."""
    span = _find_json_span(_strip_fences(text))
    try:
        return repair_json(span)
    except JSONRepairError as exc:
        raise ExtractionError(f"LLM returned malformed JSON: {exc}") from exc


async def llm_extract_json(
    config: Any,
    content: str,
    json_schema: dict,
    *,
    instructions: str | None = None,
    model_name: str = "",
) -> Any:
    """Extract schema-conforming JSON from ``content`` via the LLM layer.

    Raises :class:`ExtractionError` when the model returns no content,
    unparseable JSON, or JSON that violates ``json_schema``.
    """
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": _user_prompt(content, json_schema, instructions)},
    ]
    kwargs: dict[str, Any] = {"model_name": model_name} if model_name else {}
    response = await call_llm(config, messages, **kwargs)
    text = response.get("content") or ""
    if not text.strip():
        raise ExtractionError("the LLM returned no content")
    result = parse_llm_json(text)
    try:
        validate_schema(instance=result, schema=json_schema)
    except ValidationError as exc:
        raise ExtractionError(f"extracted JSON does not satisfy the schema: {exc.message}") from exc
    return result
