"""Standalone subprocess entrypoint for OpenAI-compatible HTTP provider bridges.

Supports:
- Generic OpenAI-compatible API ('api')
- OpenRouter gateway ('openrouter', https://openrouter.ai/api/v1)
- Local Ollama ('ollama')
- OpenCode Zen ('opencode', /chat/completions)
- Cline Pass / Cline AI ('cline', with X-Response-Format: openai)
- OpenAI / Codex API ('codex', /chat/completions)

Invoked by SubscribedAgentExecutor, SubscribedReviewer, and VanillaSummarizerBaseline
so that HTTP calls pass through the exact same RealCallLedger, process isolation,
and timeout guards as CLI providers.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from irh.application.auth_manager import resolve_http_endpoint_config
from irh.infrastructure.executors.capabilities import (
    is_opencode_free_model,
    normalize_opencode_http_model,
)

_HTTP_CLI_PROVIDERS = ["api", "openrouter", "ollama", "opencode", "cline", "codex"]


def _extract_message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return ""


def _extract_delta_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return ""


def _redact(text: str, secret: str | None) -> str:
    return text.replace(secret, "***REDACTED***") if secret else text


def invoke_openai_compatible_completion(
    provider: str,
    model: str,
    prompt: str,
    *,
    system_prompt: str | None = None,
    timeout_seconds: float = 120.0,
    reasoning_effort: str | None = None,
    stream: bool = True,
    on_progress: Callable[[str], None] | None = None,
) -> str:
    """Send a single chat completion request (SSE-streamed by default) to an OpenAI-compatible endpoint."""
    p_low = provider.strip().lower()
    ep = resolve_http_endpoint_config(p_low)
    if p_low != "ollama" and not ep.api_key:
        raise RuntimeError(
            f"No API key configured for provider '{p_low}'. "
            f"Run 'irh auth set-key --provider {p_low} --stdin' or '/auth key {p_low} <key>'."
        )

    api_model = model.strip()
    effective_effort = (
        reasoning_effort.strip()
        if isinstance(reasoning_effort, str) and reasoning_effort.strip()
        else None
    )
    if p_low == "opencode":
        api_model, inline_effort = normalize_opencode_http_model(api_model)
        effective_effort = effective_effort or inline_effort
        if ep.api_key == "public" and not is_opencode_free_model(api_model):
            raise RuntimeError(
                f"OpenCode Zen 'public' API key only permits free models (blocked '{api_model}'). "
                "Configure a personal Zen API key (oc_sk_...) to invoke paid models."
            )

    url = f"{ep.base_url.rstrip('/')}/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if ep.api_key:
        headers["Authorization"] = f"Bearer {ep.api_key}"
    if p_low == "cline" or "api.cline.bot" in ep.base_url.lower():
        headers["X-Response-Format"] = "openai"
    if p_low == "openrouter" or "openrouter.ai" in ep.base_url.lower():
        headers["X-Title"] = "Industry Research Harness (IRH)"

    default_system_prompt = (
        "You are a rigorous domain research and verification agent inside an "
        "epistemic research harness. Follow the prompt format instructions strictly."
    )
    resolved_system_prompt = (
        system_prompt.strip()
        if isinstance(system_prompt, str) and system_prompt.strip()
        else default_system_prompt
    )
    payload: dict[str, Any] = {
        "model": api_model,
        "messages": [
            {
                "role": "system",
                "content": resolved_system_prompt,
            },
            {"role": "user", "content": prompt},
        ],
    }
    omit_temperature = p_low == "codex" and (
        effective_effort is not None or api_model.lower().startswith(("o1", "o3", "o4", "gpt-5"))
    )
    if not omit_temperature:
        payload["temperature"] = 0.0
    if effective_effort:
        if p_low == "openrouter":
            payload["reasoning"] = {"effort": effective_effort}
        else:
            payload["reasoning_effort"] = effective_effort

    if stream:
        payload["stream"] = True
        headers["Accept"] = "text/event-stream, application/json"

    read_timeout = min(float(timeout_seconds), 120.0)
    client_timeout = httpx.Timeout(
        connect=30.0,
        read=read_timeout,
        write=30.0,
        pool=30.0,
    )
    t0 = time.monotonic()
    deadline = t0 + float(timeout_seconds)

    if not stream:
        try:
            with httpx.Client(
                timeout=client_timeout,
                trust_env=(p_low != "ollama"),
            ) as client:
                response = client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            raise RuntimeError(_redact(str(exc), ep.api_key)) from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(f"HTTP provider '{p_low}' returned empty choices.")
        content = _extract_message_text(
            choices[0].get("message") if isinstance(choices[0], dict) else None
        )
        if not content.strip():
            raise RuntimeError(f"HTTP provider '{p_low}' returned empty message content.")
        return content

    content_parts: list[str] = []
    content_chars = 0
    reasoning_chars = 0
    total_tokens: int | None = None
    last_progress_at = t0

    try:
        with httpx.Client(
            timeout=client_timeout,
            trust_env=(p_low != "ollama"),
        ) as client:
            with client.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code >= 400:
                    err_snippet = ""
                    try:
                        err_snippet = (
                            response.read().decode("utf-8", errors="replace")[:500].strip()
                        )
                    except Exception:
                        pass
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        detail = f"{exc}" + (f" body={err_snippet}" if err_snippet else "")
                        raise RuntimeError(_redact(detail, ep.api_key)) from exc

                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" not in content_type:
                    response.read()
                    data = response.json()
                    choices = data.get("choices") if isinstance(data, dict) else None
                    if not isinstance(choices, list) or not choices:
                        raise RuntimeError(f"HTTP provider '{p_low}' returned empty choices.")
                    usage = data.get("usage") if isinstance(data, dict) else None
                    if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
                        total_tokens = usage["total_tokens"]
                        if on_progress is not None:
                            on_progress(f"tokens used {total_tokens}")
                    content = _extract_message_text(
                        choices[0].get("message") if isinstance(choices[0], dict) else None
                    )
                    if not content.strip():
                        raise RuntimeError(
                            f"HTTP provider '{p_low}' returned empty message content."
                        )
                    return content

                for raw_line in response.iter_lines():
                    now = time.monotonic()
                    if now > deadline:
                        raise TimeoutError(
                            f"HTTP stream exceeded {float(timeout_seconds):.0f}s overall timeout"
                        )
                    line = raw_line.strip()
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    err_obj = chunk.get("error")
                    if isinstance(err_obj, (dict, str)) and err_obj:
                        raise RuntimeError(f"HTTP provider '{p_low}' stream error: {err_obj}")
                    usage = chunk.get("usage")
                    if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
                        total_tokens = usage["total_tokens"]
                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    first_choice = choices[0]
                    if not isinstance(first_choice, dict):
                        continue
                    delta = first_choice.get("delta")
                    if not isinstance(delta, dict):
                        delta = first_choice.get("message")
                    if not isinstance(delta, dict):
                        continue
                    delta_content = _extract_delta_text(delta.get("content"))
                    if delta_content:
                        content_parts.append(delta_content)
                        content_chars += len(delta_content)
                    delta_reasoning = _extract_delta_text(
                        delta.get("reasoning")
                    ) + _extract_delta_text(delta.get("reasoning_content"))
                    if delta_reasoning:
                        reasoning_chars += len(delta_reasoning)
                    if on_progress is not None and (now - last_progress_at) >= 2.0:
                        on_progress(
                            f"[stream] reasoning={reasoning_chars} chars, "
                            f"content={content_chars} chars ({now - t0:.1f}s)"
                        )
                        last_progress_at = now
    except Exception as exc:
        raise RuntimeError(_redact(str(exc), ep.api_key)) from exc

    if total_tokens is not None and on_progress is not None:
        on_progress(f"tokens used {total_tokens}")
    content = "".join(content_parts)
    if not content.strip():
        raise RuntimeError(
            f"HTTP provider '{p_low}' returned empty message content "
            f"(reasoning_chars={reasoning_chars})."
        )
    return content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IRH OpenAI-compatible HTTP provider bridge")
    parser.add_argument("--provider", required=True, choices=_HTTP_CLI_PROVIDERS)
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--reasoning-effort", default=None)
    parser.add_argument(
        "--stdin-json",
        action="store_true",
        help='Read JSON payload {"prompt": ..., "system_prompt": ...} from stdin.',
    )
    parser.add_argument(
        "--system-prompt-file",
        default=None,
        help="Optional UTF-8 file containing the system prompt.",
    )
    parser.add_argument("prompt", nargs="?", default=None, help="Prompt text")
    args = parser.parse_args(argv)

    prompt_text: str | None = args.prompt
    system_prompt_text: str | None = None

    if args.system_prompt_file:
        try:
            system_prompt_text = Path(args.system_prompt_file).read_text(encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"Failed to read --system-prompt-file: {exc}\n")
            return 1

    if args.stdin_json:
        try:
            raw_stdin = sys.stdin.read()
            payload_obj = json.loads(raw_stdin)
        except Exception as exc:
            sys.stderr.write(f"Invalid --stdin-json payload: {exc}\n")
            return 1
        if not isinstance(payload_obj, dict) or not isinstance(payload_obj.get("prompt"), str):
            sys.stderr.write(
                'Invalid --stdin-json payload: expected JSON object with string "prompt".\n'
            )
            return 1
        prompt_text = payload_obj["prompt"]
        if isinstance(payload_obj.get("system_prompt"), str):
            system_prompt_text = payload_obj["system_prompt"]

    if prompt_text is None:
        sys.stderr.write("Missing prompt argument (provide positional prompt or --stdin-json).\n")
        return 1

    def _emit_progress(line: str) -> None:
        sys.stderr.write(f"{line}\n")
        sys.stderr.flush()

    try:
        output = invoke_openai_compatible_completion(
            provider=args.provider,
            model=args.model,
            prompt=prompt_text,
            system_prompt=system_prompt_text,
            timeout_seconds=args.timeout,
            reasoning_effort=args.reasoning_effort,
            on_progress=_emit_progress,
        )
    except Exception as exc:
        sys.stderr.write(f"HTTP provider error ({args.provider}/{args.model}): {exc}\n")
        return 1

    sys.stdout.write(output)
    if not output.endswith("\n"):
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
