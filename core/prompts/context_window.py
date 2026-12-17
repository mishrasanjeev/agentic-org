# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Context-window management: what is sent to a model fits the model, most relevant first.

An agent run accumulates tool results. Sent whole, a long run eventually
exceeds the model's context window and the provider refuses the call, or it
fits but most of the window is spent on results the model no longer needs.

Before a model call the conversation is measured against the model's window
(its catalogue size, less the room kept for the answer and a safety margin).
When it does not fit, tool results are omitted, least valuable first, until
it does:

* never omitted: system messages, what the user wrote, the model's own
  turns, and the newest round of tool results (the ones the model is about
  to read);
* older tool results are ranked by how much of the latest user message's
  wording they share and by how recent they are, and the lowest ranked go
  first;
* an omitted result is replaced by a short marker in place, so every tool
  call still has its answer and the provider accepts the conversation;
* if that is not enough, the largest remaining results are cut to their
  beginning.

Only the copy sent to the model changes. The run's own history keeps every
result, so later turns are measured afresh and the grounding check still sees
everything that was retrieved.

Token counts are estimates (characters over four, plus a small cost per
message): provider tokenisers differ and none is loaded here. The margin
exists because the estimate is rough. When the conversation still does not
fit, it is sent as it is and the provider's own limit applies, as before.

The budget is the window of the model that is actually called: the model is
read through a tool binding when the run did not name one, the catalogue is
searched by provider so a self-hosted or deployment-named model takes its
provider's entry, and the definitions of the tools bound to the call are
counted against the window, since the provider is sent them too. A model
whose window cannot be established is not managed at all: trimming to a
guessed window would drop evidence a larger window could have held.

Behind ``AGENTICORG_CONTEXT_WINDOW_MANAGED`` (off by default).
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass
from typing import Any

import structlog

from core.config import settings

logger = structlog.get_logger()

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 4
SAFETY_MARGIN = 0.10
MAX_OUTPUT_RESERVE_SHARE = 0.25
OMITTED = "[An earlier tool result was omitted to fit the model's context window.]"
TRUNCATED = "\n[The rest of this tool result was cut to fit the model's context window.]"
MIN_TRUNCATED_CHARS = 2_000
RECENCY_WEIGHT = 0.5


def enabled() -> bool:
    return bool(settings.context_window_managed)


DEFAULT_IMAGE_TOKENS = 765
TOKENS_PER_AUDIO_SECOND = 32
TOKENS_PER_PDF_PAGE = 258
DEFAULT_MEDIA_BLOCK_TOKENS = 512


def _estimate_block_tokens(block: Any) -> int:
    """Estimate tokens for one multimodal message content block without counting base64 bytes."""
    if isinstance(block, str):
        return math.ceil(len(block) / CHARS_PER_TOKEN)
    if not isinstance(block, dict):
        return math.ceil(len(str(block)) / CHARS_PER_TOKEN)

    btype = str(block.get("type") or "").lower()
    if btype in {"text", "thinking"} or ("text" in block and len(block) <= 3):
        txt = block.get("text")
        return math.ceil(len(str(txt or "")) / CHARS_PER_TOKEN)

    if btype in {"image", "image_url"} or "image_url" in block:
        width = int(block.get("width") or 0)
        height = int(block.get("height") or 0)
        if width > 0 and height > 0:
            tiles = max(1, math.ceil(width / 512) * math.ceil(height / 512))
            return 85 + 170 * min(tiles, 16)
        return DEFAULT_IMAGE_TOKENS

    if btype in {"audio", "input_audio", "media"} and str(block.get("mime_type", "")).startswith("audio/"):
        duration_ms = int(block.get("duration_ms") or 0)
        if duration_ms > 0:
            return max(32, math.ceil((duration_ms / 1000.0) * TOKENS_PER_AUDIO_SECOND))
        return DEFAULT_MEDIA_BLOCK_TOKENS

    if btype in {"input_audio", "audio"}:
        duration_ms = int(block.get("duration_ms") or 0)
        if duration_ms > 0:
            return max(32, math.ceil((duration_ms / 1000.0) * TOKENS_PER_AUDIO_SECOND))
        return DEFAULT_MEDIA_BLOCK_TOKENS

    if btype in {"document", "file", "pdf"} or str(block.get("mime_type", "")) == "application/pdf":
        pages = int(block.get("page_count") or 0)
        if pages > 0:
            return pages * TOKENS_PER_PDF_PAGE
        return TOKENS_PER_PDF_PAGE * 2

    # Generic dict (such as a tool_call dict): ignore large inline base64 data keys if present.
    if "data" in block and isinstance(block["data"], str) and len(block["data"]) > 2048:
        return DEFAULT_MEDIA_BLOCK_TOKENS
    return math.ceil(len(str(block)) / CHARS_PER_TOKEN)


