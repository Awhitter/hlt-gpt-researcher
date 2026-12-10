"""One authenticated HTTP request may submit to at most one signed-in subscription seat."""
import json
import logging

import httpx
import pytest

from tests.test_plan_door import BODY, FakePool, _app, finished, make_door, sse


ROUTE = "/plan/v1/chat/completions/single-attempt"
AUTH = {"Authorization": "Bearer door-secret"}
MARKER = "synthetic-private-question"
REQUEST = {**BODY, "messages": [{"role": "user", "content": MARKER}]}


@pytest.mark.parametrize("stream", [False, True])
def test_authenticated_private_route_returns_complete_provider_receipt(monkeypatch, stream):
    terminal = {"type": "response.completed", "response": {
        "id": "private-fixture", "status": "completed", "model": "gpt-real-snapshot",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "verified"}]}],
    }}
    sent = []
    door = make_door(FakePool(["a", "b"]), lambda _: httpx.Response(200, text=sse(terminal)), seen=sent)
    client = _app(door, monkeypatch)
    assert client.post(ROUTE, json=REQUEST).status_code == 401 and not sent
    response = client.post(ROUTE, headers=AUTH, json={**REQUEST, "stream": stream})
    assert response.status_code == 200 and len(sent) == 1
    if stream:
        assert response.text.endswith("data: [DONE]\n\n")
        packets = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        assert packets[0]["choices"][0]["delta"]["content"] == "verified"
        answer = packets[-1]
    else:
        answer = response.json()
        assert answer["choices"][0]["message"]["content"] == "verified"
    assert answer["plan"] == {"served": True, "model": BODY["model"], "providerModel": "gpt-real-snapshot"}


@pytest.mark.parametrize("failure,status", [
    ("before_headers", 504), ("first_event", 504), ("midstream_quota", 429),
    ("authentication", 502), ("no_model", 502), ("quota", 429), ("provider_error", 502), ("exception", 502),
])
def test_private_failure_never_moves_or_resends_a_question(monkeypatch, caplog, failure, status):
    pool, sent = FakePool(["a", "b"]), []
    private_error = "provider-echo-" + MARKER
    def submit(request):
        if len(sent) > 1:
            return httpx.Response(200, text=finished("unexpected retry"))
        if failure == "before_headers":
            raise httpx.ReadTimeout(private_error, request=request)
        if failure == "first_event":
            class Stalled(httpx.SyncByteStream):
                def __iter__(self):
                    raise httpx.ReadTimeout(private_error, request=request)
                    yield b""
            return httpx.Response(200, stream=Stalled())
        if failure in ("midstream_quota", "provider_error"):
            return httpx.Response(200, text=sse({"type": "response.created"}, {
                "type": "response.failed", "response": {"error": {
                    "code": "quota_" + MARKER if failure == "midstream_quota" else MARKER,
                    "message": private_error,
                }},
            }))
        if failure == "exception":
            raise ValueError(private_error)
        return httpx.Response({"authentication": 401, "no_model": 404, "quota": 429}[failure], json={"error": {"message": private_error}})

    client = _app(make_door(pool, submit, seen=sent), monkeypatch)
    with caplog.at_level(logging.INFO):
        response = client.post(ROUTE, headers=AUTH, json=REQUEST)
    assert response.status_code == status
    assert len(sent) == 1 and sent[0].headers["Authorization"] == "Bearer token-a"
    assert not pool.refreshes and not pool.resting and not pool.contexts
    health = client.get("/plan/v1/accounts", headers=AUTH).json()
    assert health["lastFailure"]["status"] == status and health["callsRunning"] == 0
    assert MARKER not in response.text + json.dumps(health) + caplog.text
