"""Terminal-framing tolerance tests for subscription-CLI JSON parsing (roadmap P0-4)."""

from __future__ import annotations

import json

import pytest

from irh.infrastructure.executors.json_protocol import (
    JsonObjectExtractionError,
    extract_json_object,
    strip_terminal_framing,
)


def test_extract_json_object_survives_ansi_progress_and_thinking_framing() -> None:
    raw = (
        "\x1b[1mIRH Provider v1.2\x1b[0m\r\n"
        "\x1b[32mfetching sources\x1b[0m\r"
        "\x1b[2Kfetching sources... done\r\n"
        '<think>I first considered {"schema_version": "draft"} but revised it.</think>\r\n'
        '\x1b[2K{"schema_version": "1.0", "articles": [{"title": "real"}]}\x1b[0m\r\n'
        "\x1b[?25h"
    )

    parsed = extract_json_object(raw, required_keys={"schema_version"})

    assert parsed == {"schema_version": "1.0", "articles": [{"title": "real"}]}


def test_extract_json_object_ignores_trailing_reasoning_object() -> None:
    raw = (
        '{"verdict": "APPROVE", "items": [{"target_id": "clm-1"}]}\n'
        '<think>A later draft object: {"verdict": "REJECT", "items": []}</think>\n'
    )

    assert extract_json_object(raw, required_keys={"verdict"}) == {
        "verdict": "APPROVE",
        "items": [{"target_id": "clm-1"}],
    }


def test_extract_json_object_survives_escapes_wedged_between_json_tokens() -> None:
    raw = '{\x1b[2K"verdict":\x1b[0m "APPROVE",\x1b[2K "items": []}\x1b[0m'

    assert extract_json_object(raw, required_keys={"verdict"}) == {
        "verdict": "APPROVE",
        "items": [],
    }


def test_extract_json_object_preserves_reasoning_tags_inside_valid_strings() -> None:
    payload = {"quote": "as the <think> trace showed </think> in the log", "verdict": "APPROVE"}
    raw = f"\x1b[32m{json.dumps(payload)}\x1b[0m"

    assert extract_json_object(raw, required_keys={"verdict"}) == payload


def test_strip_terminal_framing_keeps_json_content_and_newlines() -> None:
    assert strip_terminal_framing("a\r\nb") == "a\nb"
    assert strip_terminal_framing("progress 10%\rprogress 100%\n") == "progress 100%\n"
    assert strip_terminal_framing("\x1b[31mred\x1b[0m") == "red"


def test_extract_json_object_still_rejects_malformed_json() -> None:
    with pytest.raises(JsonObjectExtractionError):
        extract_json_object('\x1b[31m{"verdict": "APPROVE",}\x1b[0m', required_keys={"verdict"})
    with pytest.raises(JsonObjectExtractionError):
        extract_json_object("\x1b[31mno json here\x1b[0m")


def test_extract_json_object_does_not_repair_control_characters_in_strings() -> None:
    raw = '{"verdict": "APP\x08ROVE", "items": []}'

    with pytest.raises(JsonObjectExtractionError):
        extract_json_object(raw, required_keys={"verdict"})


def test_extract_json_object_rejects_non_json_numeric_constants() -> None:
    with pytest.raises(JsonObjectExtractionError):
        extract_json_object('{"verdict": "APPROVE", "score": NaN}', required_keys={"verdict"})
    with pytest.raises(JsonObjectExtractionError):
        extract_json_object('{"verdict": "APPROVE", "score": Infinity}')


def test_extract_json_object_prefers_answer_outside_think_without_required_keys() -> None:
    raw = (
        '<think>draft: {"title": "draft", "body": "a much longer draft body"}</think>\n'
        '{"title": "answer"}\n'
    )

    assert extract_json_object(raw) == {"title": "answer"}