def estimate_tokens(text: Any) -> int:
    """A rough token count for ``text`` (a string, or a list of multimodal content blocks)."""
    if text is None:
        return 0
    if isinstance(text, str):
        return math.ceil(len(text) / CHARS_PER_TOKEN)
    if isinstance(text, list):
        return sum(_estimate_block_tokens(item) for item in text)
    return math.ceil(len(str(text)) / CHARS_PER_TOKEN)


def message_tokens(message: Any) -> int:
    calls = getattr(message, "tool_calls", None)
    return MESSAGE_OVERHEAD_TOKENS + estimate_tokens(getattr(message, "content", "")) + estimate_tokens(calls or "")


def total_tokens(messages: list[Any]) -> int:
    return sum(message_tokens(message) for message in messages)


def unwrap(llm: Any) -> Any:
    """The chat model under a tool binding (or the object itself when it is not wrapped)."""
    seen = 0
    while getattr(llm, "bound", None) is not None and seen < 5:
        llm = llm.bound
        seen += 1
    return llm


def model_name_of(llm: Any, declared: str | None = None) -> str:
    """The model a call goes to: the declared one, else the name the built model carries."""
    if declared:
        return declared
    base = unwrap(llm)
    for attr in ("model", "model_name"):
        value = getattr(base, attr, None)
        if isinstance(value, str) and value:
            # Some clients carry the name with a path prefix (``models/gemini-...``).
            return value.rsplit("/", 1)[-1]
    return ""


def window_for(model: str | None, provider: str | None = None) -> tuple[int, int] | None:
    """The model's context window and the room kept for its answer; None when the catalogue cannot say.

    With a provider the catalogue's own resolver is used, so a provider whose
    entry is a wildcard (a self-hosted endpoint) or a deployment name takes
    that entry. Without one the model is looked up by its exact name.
    """
    from core.ai_providers.catalog import LLM_CATALOG, find_llm

    name = (model or "").strip()
    entry = find_llm(provider, name) if provider else None
    if entry is None and name:
        entry = next((item for item in LLM_CATALOG if item.model == name), None)
    if entry is None:
        return None
    reserve = min(entry.max_output_tokens, int(entry.context_window * MAX_OUTPUT_RESERVE_SHARE))
    return entry.context_window, reserve


def tools_tokens(tools: Any) -> int:
    """A rough token count for the tool definitions sent with the call (name, description and arguments)."""
    total = 0
    for tool in tools or []:
        schema: Any = None
        args = getattr(tool, "args_schema", None)
        describe = getattr(args, "model_json_schema", None)
        if callable(describe):
            try:
                schema = describe()
            # enterprise-gate: broad-except-ok reason=an-undescribable-tool-schema-degrades-to-a-name-only-estimate
            except Exception:  # noqa: S110
                schema = None
        elif isinstance(args, dict):
            schema = args
        definition = {
            "name": str(getattr(tool, "name", "") or ""),
            "description": str(getattr(tool, "description", "") or ""),
            "parameters": schema or {},
        }
        total += MESSAGE_OVERHEAD_TOKENS + estimate_tokens(json.dumps(definition, default=str))
    return total


def budget_for(model: str | None, provider: str | None = None, *, tools: Any = None) -> int | None:
    """How many tokens of conversation the model is sent at most; None when its window is not known."""
    known = window_for(model, provider)
    if known is None:
        return None
    window, reserve = known
    return max(1, int((window - reserve) * (1 - SAFETY_MARGIN)) - tools_tokens(tools))


