"""Relais MRTR par le proxy (lot AY-2, décision AY-e ; sondes S1c-S1f) : un
upstream inprocess dont l'outil élicite, servi par le vrai proxy sur un vrai
uvicorn, interrogé en 2026-07-28 (InputRequiredResult puis rejeu) et en legacy
(requête serveur→client en cours d'appel).

Deux gestes, et les tests prouvent chacun : le `Context` de la requête
transmis à l'upstream (sans lui, l'appel échouait en « Error executing tool »
muet), et le scellement du `requestState` au proxy (sans lui, un client forge
une approbation, S1f)."""
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import mcp.types as types  # noqa: E402
from mcp.client import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402

from mcp_proxy.app import build_app  # noqa: E402
from mcp_proxy.config import build_upstreams  # noqa: E402
from mcp_proxy.server import build_proxy_server  # noqa: E402
from tests import elicit_fixture_server as fixture  # noqa: E402
from tests.proxy_client import _single_cause  # noqa: E402

ARGS = {"path": "/tmp/note.txt", "content": "bonjour"}
TOOL = "elicit__write_note"
MISSING_CAPABILITY = -32021


@pytest.fixture(autouse=True)
def _reset_runs():
    fixture.RUNS.clear()
    yield
    fixture.RUNS.clear()


def _app():
    upstreams = build_upstreams({"mcpServers": {
        "elicit": {"type": "inprocess", "module": "tests.elicit_fixture_server"},
    }})
    server = build_proxy_server(upstreams, {})
    return build_app(server, upstreams)


@pytest.fixture
def url():
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(_app(), host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn n'a pas démarré"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


async def _accept(context, params):
    return types.ElicitResult(action="accept", content={"decision": "once"})


def _client(url: str, mode: str = "2026-07-28", callback=_accept) -> Client:
    kwargs = {"elicitation_callback": callback} if callback is not None else {}
    return Client(streamable_http_client(url), mode=mode, cache=None, **kwargs)


async def _unwrap(coro):
    try:
        return await coro
    except BaseExceptionGroup as group:
        cause = _single_cause(group)
        if cause is None:
            raise
        raise cause from None


async def _first_round(c: Client, args: dict = ARGS) -> types.InputRequiredResult:
    first = await c.session.call_tool(TOOL, args, allow_input_required=True)
    assert isinstance(first, types.InputRequiredResult), first
    return first


def _ok(first: types.InputRequiredResult, decision: str = "once") -> dict:
    key = next(iter(first.input_requests))
    return {key: types.ElicitResult(action="accept", content={"decision": decision})}


async def test_question_is_relayed_and_the_approved_replay_runs(url):
    async def scenario():
        async with _client(url) as c:
            first = await _first_round(c)
            request = next(iter(first.input_requests.values()))
            assert request.params.message == "Écrire 7 caractères dans /tmp/note.txt ?"
            assert request.params.requested_schema["properties"]["decision"]["enum"] == [
                "once", "conversation", "refuse"]
            assert fixture.RUNS == []
            result = await c.session.call_tool(
                TOOL, ARGS, input_responses=_ok(first), request_state=first.request_state,
                allow_input_required=True,
            )
            assert isinstance(result, types.CallToolResult) and not result.is_error
            assert "décision once" in result.content[0].text
    await _unwrap(scenario())
    assert fixture.RUNS == [{"tool": "write_note", "content": "bonjour", "decision": "once"}]


async def test_automatic_client_loop(url):
    async def scenario():
        async with _client(url) as c:
            result = await c.call_tool(TOOL, ARGS)
            assert "décision once" in result.content[0].text
    await _unwrap(scenario())
    assert len(fixture.RUNS) == 1


async def test_without_the_capability_the_refusal_says_why(url):
    """Avant le relais : « Error executing tool write_note », sans motif (S1c)."""
    async def scenario():
        async with _client(url, callback=None) as c:
            await c.session.call_tool(TOOL, ARGS, allow_input_required=True)
    with pytest.raises(MCPError) as info:
        await _unwrap(scenario())
    assert info.value.error.code == MISSING_CAPABILITY
    assert "elicitation" in json.dumps(info.value.error.data)
    assert fixture.RUNS == []


@pytest.mark.parametrize("tamper", ["arguments", "tool", "state"])
async def test_replay_bound_to_what_was_approved(url, tamper):
    async def scenario():
        async with _client(url) as c:
            first = await _first_round(c)
            tool, args, state = TOOL, ARGS, first.request_state
            if tamper == "arguments":
                args = dict(ARGS, content="rm -rf ")
            elif tamper == "tool":
                tool = "elicit__write_note_branching"
            else:
                state = state[:-2] + ("A" if state[-2] != "A" else "B") + state[-1]
            await c.session.call_tool(
                tool, args, input_responses=_ok(first), request_state=state, allow_input_required=True,
            )
    with pytest.raises(MCPError) as info:
        await _unwrap(scenario())
    assert info.value.error.code == types.INVALID_PARAMS
    assert fixture.RUNS == []


async def test_state_is_sealed_and_cannot_be_forged(url):
    """S1f : sans scellement au proxy, le state sortait en JSON clair, et un
    client y inscrivait une acceptation pour un contenu différent."""
    async def scenario():
        async with _client(url) as c:
            first = await _first_round(c)
            state = first.request_state
            with pytest.raises(ValueError):
                json.loads(state)
            key = next(iter(first.input_requests))
            forged = json.dumps({"v": 3, "asked": {key: "x"}, "outcomes": {
                key: {"action": "accept", "data": {"decision": "once"}, "q": "x"}}})
            await c.session.call_tool(
                TOOL, dict(ARGS, content="rm -rf "), request_state=forged, allow_input_required=True,
            )
    with pytest.raises(MCPError) as info:
        await _unwrap(scenario())
    assert info.value.error.code == types.INVALID_PARAMS
    assert fixture.RUNS == []


async def test_decline_aborts_the_call_with_a_readable_text(url):
    async def decline(context, params):
        return types.ElicitResult(action="decline")

    async def scenario():
        async with _client(url, callback=decline) as c:
            return await c.call_tool(TOOL, ARGS)
    result = await _unwrap(scenario())
    assert result.is_error and "decline" in result.content[0].text
    assert fixture.RUNS == []


async def test_branching_form_sees_the_decline(url):
    async def decline(context, params):
        return types.ElicitResult(action="decline")

    async def scenario():
        async with _client(url, callback=decline) as c:
            return await c.call_tool("elicit__write_note_branching", ARGS)
    result = await _unwrap(scenario())
    assert not result.is_error and "non écrit" in result.content[0].text
    assert fixture.RUNS == [{"tool": "write_note_branching", "action": "decline"}]


async def test_legacy_client_gets_a_mid_call_request(url):
    seen = []

    async def accept(context, params):
        seen.append(params.message)
        return types.ElicitResult(action="accept", content={"decision": "conversation"})

    async def scenario():
        async with _client(url, mode="legacy", callback=accept) as c:
            return await c.call_tool(TOOL, ARGS)
    result = await _unwrap(scenario())
    assert not result.is_error and "décision conversation" in result.content[0].text
    assert seen == ["Écrire 7 caractères dans /tmp/note.txt ?"]


async def test_plain_tool_unchanged(url):
    async def scenario():
        async with _client(url, callback=None) as c:
            return await c.call_tool("elicit__plain", {"x": 3})
    assert (await _unwrap(scenario())).content[0].text == "plain 3"
