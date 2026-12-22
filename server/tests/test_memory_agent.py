"""Memory capture on the V3 Platform API: history() → items, persisted before stop."""
import asyncio
import json
import sys

import httpx
import pytest

HISTORY = {
    "agent_session_id": "session-id",
    "status": "running",
    "start_ts": 1,
    "items": [
        {"role": "assistant", "content": "Hi! Tell me your name.", "turn_id": 1},
        {"role": "user", "content": "I'm Sam and I'm allergic to peanuts", "turn_id": 2},
        {"role": "assistant", "content": "", "turn_id": 3},
    ],
}


@pytest.fixture
def agent_module(fake_env, monkeypatch, tmp_path):
    sys.modules.pop("memory", None)
    sys.modules.pop("agent", None)
    import memory

    monkeypatch.setattr(memory, "DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setattr(memory.get_db, "__defaults__", (str(tmp_path / "memory.db"),))
    import agent

    return agent, memory


def _mock_api(monkeypatch, history_status=200):
    api = {"requests": []}

    async def send(self, request, **kwargs):
        body = json.loads(request.content) if request.content else None
        api["requests"].append((request.method, request.url.path, body))
        if request.url.path.endswith("/history"):
            payload = HISTORY if history_status == 200 else {"reason": "TaskNotFound"}
            return httpx.Response(history_status, json=payload, request=request)
        if request.url.path.endswith(":stop"):
            return httpx.Response(200, json={"agent_session_id": "session-id", "status": "stopping"}, request=request)
        return httpx.Response(201, json={"agent_session_id": "session-id", "create_ts": 1, "status": "starting"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return api


def test_turns_from_history_reads_items_not_dict_method(agent_module):
    agent, _ = agent_module
    assert agent.turns_from_history(HISTORY) == [
        {"role": "assistant", "content": "Hi! Tell me your name."},
        {"role": "user", "content": "I'm Sam and I'm allergic to peanuts"},
    ]
    assert agent.turns_from_history({"agent_session_id": "x", "status": "running", "items": []}) == []
    assert agent.turns_from_history({}) == []


def test_stop_reads_history_before_stop_and_persists(agent_module, monkeypatch):
    agent, memory = agent_module
    api = _mock_api(monkeypatch)
    instance = agent.Agent()
    asyncio.run(instance.start("ch", 111, 222, user_key="sam"))
    asyncio.run(instance.stop("session-id"))

    calls = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in api["requests"]]
    assert calls == [("POST", "ephemeral"), ("GET", "history"), ("POST", "session-id:stop")]
    remembered = memory.get_memory(memory.get_db(), "sam")
    assert any("peanuts" in t["content"] for t in remembered)


def test_returning_user_memory_is_in_instructions(agent_module, monkeypatch):
    agent, memory = agent_module
    memory.save_memory(memory.get_db(), "sam", [{"role": "user", "content": "I love jazz"}])
    api = _mock_api(monkeypatch)
    asyncio.run(agent.Agent().start("ch", 111, 222, user_key="sam"))
    body = api["requests"][0][2]
    instructions = body["agent"]["instructions"]
    assert instructions.startswith(agent.BASE_SYSTEM)
    assert "I love jazz" in instructions
    assert "system_messages" not in body["agent"]["pipeline"]["llm"]


def test_anonymous_user_gets_base_instructions_and_no_history_read(agent_module, monkeypatch):
    agent, _ = agent_module
    api = _mock_api(monkeypatch)
    instance = agent.Agent()
    asyncio.run(instance.start("ch", 111, 222))
    asyncio.run(instance.stop("session-id"))
    assert api["requests"][0][2]["agent"]["instructions"] == agent.BASE_SYSTEM
    assert [p.rsplit("/", 1)[-1] for _, p, _ in api["requests"]] == ["ephemeral", "session-id:stop"]


def test_history_failure_still_stops(agent_module, monkeypatch):
    agent, memory = agent_module
    api = _mock_api(monkeypatch, history_status=404)
    instance = agent.Agent()
    asyncio.run(instance.start("ch", 111, 222, user_key="sam"))
    asyncio.run(instance.stop("session-id"))
    assert api["requests"][-1][1].endswith("session-id:stop")
    assert memory.get_memory(memory.get_db(), "sam") == []


def test_start_route_passes_user_key(client):
    r = client.post("/startAgent", json={"channelName": "ch", "rtcUid": 111, "userUid": 222, "userKey": "sam"})
    assert r.status_code == 200
    assert client.fake_agent.started[0][3] == {"user_key": "sam"}