@dataclass
class Fit:
    messages: list[Any]
    budget: int
    before_tokens: int
    after_tokens: int
    omitted: int = 0
    truncated: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.omitted or self.truncated)

    @property
    def fits(self) -> bool:
        return self.after_tokens <= self.budget


def _with_content(message: Any, content: str) -> Any:
    model_copy = getattr(message, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"content": content})
    replacement = copy.copy(message)
    replacement.content = content
    return replacement


def _is_tool(message: Any) -> bool:
    return str(getattr(message, "type", "") or "") == "tool"


def _relevance(text: str, wanted: frozenset[str]) -> float:
    """The share of the user's content words that the tool result also carries."""
    if not wanted:
        return 0.0
    from core.governance.guardrails.grounding import content_tokens

    return len(wanted & set(content_tokens(text[:20_000]))) / len(wanted)


def fit(messages: list[Any], model: str | None, *, budget: int) -> Fit:
    """The conversation as it is sent to ``model``: unchanged when it fits, otherwise with tool results omitted."""
    limit = budget
    before = total_tokens(messages)
    if before <= limit:
        return Fit(messages=messages, budget=limit, before_tokens=before, after_tokens=before)

    from core.governance.guardrails.grounding import content_tokens

    out = list(messages)
    # The newest round: the tool results after the last turn that is not a tool result.
    last_other = max((index for index, message in enumerate(out) if not _is_tool(message)), default=-1)
    older = [index for index, message in enumerate(out) if _is_tool(message) and index < last_other]
    question = next(
        (
            str(getattr(message, "content", "") or "")
            for message in reversed(out)
            if str(getattr(message, "type", "") or "") == "human"
        ),
        "",
    )
    wanted = frozenset(content_tokens(question))
    span = max(len(out) - 1, 1)
    ranked = sorted(
        older,
        key=lambda index: (
            _relevance(str(getattr(out[index], "content", "") or ""), wanted) + RECENCY_WEIGHT * (index / span),
            index,
        ),
    )
    total = before
    omitted = 0
    for index in ranked:
        if total <= limit:
            break
        was = message_tokens(out[index])
        out[index] = _with_content(out[index], OMITTED)
        total += message_tokens(out[index]) - was
        omitted += 1

    truncated = 0
    if total > limit:
        # Still too large: cut the largest remaining tool results (the newest round included) to their beginning.
        remaining = sorted(
            (index for index, message in enumerate(out) if _is_tool(message) and message.content != OMITTED),
            key=lambda index: -len(str(out[index].content or "")),
        )
        for index in remaining:
            if total <= limit:
                break
            content = str(out[index].content or "")
            excess_chars = (total - limit) * CHARS_PER_TOKEN
            keep = max(MIN_TRUNCATED_CHARS, len(content) - excess_chars - len(TRUNCATED))
            if keep >= len(content):
                continue
            was = message_tokens(out[index])
            out[index] = _with_content(out[index], content[:keep] + TRUNCATED)
            total += message_tokens(out[index]) - was
            truncated += 1

    result = Fit(
        messages=out, budget=limit, before_tokens=before, after_tokens=total, omitted=omitted, truncated=truncated
    )
    logger.info(
        "context_window_fitted",
        model=model,
        budget=limit,
        before_tokens=before,
        after_tokens=total,
        omitted=omitted,
        truncated=truncated,
        fits=result.fits,
    )
    try:
        from observability.metrics import context_window_trims_total

        context_window_trims_total.labels(result="fitted" if result.fits else "still_over").inc()
    # enterprise-gate: broad-except-ok reason=metering-is-best-effort-and-never-fails-a-model-call-safe-to-skip
    except Exception:  # noqa: S110
        pass
    return result


