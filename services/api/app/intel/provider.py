"""OpenAI-compatible chat client for the intelligence layer.

One code path serves every deployment shape: Ollama on the laptop
(http://localhost:11434/v1, no key), or any hosted OpenAI-shaped API via
LLM_BASE_URL + LLM_API_KEY. json_object response format is requested but
retried without it — small local models and older gateways vary. Reasoning
models (qwen3, deepseek-r1) wrap output in <think> blocks; those are
stripped before parsing.
"""

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger("meridian.intel.llm")


class LLMError(Exception):
    pass


class LLMNotConfigured(LLMError):
    pass


class LLMUnavailable(LLMError):
    """The endpoint couldn't be reached or refused the call: nothing was
    generated, so it doesn't count against anyone's limit."""


class LLMTimeout(LLMError):
    pass


# refusals that happen before any generation: bad key, no credit, unknown
# model, throttled, overloaded
_REFUSED = frozenset({401, 402, 403, 404, 408, 429, 500, 502, 503, 504, 529})


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def structured_list(output: dict, field: str) -> list:
    value = output.get(field, [])
    if not isinstance(value, list):
        raise LLMError(f"model returned an invalid {field} list")
    return value


def _extract_json(content: str) -> dict[str, Any]:
    stripped = _THINK.sub("", content).strip()
    # tolerate prose fences around the object
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
    match = _JSON_OBJECT.search(stripped)
    if match is None:
        raise LLMError(f"model returned no JSON object: {content[:200]!r}")
    try:
        data = json.loads(match.group(0))
    except ValueError as err:
        raise LLMError(f"model returned invalid JSON: {err}") from err
    if not isinstance(data, dict):
        raise LLMError("model JSON is not an object")
    return data


def _log_tokens(usage: Any) -> None:
    """What a hosted model bills by. Not every endpoint reports it."""
    if isinstance(usage, dict):
        log.info("model call: model=%s tokens_in=%s tokens_out=%s", settings.llm_model,
                 usage.get("prompt_tokens"), usage.get("completion_tokens"))


async def chat_json(messages: list[dict[str, str]], *, max_tokens: int = 1400) -> dict:
    """messages → parsed JSON object. Raises an LLMError subclass.

    LLM_TIMEOUT_S bounds the whole call: httpx's own timeout restarts with
    every byte and every attempt."""
    try:
        async with asyncio.timeout(settings.llm_timeout_s):
            return await _chat_json(messages, max_tokens)
    except TimeoutError as err:
        raise LLMTimeout(f"no answer within {settings.llm_timeout_s:.0f}s") from err


async def _chat_json(messages: list[dict[str, str]], max_tokens: int) -> dict:
    if not settings.llm_base_url:
        raise LLMNotConfigured("LLM_BASE_URL is not set")

    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    messages = [dict(m) for m in messages]
    if "qwen3" in settings.llm_model and messages:
        # qwen3's thinking mode doubles latency on exactly the structured
        # tasks that don't benefit from it; other providers see plain text
        messages[0] = {**messages[0], "content": messages[0]["content"] + " /no_think"}

    body: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }

    async with httpx.AsyncClient(timeout=settings.llm_timeout_s) as client:
        for attempt in (1, 2):
            try:
                resp = await client.post(url, headers=headers, json=body)
            except httpx.ReadTimeout as err:
                raise LLMTimeout("model stopped answering") from err
            except httpx.HTTPError as err:
                raise LLMUnavailable(f"LLM endpoint unreachable: {err!r}") from err
            if resp.status_code == 400 and attempt == 1 and "response_format" in body:
                # gateway/model rejects json_object — try plain completion
                body = {k: v for k, v in body.items() if k != "response_format"}
                continue
            if resp.status_code in _REFUSED:
                raise LLMUnavailable(f"LLM refused with {resp.status_code}: {resp.text[:200]}")
            if resp.status_code != 200:
                raise LLMError(f"LLM returned {resp.status_code}: {resp.text[:200]}")
            try:
                answer = resp.json()
                _log_tokens(answer.get("usage"))
                message = answer["choices"][0]["message"]
                content = message.get("content") or ""
                # reasoning models (qwen3-style) can starve `content` while
                # filling a separate reasoning field; it's still our best
                # candidate on the fallback attempt
                if not content.strip() and attempt == 2:
                    content = message.get("reasoning") or ""
            except (AttributeError, KeyError, IndexError, TypeError, ValueError) as err:
                raise LLMError(f"malformed LLM response: {err}") from err
            if not isinstance(content, str):
                raise LLMError("malformed LLM response content")
            if not content.strip() and attempt == 1:
                body = {k: v for k, v in body.items() if k != "response_format"}
                continue
            return _extract_json(content)
    raise LLMError("LLM rejected both request shapes")
