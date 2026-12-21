"""Katailyst subscription receipts and OpenAI-compatible chat replies."""

import json
import re
import time
import uuid
from collections.abc import Iterator, Mapping
from typing import Any


class PlanDoorError(Exception):
    """A call the door cannot serve. ``status`` is what Katailyst sees; any of them means use the Gateway."""

    def __init__(self, status: int, kind: str, message: str, *, quotes_provider: bool = False):
        super().__init__(message)
        # The message is the provider's own words, which can repeat the prompt: answer with it, never log it.
        self.quotes_provider = quotes_provider
        self.status = status
        self.kind = kind
        self.message = message

    def body(self) -> dict[str, Any]:
        return {"error": {"type": self.kind, "message": self.message}}


def private_failure(status: int) -> PlanDoorError:
    """Only fixed local categories may leave the private subscription route."""
    if status == 400:
        return PlanDoorError(400, "invalid_request", "the private model request is invalid")
    if status in (402, 429):
        return PlanDoorError(429, "plan_unavailable", "the private plan call is unavailable")
    if status in (408, 504):
        return PlanDoorError(504, "plan_timeout", "the private plan call timed out")
    return PlanDoorError(502, "plan_error", "the private plan call could not be confirmed")


def collect_response(events: Iterator[dict[str, Any]], *, private: bool = False) -> dict[str, Any]:
    """The finished response from a Codex event stream.

    Output items are taken from ``response.output_item.done`` as they finish: the closing
    ``response.completed`` event has been seen with ``output: null`` (Hermes, May 2026), so it is
    only used for usage and status, and for its output when no item event came.
    """
    items: list[dict[str, Any]] = []
    final: dict[str, Any] | None = None
    for event in events:
        kind = event.get("type")
        if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            items.append(event["item"])
        elif kind in {"response.completed", "response.incomplete"} and isinstance(event.get("response"), dict):
            final = event["response"]
        elif kind in {"response.failed", "error"}:
            failed = event.get("response") if isinstance(event.get("response"), dict) else event
            error = failed.get("error") if isinstance(failed.get("error"), dict) else failed
            code = str(error.get("code") or error.get("type") or "plan_failed")
            status = 429 if "limit" in code or "quota" in code else 502
            if private:
                raise private_failure(status)
            reason = str(error.get("message") or "").strip()[:200]
            raise PlanDoorError(
                status, code, reason or "the plan did not finish this call", quotes_provider=bool(reason),
            )
    if final is None:
        raise PlanDoorError(502, "plan_incomplete", "the plan's answer ended early")
    if not items and isinstance(final.get("output"), list):
        items = [item for item in final["output"] if isinstance(item, dict)]
    return {**final, "output": items}


def plan_receipt(response: Mapping[str, Any], requested_model: str) -> dict[str, Any]:
    """Keep the caller's route and the model evidence the provider actually returned."""
    receipt: dict[str, Any] = {"served": True, "model": requested_model}
    model = response.get("model")
    if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:/_-]{0,199}", model):
        receipt["providerModel"] = model
    reasoning = response.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, Mapping) else None
    if isinstance(effort, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", effort):
        receipt["providerReasoningEffort"] = effort
    return receipt


def chat_completion(response: Mapping[str, Any], requested_model: str) -> dict[str, Any]:
    """The chat-completions answer for a finished Responses answer."""
    text: list[str] = []
    calls: list[dict[str, Any]] = []
    for item in response.get("output") or []:
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or []:
                if isinstance(part, Mapping) and part.get("type") in {"output_text", "text"}:
                    text.append(str(part.get("text") or ""))
        elif kind == "function_call":
            calls.append({
                "id": str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}"),
                "type": "function",
                "function": {"name": str(item.get("name") or ""), "arguments": str(item.get("arguments") or "{}")},
            })
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) if text else None}
    if calls:
        message["tool_calls"] = calls
    incomplete = response.get("status") == "incomplete"
    finish = "tool_calls" if calls else ("length" if incomplete else "stop")
    usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens") if isinstance(usage.get("input_tokens_details"), Mapping) else None
    reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens") if isinstance(usage.get("output_tokens_details"), Mapping) else None
    out_usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": int(usage.get("total_tokens") or prompt + completion),
    }
    if isinstance(cached, int):
        out_usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if isinstance(reasoning, int):
        out_usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return {
        "id": f"chatcmpl-plan-{response.get('id') or uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(response.get("created_at") or time.time()),
        "model": requested_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": out_usage,
        # Katailyst reads this to record the call as served on a plan, not by the Gateway.
        "plan": plan_receipt(response, requested_model),
    }


def stream_chunks(completion: Mapping[str, Any]) -> Iterator[str]:
    """One finished answer as chat-completions stream chunks, ending with usage and ``[DONE]``."""
    base = {"id": completion["id"], "object": "chat.completion.chunk", "created": completion["created"], "model": completion["model"]}
    choice = completion["choices"][0]
    message = choice["message"]
    delta: dict[str, Any] = {"role": "assistant"}
    if message.get("content"):
        delta["content"] = message["content"]
    if message.get("tool_calls"):
        delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(message["tool_calls"])]
    yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n"
    last = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}],
            "usage": completion["usage"], "plan": completion["plan"]}
    yield f"data: {json.dumps(last)}\n\n"
    yield "data: [DONE]\n\n"
