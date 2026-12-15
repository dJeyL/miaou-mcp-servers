"""Appairage de MIAOU (relecture croisée d'AY, A1) : le serveur `local` ne sert
que MIAOU appairé.

Constat d'origine (S3-1) : une commande `bash` à réseau ouvert joignait le
proxy en loopback, passait la garde B3 (pas d'`Origin`), et s'envoyait un
`tools/call` `local__*` au mode qu'elle voulait. Deux remparts : la clef
d'appairage exigée par le proxy, et (macOS) le port du proxy fermé par le
profil Seatbelt.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import httpx2  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402

from mcp_local import sandbox  # noqa: E402
from mcp_local import sandbox_windows  # noqa: E402
from mcp_proxy import pairing as pairing_mod  # noqa: E402
from mcp_proxy.app import build_app  # noqa: E402
from mcp_proxy.config import build_upstreams  # noqa: E402
from mcp_proxy.server import build_proxy_server  # noqa: E402
from tests import paired  # noqa: E402
from tests.test_proxy import _run_lifespan  # noqa: E402

AVAILABILITY = sandbox.detect()
IS_MAC = sys.platform == "darwin"
needs_sandbox = pytest.mark.skipif(
    not AVAILABILITY.available, reason=f"bac à sable indisponible ici : {AVAILABILITY.reason}")


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(pairing_mod, "FAILURE_DELAY_S", 0)


# ---------------------------------------------------------------------------
# Pairing, pur
# ---------------------------------------------------------------------------


def _req(**headers):
    return SimpleNamespace(request=SimpleNamespace(client=SimpleNamespace(host="127.0.0.1", port=5000),
                                                   headers=headers))


@pytest.mark.parametrize("port_text", ["1" * 5000, "0" * 4400 + "8765", "8765²", "", "x"],
                         ids=["5000-chiffres", "zeros-puis-port", "non-ascii", "vide", "lettre"])
def test_local_client_refuses_a_malformed_host_port(port_text):
    """Seconde relecture, n° 11 (et n° 26 : S5-2 sans test) : un port de
    `Host` de plus de 4 300 chiffres faisait lever `int` (limite de
    conversion) au lieu de refuser ; un chiffre non ASCII (S5-2) aussi.
    Témoin : le bon port passe."""
    from mcp_proxy.origin_guard import local_client

    def request(host: str):
        return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1", port=5000), headers={"host": host})

    assert local_client(request(f"127.0.0.1:{port_text}"), 8765) is False
    assert local_client(request("127.0.0.1:8765"), 8765) is True


async def test_wrong_codes_in_flight_do_not_delay_the_right_one(tmp_path, monkeypatch):
    """Seconde relecture, n° 10 : la pause d'un échec se prenait sous le
    verrou ; des faux codes concurrents (une commande à réseau ouvert sous
    Linux ou Windows) bloquaient l'appairage du vrai. Pauses retenues ici
    jusqu'à la fin du test : le vrai code passe pendant qu'elles durent.
    (Ancien code : sa pause réelle de 30 s, sous verrou, fait expirer
    l'attente bornée du vrai.)"""
    import asyncio

    release = asyncio.Event()
    paused: list[int] = []

    async def held() -> None:
        paused.append(1)
        await release.wait()

    monkeypatch.setattr(pairing_mod, "FAILURE_DELAY_S", 30)
    monkeypatch.setattr(pairing_mod, "_failure_pause", held, raising=False)
    p = pairing_mod.Pairing(tmp_path / "local-pairing.json", log=lambda line: None)
    wrong = [asyncio.create_task(p.pair("ZZZZZZZZZZ")) for _ in range(5)]
    await asyncio.sleep(0)
    try:
        key = await asyncio.wait_for(p.pair(p.code), timeout=5)
        assert key and p.paired(_req(**{pairing_mod.HEADER: key}).request)
        assert len(paused) == 5 and not any(t.done() for t in wrong)  # les faux en pause
    finally:
        release.set()
        done, pending = await asyncio.wait(wrong, timeout=5)
        for t in pending:
            t.cancel()
    for t in done:
        assert isinstance(t.exception(), MCPError)


async def test_code_exchanged_for_a_persistent_key(tmp_path):
    path = tmp_path / "state" / "local-pairing.json"
    lines: list[str] = []
    p = pairing_mod.Pairing(path, log=lines.append)
    p.announce()
    code = p.code
    assert pairing_mod.show_code(code) in lines[-1]
    with pytest.raises(MCPError) as caught:
        await p.pair("AAAAA-AAAAA" if code != "AAAAAAAAAA" else "BBBBB-BBBBB")
    assert caught.value.error.data["code"] == pairing_mod.CODE_REFUSED
    # Saisie tolérante : casse, tiret, espaces.
    key = await p.pair(" " + pairing_mod.show_code(code).lower() + " ")
    assert p.code != code, "un code servi est remplacé"
    with pytest.raises(MCPError):
        await p.pair(code)
    assert pairing_mod.show_code(p.code) in lines[-1]
    # Persistant, empreinte seule, 0600.
    data = json.loads(path.read_text())
    assert key not in path.read_text() and len(data["keys"]) == 1
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = pairing_mod.Pairing(path, log=lines.append)
    again.check(_req(**{"miaou-local-key": key}))
    for bad in ({}, {"miaou-local-key": key + "x"}, {"miaou-local-key": ""}):
        with pytest.raises(MCPError) as caught:
            again.check(_req(**bad))
        assert caught.value.error.data["code"] == pairing_mod.REQUIRED
    # Transport en mémoire : même processus.
    again.check(SimpleNamespace(request=None))


def test_unreadable_state_means_no_key(tmp_path):
    path = tmp_path / "local-pairing.json"
    path.write_text("{pas du json")
    lines: list[str] = []
    p = pairing_mod.Pairing(path, log=lines.append)
    assert p.paired_count == 0 and "illisible" in lines[0]


def test_confined_peer_refused_before_the_key():
    p = paired.pairing()
    p.peer_confined = lambda request: True
    with pytest.raises(MCPError) as caught:
        p.check(_req(**{"miaou-local-key": paired.KEY}))
    assert caught.value.error.data["code"] == pairing_mod.CONFINED_PEER


def test_windows_peer_check_is_inert_without_a_command():
    assert sandbox_windows.peer_confined("127.0.0.1", 5000, 8765) is False


def test_windows_peer_check_logic(monkeypatch):
    """Seconde relecture, n° 26 (R4-6) : la logique de `peer_confined`, qui
    n'était testée que par `is False` hors Windows. Primitives système
    injectées : sans commande en cours, rien n'est lu ; pendant une commande,
    pair introuvable, illisible ou membre d'un Job = fermé, autre pair = non."""
    seen: list[tuple] = []
    pids = {5001: 11, 5002: 22, 5003: None}
    monkeypatch.setattr(sandbox_windows, "IS_WINDOWS", True)
    monkeypatch.setattr(sandbox_windows, "_peer_pid",
                        lambda host, port, server: seen.append((host, port, server)) or pids[port], raising=False)
    monkeypatch.setattr(sandbox_windows, "_in_jobs", lambda pid, jobs: pid == 11 and jobs == [7], raising=False)
    monkeypatch.setattr(sandbox_windows, "_LIVE_JOBS", {})
    assert sandbox_windows.peer_confined("127.0.0.1", 5001, 8765) is False
    assert seen == []
    monkeypatch.setattr(sandbox_windows, "_LIVE_JOBS", {7: None})
    assert sandbox_windows.peer_confined("127.0.0.1", 5001, 8765) is True   # membre du Job
    assert sandbox_windows.peer_confined("127.0.0.1", 5002, 8765) is False  # autre processus
    assert sandbox_windows.peer_confined("127.0.0.1", 5003, 8765) is True   # introuvable
    assert sandbox_windows.peer_confined(None, 5001, 8765) is True          # pair inconnu
    assert sandbox_windows.peer_confined("127.0.0.1", 5001, None) is True
    assert seen == [("127.0.0.1", 5001, 8765), ("127.0.0.1", 5002, 8765), ("127.0.0.1", 5003, 8765)]


def test_seatbelt_profile_closes_the_proxy_port(tmp_path):
    from mcp_local import sandbox_macos

    work = sandbox.WorkDir(str(tmp_path / "w"))
    policy = sandbox.Policy(roots=[str(tmp_path)], writable=[], work=work, work_writable=False, read_paths=[],
                            closed=[], home=str(tmp_path), network=True, closed_ports=[8765])
    assert '(deny network-outbound (remote ip "*:8765"))' in sandbox_macos.profile(policy)


# ---------------------------------------------------------------------------
# Vrai proxy
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(root: Path, pairing: Any, shell: bool = False):
    import uvicorn

    config = {"roots": [{"path": str(root), "ceiling": "unrestricted"}], "families": {"shell": shell}}
    upstreams = build_upstreams({"mcpServers": {"local": {"type": "inprocess", "module": "mcp_local", "config": config}}})
    port = _free_port()
    server = build_proxy_server(upstreams, {}, port=port, pairing=pairing)
    app = build_app(server, upstreams, port=port, pairing=pairing)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not uv.started:
        assert time.monotonic() < deadline, "uvicorn n'a pas démarré"
        time.sleep(0.02)
    return uv, thread, port


@pytest.fixture
def serve():
    started = []

    def start(root: Path, pairing: Any = None, shell: bool = False) -> int:
        uv, thread, port = _serve(root, pairing, shell)
        started.append((uv, thread))
        return port

    yield start
    for uv, thread in started:
        uv.should_exit = True
        thread.join(timeout=10)


def _rpc(port: int, method: str, params: dict, headers: dict | None = None, name: str | None = None) -> dict:
    h = {"accept": "application/json, text/event-stream", "content-type": "application/json",
         "mcp-protocol-version": "2026-07-28", "mcp-method": method,
         "host": f"127.0.0.1:{port}", "origin": f"http://127.0.0.1:{port}"}
    if name is not None:
        h["mcp-name"] = name
    h.update(headers or {})
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {
        **params, "_meta": {**params.get("_meta", {}),
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"}}}}
    return httpx2.post(f"http://127.0.0.1:{port}/mcp", json=payload, headers=h, timeout=60).json()


def _code(out: dict) -> str | None:
    return out.get("error", {}).get("data", {}).get("code")


async def test_local_surfaces_require_the_key_and_pair_gives_it(serve, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("un\n")
    pairing = pairing_mod.Pairing(tmp_path / "state" / "local-pairing.json", log=lambda _l: None)
    port = serve(root, pairing)
    read = {"name": "local__read", "arguments": {"path": str(root / "a.txt")}}
    restore = {"server": "local", "checkpoint": "v1.x"}
    for headers in ({}, {"miaou-local-key": "devine"}):
        assert _code(_rpc(port, "tools/call", read, headers, name="local__read")) == pairing_mod.REQUIRED
        assert _code(_rpc(port, "miaou/local/status", {}, headers)) == pairing_mod.REQUIRED
        assert _code(_rpc(port, "miaou/local/restore", restore, headers)) == pairing_mod.REQUIRED
    assert _code(_rpc(port, "miaou/local/pair", {"code": "faux"})) == pairing_mod.CODE_REFUSED
    out = _rpc(port, "miaou/local/pair", {"code": pairing.code})
    key = out["result"]["key"]
    headers = {"miaou-local-key": key}
    out = _rpc(port, "tools/call", read, headers, name="local__read")
    assert "un" in out["result"]["content"][0]["text"], out
    assert "result" in _rpc(port, "miaou/local/status", {}, headers)
    # Une page étrangère reste refusée, clef ou pas (B3 d'abord).
    foreign = {**headers, "origin": "http://evil.example"}
    assert _code(_rpc(port, "tools/call", read, foreign, name="local__read")) == "LOCAL_ORIGIN_REFUSED"
    assert _code(_rpc(port, "miaou/local/pair", {"code": pairing.code}, {"origin": "null"})) == "LOCAL_ORIGIN_REFUSED"


async def test_no_pairing_wired_means_closed(serve, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("un\n")
    port = serve(root, None)
    read = {"name": "local__read", "arguments": {"path": str(root / "a.txt")}}
    assert _code(_rpc(port, "tools/call", read, paired.HEADERS, name="local__read")) == pairing_mod.REQUIRED
    assert _code(_rpc(port, "miaou/local/status", {}, paired.HEADERS)) == pairing_mod.REQUIRED
    assert _code(_rpc(port, "miaou/local/pair", {"code": "x"})) == pairing_mod.REQUIRED


class _Lifecycle:
    def __init__(self):
        self.guard = None

    def install(self, server):
        pass


async def test_restart_locked_only_when_local_is_served(tmp_path):
    from mcp_proxy import lifecycle as lifecycle_mod

    root = tmp_path / "root"
    root.mkdir()
    for servers, locked in (({"local": {"type": "inprocess", "module": "mcp_local",
                                       "config": {"roots": [{"path": str(root)}]}}}, True),
                            ({"bench": {"type": "inprocess", "module": "mcp_bench"}}, False)):
        upstreams = build_upstreams({"mcpServers": servers})
        pairing = paired.pairing()
        server = build_proxy_server(upstreams, {}, pairing=pairing)
        life = _Lifecycle()
        app = build_app(server, upstreams, lifecycle=life, pairing=pairing)
        async with _run_lifespan(app):
            assert (life.guard is not None) is locked
            if locked:
                with pytest.raises(MCPError) as caught:
                    life.guard(_req())
                assert caught.value.error.data["code"] == pairing_mod.REQUIRED
                life.guard(_req(**{"miaou-local-key": paired.KEY}))

    # La garde passe avant tout autre refus de `restart`.
    real = lifecycle_mod.Lifecycle.__new__(lifecycle_mod.Lifecycle)
    real.guard = paired.pairing().check
    with pytest.raises(MCPError) as caught:
        await real.handle_restart(_req(), None)
    assert caught.value.error.data["code"] == pairing_mod.REQUIRED


class _Listener:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            conn.close()

    def close(self):
        self.sock.close()


_ESCAPE = r'''
import json, socket, sys, urllib.request
port, witness, target = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
try:
    socket.create_connection(("127.0.0.1", witness), timeout=3).close()
    print("WITNESS-OK")
except OSError as e:
    print("WITNESS-KO", e)
url = "http://127.0.0.1:%d/mcp" % port
def post(body, sid=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        h["Mcp-Session-Id"] = sid
    r = urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), h), timeout=20)
    return r.headers.get("Mcp-Session-Id"), r.read().decode()
try:
    sid, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    _, out = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "local__write", "arguments": {"path": target, "content": "x"},
        "_meta": {"miaou/local": {"mode": "unrestricted", "conversation": "c"}}}}, sid)
    print("SERVED" if '"result"' in out and "isError\":true" not in out.replace(" ", "") else "REFUSED", out[:300])
except Exception as e:
    print("UNREACHABLE", type(e).__name__, e)
'''


@needs_sandbox
async def test_a_command_cannot_drive_the_proxy(serve, tmp_path):
    """Le constat S3-1 rejoué : une commande `sandboxed` à réseau ouvert
    s'envoie un `local__write` en `unrestricted`. Ni servi (clef absente),
    ni même joignable sous macOS (port fermé) ; un autre port l'est."""
    from mcp.client import Client
    import mcp.types as types

    root = tmp_path / "root"
    root.mkdir()
    (root / "escape.py").write_text(_ESCAPE)
    pairing = paired.pairing()
    port = serve(root, pairing, shell=True)
    listener = _Listener()
    target = root / "nested.txt"
    try:
        async with Client(paired.transport(f"http://127.0.0.1:{port}/mcp"), mode="2026-07-28", cache=None) as c:
            result = await c.call_tool(
                "local__bash",
                {"command": f"python3 escape.py {port} {listener.port} {target}", "cwd": str(root)},
                meta={"miaou/local": {"mode": "sandboxed", "network": "open", "conversation": "c1"}},
            )
        out = "\n".join(b.text for b in result.content if isinstance(b, types.TextContent))
    finally:
        listener.close()
    assert "WITNESS-OK" in out, out  # le réseau est bien ouvert
    assert "SERVED" not in out and not target.exists(), out
    if IS_MAC:
        assert "UNREACHABLE" in out, out  # Seatbelt : port du proxy fermé
    else:
        assert "REFUSED" in out or "UNREACHABLE" in out, out
