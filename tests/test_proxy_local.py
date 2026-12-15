"""Serveur `local` derrière le proxy (lot AY-1) : outils préfixés, extension
`miaou/local` déclarée seulement si un serveur `local` a démarré, plusieurs
instances agrégées par nom d'upstream, retrait sur config invalide."""
import shutil
import subprocess
import sys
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
from mcp.shared.exceptions import MCPError  # noqa: E402
from pydantic import TypeAdapter  # noqa: E402

from mcp_proxy import local_ext  # noqa: E402
from mcp_proxy.app import build_app  # noqa: E402
from mcp_proxy.config import build_upstreams  # noqa: E402
from mcp_proxy.server import build_proxy_server  # noqa: E402
from tests import paired  # noqa: E402
from tests.proxy_client import _single_cause, call_tool, list_tools  # noqa: E402
from tests.test_proxy import _run_lifespan  # noqa: E402

GIT = shutil.which("git")


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.invalid")


async def _rpc(server, method: str, params: dict | None = None) -> dict:
    try:
        async with Client(server, mode="2026-07-28") as client:
            request = types.Request[Any, str](method=method, params=params)
            return await client.session.send_request(request, TypeAdapter(dict[str, Any]))
    except BaseExceptionGroup as group:
        cause = _single_cause(group)
        if cause is None:
            raise
        raise cause from None


def _entry(*roots: Path, **extra) -> dict:
    return {"type": "inprocess", "module": "mcp_local",
            "config": {"roots": [{"path": str(r)} for r in roots], **extra}}


@pytest.fixture
def dirs(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        (d / "f.txt").write_text(f"{d.name}\n")
    if GIT:
        subprocess.run([GIT, "-C", str(a), "init", "-q", "-b", "main"], check=True)
    return a, b


async def _started(servers: dict):
    upstreams = build_upstreams({"mcpServers": servers})
    tool_map: dict = {}
    pairing = paired.pairing()
    server = build_proxy_server(upstreams, tool_map, pairing=pairing)
    app = build_app(server, upstreams, pairing=pairing)
    return server, upstreams, app


async def test_two_instances_aggregated_and_prefixed(dirs):
    a, b = dirs
    server, upstreams, app = await _started({
        "local": _entry(a),
        "work": {**_entry(b), "config": {"roots": [{"path": str(b), "ceiling": "read-only"}]}},
        "bench": {"type": "inprocess", "module": "mcp_bench"},
    })
    async with _run_lifespan(app):
        names = [t.name for t in (await list_tools(server)).tools]
        assert "local__read" in names and "work__read" in names and "local__git_status" in names
        result = await call_tool(server, "work__read", {"path": str(b / "f.txt")})
        assert "1\tb" in result.content[0].text
        refused = await call_tool(server, "local__read", {"path": str(b / "f.txt")})
        assert refused.is_error and "hors des racines" in refused.content[0].text

        async with Client(server, mode="auto") as client:
            assert local_ext.EXTENSION_ID in (client.server_capabilities.extensions or {})
        status = (await _rpc(server, local_ext.STATUS_METHOD, {}))["servers"]
        assert set(status) == {"local", "work"}
        assert status["work"]["roots"][0]["ceiling"] == "read-only"
        assert status["local"]["modes"] == ["read-only", "ask", "accept-edits", "sandboxed", "unrestricted"]
        assert status["work"]["roots"][0]["max_mode"] == "read-only"
        if GIT:
            assert status["local"]["roots"][0]["git"]["branch"] == "main"
        assert status["work"]["roots"][0]["git"] is None
        # Méthode hors outils : le modèle ne la voit pas.
        assert not any("status" == n.split("__")[-1] for n in names if n.startswith("local"))
        assert "## local" in server.instructions and "skill MCP « local »" in server.instructions


async def test_no_local_server_no_extension(dirs):
    server, upstreams, app = await _started({"bench": {"type": "inprocess", "module": "mcp_bench"}})
    async with _run_lifespan(app):
        assert local_ext.EXTENSION_ID not in server.extensions
        with pytest.raises(MCPError) as info:
            await _rpc(server, local_ext.STATUS_METHOD, {})
        assert info.value.error.code == types.METHOD_NOT_FOUND


async def test_disabled_entry_no_extension(dirs):
    a, _ = dirs
    server, upstreams, app = await _started({"local": {**_entry(a), "disabled": True}})
    async with _run_lifespan(app):
        assert "local" not in upstreams
        assert local_ext.EXTENSION_ID not in server.extensions


async def test_invalid_config_removes_the_upstream_and_starts_the_others(dirs, capsys):
    server, upstreams, app = await _started({
        "local": {"type": "inprocess", "module": "mcp_local", "config": {"roots": []}},
        "bench": {"type": "inprocess", "module": "mcp_bench"},
    })
    async with _run_lifespan(app):
        assert "local" not in upstreams and "bench" in upstreams
        assert local_ext.EXTENSION_ID not in server.extensions
        names = [t.name for t in (await list_tools(server)).tools]
        assert not any(n.startswith("local__") for n in names)
    assert "roots" in capsys.readouterr().err
