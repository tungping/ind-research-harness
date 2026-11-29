"""Strict framing helpers for subscription-CLI JSON responses."""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from decimal import Decimal
from typing import Any

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_THINK_BLOCK_RE = re.compile(
    r"<think(?:ing)?\b[^>]*>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL
)


class JsonObjectExtractionError(ValueError):
    """Raised when a response has no usable JSON object frame."""


def strip_terminal_framing(text: str, *, remove_think_blocks: bool = True) -> str:
    """Remove terminal framing that wraps a provider's JSON answer.

    Subscription CLIs write coloured banners, progress bars, and reasoning
    blocks to the same stdout stream as the final answer. This is only applied
    after strict parsing of the raw output fails, and it removes only terminal
    framing (ANSI escapes, carriage-return redraws, and optionally ``<think>``
    blocks). C0 control characters inside JSON strings are deliberately left
    alone: an unescaped control character is malformed JSON, not framing, and
    must still fail parsing.
    """
    if not text:
        return text

    # Escapes and reasoning blocks may span lines that are later redrawn by a
    # progress bar, so remove them before reducing CR-redrawn lines.
    text = _ANSI_ESCAPE_RE.sub("", text)
    if remove_think_blocks:
        text = _THINK_BLOCK_RE.sub("", text)
    # A progress bar redraws one line with CR without a newline. Keep only the
    # final rendered content of each line, while preserving real line breaks.
    text = text.replace("\r\n", "\n")
    return "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))


def _strict_json_loads(raw: bytes | str, *, label: str) -> Any:
    """Load one JSON value without repairing duplicate keys or numeric constants."""

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{label} contains duplicate JSON key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError(f"{label} contains non-JSON numeric constant {value!r}")

    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=reject_constant,
            object_pairs_hook=unique_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid UTF-8 JSON") from exc


def parse_cline_json_output(raw: bytes | str) -> tuple[str, dict[str, Any]]:
    """Extract one final completed Cline JSON-mode result from stdout NDJSON."""

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        event = _strict_json_loads(line, label=f"Cline JSON output line {line_number}")
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError(f"Cline JSON output line {line_number} is not a typed event object")
        events.append(event)
    results = [event for event in events if event.get("type") == "run_result"]
    if len(results) != 1:
        raise ValueError("Cline JSON output must contain exactly one run_result event")
    result = results[0]
    if not events or events[-1] is not result:
        raise ValueError("Cline run_result must be the last JSON output event")
    if result.get("finishReason") != "completed":
        raise ValueError("Cline run_result finishReason must be completed")
    response_text = result.get("text")
    if not isinstance(response_text, str) or not response_text.strip():
        raise ValueError("Cline run_result text must be a non-empty string")
    return response_text, result


def _reject_non_json_constant(value: str) -> Any:
    raise ValueError(f"Non-JSON numeric constant '{value}'")


def _scan_json_object(
    text: str,
    *,
    required_keys: Collection[str] | None,
) -> dict[str, Any]:
    """Scan already-normalized text for one usable JSON object."""
    decoder = json.JSONDecoder(parse_constant=_reject_non_json_constant)
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for start, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, end = decoder.raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            candidates.append((start, end, value))

    if not candidates:
        raise JsonObjectExtractionError("no self-contained JSON object was found")

    think_spans = [(match.start(), match.end()) for match in _THINK_BLOCK_RE.finditer(text)]

    def _inside_think(candidate: tuple[int, int, dict[str, Any]]) -> bool:
        return any(open_at <= candidate[0] < close_at for open_at, close_at in think_spans)

    if required_keys is not None:
        required = set(required_keys)
        matching = [candidate for candidate in candidates if required.issubset(candidate[2].keys())]
        # An object printed inside a reasoning block is commentary, even when it
        # happens to carry the response envelope's keys. Prefer an answer
        # outside every think block before falling back to position order.
        outside_think = [candidate for candidate in matching if not _inside_think(candidate)]
        if outside_think:
            matching = outside_think
        if matching:
            return max(matching, key=lambda candidate: (candidate[0], candidate[1]))[2]

        # Preserve ordinary schema-validation errors for a single exact JSON
        # object that is missing required fields. A nested object inside
        # malformed/framed output is not accepted as the response envelope.
        non_whitespace = text.strip()
        for start, end, value in candidates:
            if text[start:end].strip() == non_whitespace:
                return value
        raise JsonObjectExtractionError("no JSON object contained the required response fields")

    # Callers without an envelope contract get the largest complete object,
    # which normally is the outer object rather than one nested in it. A draft
    # object printed inside a reasoning block is only used when no answer
    # object exists outside every think block.
    pool = [candidate for candidate in candidates if not _inside_think(candidate)] or candidates
    return max(pool, key=lambda candidate: (candidate[1] - candidate[0], candidate[1]))[2]


def extract_json_object(
    text: str,
    *,
    required_keys: Collection[str] | None = None,
) -> dict[str, Any]:
    """Find one self-contained JSON object without repairing provider output.

    Providers occasionally emit a partial object, commentary, and then a valid
    final object. A first/last-brace slice joins those frames and can reject the
    valid object. ``JSONDecoder.raw_decode`` instead tests each object boundary
    independently. When required keys are supplied, the last object containing
    them wins; this keeps nested claim/citation objects from being mistaken for
    the response envelope.

    The raw output is parsed first, so valid JSON is never rewritten by terminal
    cleanup. Only when strict parsing fails is ANSI/progress framing removed and
    the scan retried; reasoning blocks are removed last, because that is the one
    step that could alter a legitimate string value. Malformed JSON remains
    malformed.
    """
    if not text or not text.strip():
        raise JsonObjectExtractionError("response is empty")

    try:
        return _scan_json_object(text, required_keys=required_keys)
    except JsonObjectExtractionError as strict_error:
        for remove_think_blocks in (False, True):
            sanitized = strip_terminal_framing(text, remove_think_blocks=remove_think_blocks)
            if sanitized == text or not sanitized.strip():
                continue
            try:
                return _scan_json_object(sanitized, required_keys=required_keys)
            except JsonObjectExtractionError:
                continue
        raise strict_error from None