def fit_for_call(
    messages: list[Any],
    llm: Any,
    *,
    model: str | None = None,
    provider: str | None = None,
    tools: Any = None,
) -> Fit | None:
    """``fit`` against the called model's window; None when management is off or the window is not known.

    ``llm`` is the model as it is called (possibly bound to tools); ``model``
    and ``provider`` are what the run declared, when it declared them.
    """
    if not enabled():
        return None
    name = model_name_of(llm, model)
    budget = budget_for(name, provider, tools=tools)
    if budget is None:
        logger.info("context_window_unmanaged", model=name or None, provider=provider or None)
        return None
    working = messages
    if getattr(settings, "context_compaction_enabled", False):
        working, _ = offload_large_tool_outputs(working)
        working = compact_conversation_turns(working, keep_recent_turns=8, budget_tokens=budget)
    return fit(working, name, budget=budget)


TOOL_OFFLOAD_THRESHOLD_BYTES = 16 * 1024


def offload_large_tool_outputs(
    messages: list[Any],
    *,
    threshold_bytes: int = TOOL_OFFLOAD_THRESHOLD_BYTES,
    artifact_store: dict[str, str] | None = None,
) -> tuple[list[Any], dict[str, str]]:
    """Spill tool messages exceeding ``threshold_bytes`` into an indexed artifact map with preview + chunk pointer."""
    store = artifact_store if artifact_store is not None else {}
    out: list[Any] = []
    for idx, msg in enumerate(messages):
        if not _is_tool(msg):
            out.append(msg)
            continue
        raw = str(getattr(msg, "content", "") or "")
        if len(raw.encode("utf-8")) <= threshold_bytes:
            out.append(msg)
            continue
        artifact_key = f"tool_output_{idx}_{len(store) + 1}"
        store[artifact_key] = raw
        preview = raw[:1600]
        replacement = (
            f"{preview}\n\n[Tool output ({len(raw)} chars) spilled to workspace artifact "
            f"'{artifact_key}'. Call read_artifact_chunk(artifact_key='{artifact_key}', offset=1600) for more.]"
        )
        out.append(_with_content(msg, replacement))
    return out, store


def read_offloaded_chunk(
    artifact_store: dict[str, str],
    artifact_key: str,
    *,
    offset: int = 0,
    limit: int = 4000,
) -> dict[str, Any]:
    """Paginate through an offloaded >16 KiB tool output stored by ``offload_large_tool_outputs``."""
    full = artifact_store.get(artifact_key)
    if full is None:
        return {"ok": False, "error": "artifact_not_found", "artifact_key": artifact_key}
    safe_offset = max(0, int(offset))
    safe_limit = max(256, min(16_384, int(limit)))
    chunk = full[safe_offset : safe_offset + safe_limit]
    next_offset = safe_offset + len(chunk)
    return {
        "ok": True,
        "artifact_key": artifact_key,
        "offset": safe_offset,
        "chunk": chunk,
        "total_chars": len(full),
        "has_more": next_offset < len(full),
        "next_offset": next_offset if next_offset < len(full) else None,
    }


def compact_conversation_turns(
    messages: list[Any],
    *,
    keep_recent_turns: int = 8,
    budget_tokens: int = 16_000,
) -> list[Any]:
    """Deterministically summarize older human/AI conversational turns when history exceeds ``budget_tokens``."""
    if len(messages) <= keep_recent_turns + 2 or total_tokens(messages) <= budget_tokens:
        return list(messages)

    system_msgs = [m for m in messages if str(getattr(m, "type", "") or "") == "system"]
    non_system = [m for m in messages if str(getattr(m, "type", "") or "") != "system"]
    if len(non_system) <= keep_recent_turns:
        return list(messages)

    older = non_system[:-keep_recent_turns]
    recent = non_system[-keep_recent_turns:]

    # Do not split a tool-call/tool-result pair across the compaction boundary
    while older and _is_tool(recent[0]):
        recent.insert(0, older.pop())
    if not older:
        return list(messages)

    summary_lines: list[str] = ["[Rolling Conversation Checkpoint Summary]"]
    for msg in older:
        role = str(getattr(msg, "type", "") or getattr(msg, "role", "turn"))
        text = " ".join(str(getattr(msg, "content", "") or "").split())[:220]
        if text:
            summary_lines.append(f"- {role}: {text}")
    checkpoint_text = "\n".join(summary_lines[:25])

    from langchain_core.messages import SystemMessage

    checkpoint_msg = SystemMessage(content=checkpoint_text)
    return [*system_msgs, checkpoint_msg, *recent]
