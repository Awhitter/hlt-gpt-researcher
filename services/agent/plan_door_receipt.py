"""Katailyst subscription receipts and OpenAI-compatible chat replies."""

import json
import re
import time
import uuid
from collections.abc import Iterator, Mapping
from typing import Any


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
