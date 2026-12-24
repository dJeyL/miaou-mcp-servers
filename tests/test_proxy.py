"""Tests pour le paquet mcp_proxy : config, upstreams, routing."""
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Assure que servers/ et la racine sont dans sys.path
_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import mcp.types as types

import mcp_proxy
import mcp_proxy.server
from mcp_proxy.server import ToolCatalogCache
from tests.proxy_client import call_tool, list_tools
from mcp_proxy import (
    InProcessUpstream,
    StdioUpstream,
    apply_proxy_env_overrides_to_process,
    build_app,
    build_proxy_server,
    build_upstreams,
    compute_proxy_env_overrides,
    load_config,
    merge_proxy_env_overrides,
    resolve_proxy_url,
)


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------

def test_load_config_nominal(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"port": 8765, "mcpServers": {}}')
    cfg = load_config(cfg_file)
    assert cfg["port"] == 8765


def test_load_config_missing_port(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"mcpServers": {}}')
    with pytest.raises(ValueError, match="port"):
        load_config(cfg_file)


def test_load_config_invalid_json_raises_clear_error(tmp_path):
    """PRX3 : un config.json malformé doit lever un message clair, pas un
    json.JSONDecodeError brut face à l'opérateur."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{not valid json")
    with pytest.raises(ValueError, match="JSON"):
        load_config(cfg_file)


# ---------------------------------------------------------------------------
# build_upstreams
# ---------------------------------------------------------------------------

def test_build_upstreams_inprocess():
    cfg = {
        "port": 8765,
        "mcpServers": {"bench": {"type": "inprocess", "module": "mcp_bench"}},
    }
    upstreams = build_upstreams(cfg)
    assert "bench" in upstreams
    assert isinstance(upstreams["bench"], InProcessUpstream)


def test_build_upstreams_stdio():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "ext": {"command": "uv", "args": ["run", "something.py"]}
        },
    }
    upstreams = build_upstreams(cfg)
    assert isinstance(upstreams["ext"], StdioUpstream)


def test_build_upstreams_protocol_era_key():
    """`protocol_era` impose l'ère d'un upstream stdio ou http : "auto" par défaut
    (sonde puis repli), "legacy" pour `initialize` d'emblée. Passé tel quel en
    `mode` au `Client` du SDK."""
    cfg = {
        "port": 8765,
        "mcpServers": {
            "s": {"command": "uv"},
            "s_legacy": {"command": "uv", "protocol_era": "legacy"},
            "h": {"type": "http", "url": "http://127.0.0.1:9/mcp"},
            "h_legacy": {"type": "http", "url": "http://127.0.0.1:9/mcp", "protocol_era": "legacy"},
            "i": {"type": "inprocess", "module": "mcp_bench"},
        },
    }
    upstreams = build_upstreams(cfg)
    assert {name: up.mode for name, up in upstreams.items()} == {
        "s": "auto",
        "s_legacy": "legacy",
        "h": "auto",
        "h_legacy": "legacy",
        "i": None,
    }


@pytest.mark.parametrize(
    "entry, match",
    [
        ({"command": "uv", "protocol_era": "2026-07-28"}, "'protocol_era'"),
        ({"type": "http", "url": "http://x/mcp", "protocol_era": "modern"}, "'protocol_era'"),
        ({"type": "inprocess", "module": "mcp_bench", "protocol_era": "legacy"}, "inprocess"),
    ],
)
def test_build_upstreams_rejects_a_misplaced_or_unknown_protocol_era(entry, match):
    """Une valeur hors "auto"/"legacy" est une erreur de config signalée au
    démarrage, pas un mode passé au SDK ; un inprocess n'a pas de fil, la clé
    n'y a pas de sens."""
    with pytest.raises(ValueError, match=match):
        build_upstreams({"port": 8765, "mcpServers": {"x": entry}})


def test_build_upstreams_config_instructions_key():
    """`instructions` d'une entrée est posée sur l'upstream, quel que soit son
    type, sans attendre start() : elle ne dépend d'aucun échange avec lui."""
    cfg = {
        "port": 8765,
        "mcpServers": {
            "s": {"command": "uv", "instructions": "consigne stdio"},
            "h": {"type": "http", "url": "http://127.0.0.1:9/mcp", "instructions": "consigne http"},
            "i": {"type": "inprocess", "module": "mcp_bench", "instructions": "consigne inprocess"},
            "n": {"command": "uv"},
        },
    }
    upstreams = build_upstreams(cfg)
    assert {name: up.config_instructions for name, up in upstreams.items()} == {
        "s": "consigne stdio",
        "h": "consigne http",
        "i": "consigne inprocess",
        "n": None,
    }


@pytest.mark.parametrize("value", [["ligne"], {"a": 1}, 42])
def test_build_upstreams_rejects_non_string_instructions(value):
    """Une consigne qui n'est pas une chaîne est une erreur de config signalée au
    démarrage, pas un objet rendu par str() dans le system prompt du client."""
    with pytest.raises(ValueError, match="'instructions'"):
        build_upstreams({"port": 8765, "mcpServers": {"x": {"command": "uv", "instructions": value}}})


def test_build_upstreams_unknown_type():
    cfg = {
        "port": 8765,
        "mcpServers": {"bad": {"type": "grpc"}},
    }
    with pytest.raises(ValueError, match="grpc"):
        build_upstreams(cfg)


def test_build_upstreams_inprocess_missing_module():
    cfg = {
        "port": 8765,
        "mcpServers": {"oops": {"type": "inprocess"}},
    }
    with pytest.raises(ValueError, match="module"):
        build_upstreams(cfg)


def test_build_upstreams_disabled_skipped():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "bench": {"type": "inprocess", "module": "mcp_bench"},
            "off": {"disabled": True, "command": "uv", "args": []},
            # `_disabled` est l'ancienne orthographe, encore lue.
            "legacy_off": {"_disabled": True, "command": "uv", "args": []},
            # La clé canonique l'emporte sur elle quand les deux sont là.
            "on": {
                "disabled": False,
                "_disabled": True,
                "type": "inprocess",
                "module": "mcp_bench",
            },
        },
    }
    upstreams = build_upstreams(cfg)
    assert "bench" in upstreams
    assert "off" not in upstreams
    assert "legacy_off" not in upstreams
    assert "on" in upstreams


def test_legacy_disabled_key_warns_once_per_block(capsys):
    """La tolérance doit se voir : sinon l'ancienne orthographe ne migre jamais."""
    cfg = {
        "port": 8765,
        "mcpServers": {
            "legacy_off": {"_disabled": True, "command": "uv", "args": []},
            "both": {
                "disabled": False,
                "_disabled": True,
                "type": "inprocess",
                "module": "mcp_bench",
            },
        },
    }
    build_upstreams(cfg)
    err = capsys.readouterr().err
    assert "mcpServers.legacy_off" in err
    assert "former spelling" in err
    assert "mcpServers.both" in err
    assert "'disabled' wins" in err


def test_canonical_disabled_key_stays_silent(capsys):
    cfg = {
        "port": 8765,
        "mcpServers": {
            "off": {"disabled": True, "command": "uv", "args": []},
            "bench": {"type": "inprocess", "module": "mcp_bench"},
        },
    }
    build_upstreams(cfg)
    assert "_disabled" not in capsys.readouterr().err


def test_build_upstreams_stdio_missing_command():
    cfg = {
        "port": 8765,
        "mcpServers": {"oops": {"args": ["run"]}},
    }
    with pytest.raises(ValueError, match="command"):
        build_upstreams(cfg)


# ---------------------------------------------------------------------------
# StdioUpstream — timeout de handshake (PRX4)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stdio_upstream_start_times_out_on_hanging_handshake():
    """PRX4 : un subprocess qui ne répond jamais à initialize ne doit pas
    bloquer le démarrage du proxy indéfiniment — timeout avec message clair."""
    import asyncio

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _hanging_stdio_client(params):
        await asyncio.sleep(10)
        yield (None, None)

    with patch("mcp.client.stdio.stdio_client", _hanging_stdio_client):
        upstream = StdioUpstream(command="does-not-matter", args=[], timeout=0.05)
        with pytest.raises(RuntimeError, match=r"handshake\) sous 0\.05 s .*`timeout`"):
            await upstream.start()


# ---------------------------------------------------------------------------
# InProcessUpstream — liste et appel d'outils
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_inprocess_upstream_list_tools():
    upstream = InProcessUpstream("mcp_bench")
    await upstream.start()
    tools = await upstream.list_tools()
    names = {t.name for t in tools}
    assert {
        "echo",
        "add",
        "sleep",
        "get_image",
        "get_json_resource",
        "dns_lookup",
        "reverse_dns",
    } == names


@pytest.mark.asyncio
async def test_inprocess_upstream_call_echo():
    from unittest.mock import AsyncMock, patch

    upstream = InProcessUpstream("mcp_bench")
    await upstream.start()
    with patch("asyncio.sleep", new=AsyncMock()):
        result = await upstream.call_tool("echo", {"text": "test"})
    # convert_result=True wraps the string in a TextContent block
    assert any("test" in str(r) for r in result)


# ---------------------------------------------------------------------------
# Proxy server — préfixage et routing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_proxy_list_tools_prefixes():
    """Les outils doivent apparaître préfixés du nom du serveur."""
    mock_upstream = MagicMock()
    import mcp.types as types

    mock_upstream.list_tools = AsyncMock(
        return_value=[
            types.Tool(name="echo", description="", inputSchema={"type": "object"}),
            types.Tool(name="add", description="", inputSchema={"type": "object"}),
        ]
    )

    upstreams = {"bench": mock_upstream}
    tool_map: dict = {}
    server = build_proxy_server(upstreams, tool_map)

    result = await list_tools(server)
    names = {t.name for t in result.tools}
    assert "bench__echo" in names
    assert "bench__add" in names
    assert "echo" not in names


@pytest.mark.asyncio
async def test_proxy_call_tool_routes_correctly():
    """call_tool doit dépréfixer le nom et router vers le bon upstream."""
    mock_upstream = MagicMock()
    import mcp.types as types

    mock_upstream.list_tools = AsyncMock(
        return_value=[types.Tool(name="echo", description="", inputSchema={"type": "object"})]
    )
    mock_upstream.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            content=[types.TextContent(type="text", text="hello")]
        )
    )

    upstreams = {"bench": mock_upstream}
    tool_map: dict = {}
    server = build_proxy_server(upstreams, tool_map)

    # Peuple le tool_map via list_tools
    await list_tools(server)
    await call_tool(server, "bench__echo", {"text": "hello"})
    mock_upstream.call_tool.assert_awaited_once_with("echo", {"text": "hello"})


# ---------------------------------------------------------------------------
# InProcessUpstream — support env
# ---------------------------------------------------------------------------

def test_build_upstreams_inprocess_env_stored():
    """L'entrée env de config.json est transmise à InProcessUpstream."""
    cfg = {
        "port": 8765,
        "mcpServers": {
            "brave": {
                "type": "inprocess",
                "module": "mcp_bench",
                "env": {"MY_SECRET": "value"},
            }
        },
    }
    upstreams = build_upstreams(cfg)
    assert upstreams["brave"]._env == {"MY_SECRET": "value"}


@pytest.mark.asyncio
async def test_inprocess_upstream_env_applied_before_import():
    """os.environ.setdefault est appelé avant importlib.import_module."""
    sentinel_key = "MIAOU_TEST_SENTINEL_KEY_XYZ"
    import os
    os.environ.pop(sentinel_key, None)

    upstream = InProcessUpstream("mcp_bench", env={sentinel_key: "sentinel-value"})
    await upstream.start()

    assert os.environ.get(sentinel_key) == "sentinel-value"
    del os.environ[sentinel_key]


@pytest.mark.asyncio
async def test_inprocess_upstream_env_does_not_override_existing():
    """setdefault ne doit pas écraser une variable déjà présente."""
    import os
    key = "MIAOU_TEST_EXISTING_KEY_XYZ"
    os.environ[key] = "original"

    upstream = InProcessUpstream("mcp_bench", env={key: "should-not-override"})
    await upstream.start()

    assert os.environ[key] == "original"
    del os.environ[key]


# ---------------------------------------------------------------------------
# Override CLI --proxy / --noproxy
# ---------------------------------------------------------------------------

def test_resolve_proxy_url_adds_scheme_if_missing():
    assert resolve_proxy_url("127.0.0.1:3128") == "http://127.0.0.1:3128"


def test_resolve_proxy_url_keeps_existing_scheme():
    assert resolve_proxy_url("https://proxy.example:3128") == "https://proxy.example:3128"


def test_compute_proxy_env_overrides_none_by_default():
    assert compute_proxy_env_overrides(None, False) is None


def test_compute_proxy_env_overrides_proxy_sets_all_case_variants():
    overrides = compute_proxy_env_overrides("127.0.0.1:3128", False)
    assert overrides == {
        "http_proxy": "http://127.0.0.1:3128",
        "https_proxy": "http://127.0.0.1:3128",
        "HTTP_PROXY": "http://127.0.0.1:3128",
        "HTTPS_PROXY": "http://127.0.0.1:3128",
        "all_proxy": "http://127.0.0.1:3128",
        "ALL_PROXY": "http://127.0.0.1:3128",
    }


def test_compute_proxy_env_overrides_noproxy_clears_all_case_variants():
    overrides = compute_proxy_env_overrides(None, True)
    assert overrides == {
        "http_proxy": None,
        "https_proxy": None,
        "HTTP_PROXY": None,
        "HTTPS_PROXY": None,
        "all_proxy": None,
        "ALL_PROXY": None,
    }


def test_apply_proxy_env_overrides_to_process_sets_and_clears(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://old:1")
    monkeypatch.delenv("https_proxy", raising=False)

    apply_proxy_env_overrides_to_process(
        {"http_proxy": "http://new:2", "https_proxy": "http://new:2"}
    )
    assert os.environ["http_proxy"] == "http://new:2"
    assert os.environ["https_proxy"] == "http://new:2"

    apply_proxy_env_overrides_to_process({"http_proxy": None, "https_proxy": None})
    assert "http_proxy" not in os.environ
    assert "https_proxy" not in os.environ


def test_merge_proxy_env_overrides_none_leaves_env_untouched():
    assert merge_proxy_env_overrides(None, None) is None
    assert merge_proxy_env_overrides({"A": "1"}, None) == {"A": "1"}


def test_merge_proxy_env_overrides_cli_wins_over_config_env():
    """--proxy écrase un http_proxy déjà défini explicitement dans config.json."""
    env = {"http_proxy": "http://from-config:1", "OTHER": "kept"}
    overrides = {"http_proxy": "http://from-cli:2", "https_proxy": "http://from-cli:2"}
    merged = merge_proxy_env_overrides(env, overrides)
    assert merged == {
        "http_proxy": "http://from-cli:2",
        "https_proxy": "http://from-cli:2",
        "OTHER": "kept",
    }


def test_merge_proxy_env_overrides_noproxy_removes_config_env():
    """--noproxy retire même un http_proxy explicitement défini dans config.json."""
    env = {"http_proxy": "http://from-config:1", "OTHER": "kept"}
    overrides = {"http_proxy": None, "https_proxy": None}
    merged = merge_proxy_env_overrides(env, overrides)
    assert merged == {"OTHER": "kept"}


def test_build_upstreams_stdio_applies_proxy_overrides():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "external": {
                "type": "stdio",
                "command": "uv",
                "args": ["run", "servers/mcp_bench.py", "--transport", "stdio"],
                "env": {"http_proxy": "http://from-config:1"},
            }
        },
    }
    overrides = {"http_proxy": "http://from-cli:2", "https_proxy": "http://from-cli:2"}
    upstreams = build_upstreams(cfg, proxy_env_overrides=overrides)
    assert upstreams["external"]._env == {
        "http_proxy": "http://from-cli:2",
        "https_proxy": "http://from-cli:2",
    }


# ---------------------------------------------------------------------------
# InProcessUpstream — support config (multi-instance du même module)
# ---------------------------------------------------------------------------

def test_build_upstreams_inprocess_config_stored():
    """L'entrée config de config.json est transmise à InProcessUpstream."""
    cfg = {
        "port": 8765,
        "mcpServers": {
            "ibm_prod": {
                "type": "inprocess",
                "module": "mcp_bench",
                "config": {"base_url": "https://prod.example.com"},
            }
        },
    }
    upstreams = build_upstreams(cfg)
    assert upstreams["ibm_prod"]._config == {"base_url": "https://prod.example.com"}


@pytest.mark.asyncio
async def test_inprocess_upstream_uses_build_when_available():
    """Un module avec build(config) est instancié via build(), pas via l'attribut mcp."""
    import types as _types

    from mcp.server.mcpserver import MCPServer

    fake_module = _types.ModuleType("mcp_fake_buildable")
    captured: dict = {}

    def build(config=None):
        captured["config"] = config
        server = MCPServer("fake")

        @server.tool()
        def get_base_url() -> str:
            return (config or {}).get("base_url", "unset")

        return server

    fake_module.build = build
    sys.modules["mcp_fake_buildable"] = fake_module

    try:
        upstream = InProcessUpstream("mcp_fake_buildable", config={"base_url": "https://prod.example.com"})
        await upstream.start()
        assert captured["config"] == {"base_url": "https://prod.example.com"}
        result = await upstream.call_tool("get_base_url", {})
        assert any("prod.example.com" in str(r) for r in result)
    finally:
        del sys.modules["mcp_fake_buildable"]


@pytest.mark.asyncio
async def test_inprocess_upstream_falls_back_to_mcp_singleton_without_build():
    """Non-régression : un module sans build() (tous les serveurs existants
    aujourd'hui) continue de résoudre via l'attribut module.mcp, comme avant."""
    upstream = InProcessUpstream("mcp_bench")
    await upstream.start()
    tools = await upstream.list_tools()
    assert {t.name for t in tools} >= {"echo", "add"}


@pytest.mark.asyncio
async def test_inprocess_upstream_warns_on_shared_module_without_build(capsys):
    """PRX5 : deux entrées inprocess pointant le même module sans build()
    partagent le même singleton MCPServer (env figé au premier import) — un
    warning stderr doit signaler la situation, pas silencieusement."""
    first = InProcessUpstream("mcp_bench")
    second = InProcessUpstream("mcp_bench")
    await first.start()
    capsys.readouterr()  # ignore un éventuel warning du 1er import (déjà chargé par d'autres tests)
    await second.start()
    captured = capsys.readouterr()
    assert "mcp_bench" in captured.err
    assert "build" in captured.err


@pytest.mark.asyncio
async def test_inprocess_upstream_two_instances_same_module_different_config():
    """Le cas d'usage cible : deux instances du même module (un seul fichier),
    chacune avec sa propre config, produisent des MCPServer indépendants qui
    renvoient des valeurs différentes."""
    import types as _types

    from mcp.server.mcpserver import MCPServer

    fake_module = _types.ModuleType("mcp_fake_multi")

    def build(config=None):
        server = MCPServer("fake-multi")

        @server.tool()
        def get_base_url() -> str:
            return (config or {}).get("base_url", "unset")

        return server

    fake_module.build = build
    sys.modules["mcp_fake_multi"] = fake_module

    try:
        upstream_prod = InProcessUpstream("mcp_fake_multi", config={"base_url": "prod"})
        upstream_uat = InProcessUpstream("mcp_fake_multi", config={"base_url": "uat"})
        await upstream_prod.start()
        await upstream_uat.start()

        result_prod = await upstream_prod.call_tool("get_base_url", {})
        result_uat = await upstream_uat.call_tool("get_base_url", {})

        assert any("prod" in str(r) for r in result_prod)
        assert any("uat" in str(r) for r in result_uat)
    finally:
        del sys.modules["mcp_fake_multi"]


@pytest.mark.asyncio
async def test_proxy_call_tool_falls_back_to_prefix_when_not_in_tool_map():
    """P2 : si `name` n'est pas dans tool_map au moment de l'appel (ex. le
    rafraîchissement automatique du cache SDK n'a pas (encore) exposé cet
    outil précis), le fallback par préfixe doit router quand même vers le bon
    upstream plutôt que de renvoyer "Outil inconnu" à tort."""
    import mcp.types as types

    mock_upstream = MagicMock()
    mock_upstream.list_tools = AsyncMock(return_value=[])  # cache SDK : rien à lister
    mock_upstream.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            content=[types.TextContent(type="text", text="hello")]
        )
    )
    upstreams = {"bench": mock_upstream}
    tool_map: dict = {}  # "bench__echo" absent malgré le upstream connu
    server = build_proxy_server(upstreams, tool_map)

    await call_tool(server, "bench__echo", {"text": "hi"})
    mock_upstream.call_tool.assert_awaited_once_with("echo", {"text": "hi"})


@pytest.mark.asyncio
async def test_proxy_call_tool_unknown_prefix_still_fails():
    """Le fallback ne doit pas masquer un vrai outil inconnu : un préfixe qui
    ne correspond à aucun upstream reste une erreur (T7 : fusion de deux tests
    quasi-identiques, même chemin de code — outil inconnu = préfixe inconnu
    ici, aucun upstream enregistré). isError textuel, comme avant la 2.x :
    c'est ce que le modèle lit, et le seul refus qu'il puisse corriger."""
    upstreams: dict = {}
    tool_map: dict = {}
    server = build_proxy_server(upstreams, tool_map)

    result = await call_tool(server, "ghost__tool")
    assert result.is_error is True
    assert result.content[0].text == "Outil inconnu : 'ghost__tool'"


# ---------------------------------------------------------------------------
# build_app — /mcp sans slash final ne doit pas rediriger (307)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_build_app_mcp_without_trailing_slash_no_redirect():
    """POST /mcp doit être servi directement, sans 307 vers /mcp/.

    Mount("/mcp", ...) redirige par défaut en 307 ; certains clients MCP ne
    suivent pas les redirections sur POST/DELETE, d'où l'intérêt du test.
    On appelle directement l'app ASGI (sans lifespan ni vrai handshake MCP,
    déjà couverts par d'autres tests) et on inspecte le scope reçu en aval.
    """
    server = build_proxy_server({}, {})
    app = build_app(server, {})

    received_paths = []

    async def fake_session_manager_handle_request(self, scope, receive, send):
        received_paths.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    with patch.object(
        mcp_proxy.app.StreamableHTTPSessionManager,
        "handle_request",
        new=fake_session_manager_handle_request,
    ):
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "headers": [],
            "query_string": b"",
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        sent = []

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)

    assert received_paths == ["/mcp/"]
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    assert status == 200


# ---------------------------------------------------------------------------
# Erreurs d'outil : ce qui sort en isError, ce qui sort en erreur JSON-RPC
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_upstream_exception_reaches_the_model_as_iserror_text():
    """Le `Server` bas niveau du SDK 2.x n'enveloppe plus les exceptions d'outil :
    sans la prise de handle_call_tool, celle-ci sortirait en erreur JSON-RPC de
    code 0, et le modèle ne lirait plus rien. Comme en 1.x : isError + str(e)."""
    upstream = MagicMock()
    upstream.call_tool = AsyncMock(side_effect=RuntimeError("boom REF_UNKNOWN cité"))
    upstream.list_tools = AsyncMock(return_value=[])

    server = build_proxy_server({"other": upstream}, {"other__t": ("other", "t")})
    result = await call_tool(server, "other__t")

    assert result.is_error is True
    assert result.content[0].text == "boom REF_UNKNOWN cité"


@pytest.mark.asyncio
async def test_a_schemaless_tool_does_not_take_the_whole_listing_down():
    """Le SDK 2.x valide un résultat contre le schéma du protocole avant de
    l'émettre : un seul `inputSchema` sans `"type": "object"` ferait rejeter
    TOUT le tools/list en INTERNAL_ERROR, les autres upstreams avec. Le proxy
    complète le schéma plutôt que de laisser un outil éteindre les autres."""
    sloppy = MagicMock()
    sloppy.list_tools = AsyncMock(
        return_value=[types.Tool(name="vague", description="", input_schema={})]
    )
    sound = MagicMock()
    sound.list_tools = AsyncMock(
        return_value=[
            types.Tool(name="echo", description="", input_schema={"type": "object"})
        ]
    )
    server = build_proxy_server({"sloppy": sloppy, "sound": sound}, {})

    result = await list_tools(server)
    by_name = {t.name: t for t in result.tools}
    assert set(by_name) == {"sloppy__vague", "sound__echo"}
    assert by_name["sloppy__vague"].input_schema["type"] == "object"


@pytest.mark.asyncio
async def test_param_header_annotations_are_not_republished():
    """`x-mcp-header` demande au client de recopier l'argument dans un en-tête
    `Mcp-Param-*`. Republiée, c'est le serveur DU PROXY qui l'exigerait de son
    client (400 `-32020` en ère moderne, mesuré), quelle que soit l'ère de
    l'upstream. Retirée à toute profondeur — mais seulement là où c'est une
    annotation : une propriété qui s'appelle `x-mcp-header`, ou une donnée
    d'`enum` qui contient la clé, restent intactes."""
    schema = {
        "type": "object",
        "properties": {
            "region": {"type": "string", "x-mcp-header": "Region"},
            "nested": {
                "type": "object",
                "properties": {"zone": {"type": "string", "x-mcp-header": "Zone"}},
            },
            "x-mcp-header": {"type": "object", "enum": [{"x-mcp-header": "data"}]},
        },
        "required": ["region"],
    }
    upstream = MagicMock()
    upstream.list_tools = AsyncMock(
        return_value=[types.Tool(name="regional", description="", input_schema=schema)]
    )
    server = build_proxy_server({"demo": upstream}, {})

    published = (await list_tools(server)).tools[0].input_schema
    assert published == {
        "type": "object",
        "properties": {
            "region": {"type": "string"},
            "nested": {"type": "object", "properties": {"zone": {"type": "string"}}},
            "x-mcp-header": {"type": "object", "enum": [{"x-mcp-header": "data"}]},
        },
        "required": ["region"],
    }


@pytest.mark.asyncio
async def test_remote_upstream_jsonrpc_error_is_flattened_to_iserror():
    """La réponse d'erreur JSON-RPC d'un upstream DISTANT est la sienne, pas un
    contrat du proxy : elle reste aplatie en isError, comme en 1.x. Seule une
    MCPError d'un upstream inprocess traverse (test suivant)."""
    from mcp.shared.exceptions import MCPError

    upstream = MagicMock()
    upstream.call_tool = AsyncMock(
        side_effect=MCPError(-31999, "refus distant", data={"code": "REF_UNKNOWN"})
    )
    upstream.list_tools = AsyncMock(return_value=[])

    server = build_proxy_server({"other": upstream}, {"other__t": ("other", "t")})
    result = await call_tool(server, "other__t")

    assert result.is_error is True
    assert "refus distant" in result.content[0].text


@pytest.mark.asyncio
async def test_inprocess_mcperror_crosses_the_proxy_with_its_data():
    """Une MCPError levée délibérément par un outil inprocess (REF_UNKNOWN de
    mcp_docs) traverse en erreur JSON-RPC, `data` intact — sur le vrai chemin
    JSON-RPC, pas sur l'objet Python."""
    from mcp.shared.exceptions import MCPError

    upstream = InProcessUpstream("mcp_docs")
    await upstream.start()
    server = build_proxy_server({"docs": upstream}, {})
    await list_tools(server)

    with pytest.raises(MCPError) as exc_info:
        await call_tool(server, "docs__list", {"ref": "att-99", "session_id": "conv-1"})
    assert exc_info.value.error.data == {"code": "REF_UNKNOWN"}


def test_proxy_without_docs_does_not_import_mcp_docs(tmp_path):
    """PRX2 : un proxy configuré sans l'entrée docs ne doit pas importer
    mcp_docs (ni pymupdf/python-docx/openpyxl/python-pptx, ni instancier
    DocsServer()). Vérifié dans un subprocess neuf : mcp_docs est déjà chargé
    dans le process de test par les autres cas."""
    import subprocess
    import textwrap

    script = textwrap.dedent(
        f"""
        import asyncio, sys
        sys.path.insert(0, {str(_ROOT)!r})
        sys.path.insert(0, {str(_SERVERS)!r})
        from mcp_proxy import build_upstreams, build_proxy_server

        cfg = {{"port": 8765, "mcpServers": {{"bench": {{"type": "inprocess", "module": "mcp_bench"}}}}}}
        upstreams = build_upstreams(cfg)

        async def go():
            for u in upstreams.values():
                await u.start()
            build_proxy_server(upstreams, {{}})

        asyncio.run(go())
        assert "mcp_docs" not in sys.modules, "mcp_docs importé alors que docs est absent de la config"
        print("OK")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


# ---------------------------------------------------------------------------
# Lifespan — un upstream qui refuse de démarrer n'empêche pas les autres
# ---------------------------------------------------------------------------

from contextlib import asynccontextmanager


@asynccontextmanager
async def _run_lifespan(asgi_app):
    """Déclenche le lifespan Starlette d'une app construite par build_app()."""
    import anyio

    startup_done = anyio.Event()
    shutdown = anyio.Event()
    errors: list[BaseException] = []

    messages: list[dict] = []

    async def receive():
        if not startup_done.is_set():
            startup_done.set()
            return {"type": "lifespan.startup"}
        await shutdown.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message):
        messages.append(message)
        if message["type"] == "lifespan.startup.failed":
            errors.append(RuntimeError(message.get("message", "")))

    async with anyio.create_task_group() as tg:
        tg.start_soon(lambda: asgi_app({"type": "lifespan"}, receive, send))
        # Laisse le startup s'exécuter
        while not any(m["type"].startswith("lifespan.startup.") for m in messages):
            await anyio.sleep(0.01)
        if errors:
            raise errors[0]
        try:
            yield
        finally:
            shutdown.set()


class _FailingUpstream(InProcessUpstream):
    """Upstream dont start() lève, comme mcp_web sans moteur de recherche utilisable."""

    def __init__(self, message: str = "clef d'API absente") -> None:
        super().__init__("mcp_bench")
        self._message = message

    async def start(self) -> None:
        raise RuntimeError(self._message)


@pytest.mark.asyncio
async def test_lifespan_skips_upstream_that_fails_to_start(capsys):
    """Un upstream en échec est écarté ; les autres démarrent et restent servis."""
    upstreams = {
        "bench": InProcessUpstream("mcp_bench"),
        "broken": _FailingUpstream(),
    }
    server = build_proxy_server(upstreams, {})
    app = build_app(server, upstreams)

    # build_app renvoie un wrapper ASGI ; le lifespan vit sur l'app Starlette
    # interne, qu'on atteint via le routeur du wrapper.
    async with _run_lifespan(app):
        assert "bench" in upstreams
        # Retiré de la table de routage : sinon _resolve_via_prefix le verrait
        # encore et un appel d'outil échouerait de façon obscure.
        assert "broken" not in upstreams
        tools = await list_tools(server)
        names = [t.name for t in tools.tools]
        assert any(n.startswith("bench__") for n in names)
        assert not any(n.startswith("broken__") for n in names)

    out = capsys.readouterr().err
    assert "unavailable" in out
    assert "clef d'API absente" in out


# ---------------------------------------------------------------------------
# HttpUpstream — serveur MCP distant (lot AB-2.1)
# ---------------------------------------------------------------------------

def test_build_upstreams_http():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "remote": {"type": "http", "url": "https://example.test/mcp"}
        },
    }
    upstreams = build_upstreams(cfg)
    up = upstreams["remote"]
    assert isinstance(up, mcp_proxy.HttpUpstream)
    assert up._url == "https://example.test/mcp"
    assert up._headers is None
    # Aucune auth à cette étape : un upstream HTTP sans auth doit rester
    # parfaitement fonctionnel contre un serveur ouvert.
    assert up._auth is None


def test_build_upstreams_http_headers_and_timeout():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "remote": {
                "type": "http",
                "url": "https://example.test/mcp",
                "headers": {"X-Api-Key": "secret"},
                "timeout": 5,
            }
        },
    }
    up = build_upstreams(cfg)["remote"]
    assert up._headers == {"X-Api-Key": "secret"}
    assert up._timeout == 5


def test_build_upstreams_http_missing_url():
    cfg = {
        "port": 8765,
        "mcpServers": {"remote": {"type": "http"}},
    }
    with pytest.raises(ValueError, match="url"):
        build_upstreams(cfg)


def test_http_upstream_default_timeout_is_its_own_constant():
    """La borne HTTP ne doit pas être celle des subprocess stdio.

    Les deux mesurent des choses différentes (subprocess qui ne démarre pas vs
    serveur distant injoignable). Partager la constante ferait bouger l'une en
    croyant ne toucher qu'à l'autre.
    """
    up = mcp_proxy.HttpUpstream("https://example.test/mcp")
    assert up._timeout == mcp_proxy._HTTP_HANDSHAKE_TIMEOUT_S
    assert mcp_proxy._HTTP_HANDSHAKE_TIMEOUT_S is not mcp_proxy._STDIO_HANDSHAKE_TIMEOUT_S


async def test_http_upstream_start_times_out(monkeypatch):
    """Un serveur distant qui accepte puis ne répond jamais ne doit pas bloquer
    le démarrage du proxy entier : erreur claire, bornée.

    Le stub dort BEAUCOUP plus longtemps que la borne, et le test doit finir en
    quelques centièmes : c'est la borne qui le termine, pas le stub. S'il se
    mettait à durer, c'est que la borne ne s'applique plus.
    """
    import anyio
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _never_responds(*a, **kw):
        await anyio.sleep_forever()
        yield (None, None)  # pragma: no cover

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamable_http_client", _never_responds
    )
    up = mcp_proxy.HttpUpstream("https://example.test/mcp", timeout=0.05)
    async with anyio.create_task_group() as tg:
        up.host_tasks_in(tg)
        with anyio.fail_after(5):
            with pytest.raises(RuntimeError, match="handshake"):
                await up.start()
        tg.cancel_scope.cancel()


async def test_http_upstream_needs_a_host_task_group():
    """La tâche de service doit vivre dans un task group qui SURVIT à
    l'appelant : celui du lifespan.

    Laisser start() créer le sien rendrait le cancel scope propriété de la
    tâche appelante — or elle peut être éphémère (une requête /authorize/{name}),
    et le scope resterait ouvert dans une tâche morte. anyio répond alors
    "Attempted to exit a cancel scope that isn't the current task's current
    cancel scope", message qui remplace la cause réelle. Défaut trouvé en
    lançant réellement le parcours, pas en relisant le code.
    """
    up = mcp_proxy.HttpUpstream("https://example.test/mcp")
    with pytest.raises(RuntimeError, match="host_tasks_in"):
        await up.start()


async def test_http_upstream_delegates_to_session():
    """list_tools/call_tool délèguent à la session, comme StdioUpstream."""
    up = mcp_proxy.HttpUpstream("https://example.test/mcp")
    session = MagicMock()
    tool = types.Tool(name="echo", description="d", inputSchema={"type": "object"})
    session.list_tools = AsyncMock(return_value=MagicMock(tools=[tool]))
    block = types.TextContent(type="text", text="hi")
    session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[block]))
    up._session = session

    assert await up.list_tools() == [tool]
    relayed = await up.call_tool("echo", {"text": "hi"})
    assert relayed.content == [block]
    assert relayed.is_error is False
    session.call_tool.assert_awaited_once_with("echo", {"text": "hi"})


async def test_http_upstream_relays_is_error_and_meta():
    """`isError` et `_meta` de l'upstream traversent le proxy (lot AI).

    Avant, seul `content` passait : le SDK ré-enveloppait la liste en
    isError=False (un échec d'upstream arrivait comme un succès) et le `_meta`
    d'un résultat disparaissait. structuredContent reste filtré, comme
    l'outputSchema dans tools/list."""
    up = mcp_proxy.HttpUpstream("https://example.test/mcp")
    session = MagicMock()
    block = types.TextContent(type="text", text="boom")
    upstream_result = types.CallToolResult(
        content=[block],
        isError=True,
        structuredContent={"result": "boom"},
        **{"_meta": {"miaou/web": {"title": "T"}}},
    )
    session.call_tool = AsyncMock(return_value=upstream_result)
    up._session = session

    relayed = await up.call_tool("echo", {})
    assert relayed.is_error is True
    assert relayed.meta == {"miaou/web": {"title": "T"}}
    assert relayed.structured_content is None
    wire = relayed.model_dump_json(by_alias=True, exclude_none=True)
    assert '"_meta":{"miaou/web":{"title":"T"}}' in wire


async def test_stdio_upstream_relays_meta():
    """Même relais sur StdioUpstream, qui a son propre call_tool."""
    up = StdioUpstream(command="does-not-matter", args=[])
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            content=[types.TextContent(type="text", text="x")],
            **{"_meta": {"k": 1}},
        )
    )
    up._session = session
    relayed = await up.call_tool("t", {})
    assert relayed.meta == {"k": 1}
    assert relayed.is_error is False


async def test_proxy_passes_call_tool_result_through_with_meta():
    """Bout en bout dans le handler du proxy : le `_meta` rendu par un
    upstream arrive dans le ServerResult émis, sur la CHAÎNE JSON (un test sur
    l'objet passerait aussi sur une clé mal sérialisée)."""
    mock_upstream = MagicMock()
    mock_upstream.list_tools = AsyncMock(
        return_value=[types.Tool(name="fetch_url", description="", inputSchema={"type": "object"})]
    )
    mock_upstream.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            content=[types.TextContent(type="text", text="page")],
            **{"_meta": {"miaou/web": {"site_name": "S"}}},
        )
    )
    server = build_proxy_server({"web": mock_upstream}, {})
    await list_tools(server)
    # Relu côté client après un vrai passage JSON-RPC : un `_meta` mal aliasé
    # aurait été jeté à la relecture (la 2.x ignore les champs inconnus).
    result = await call_tool(server, "web__fetch_url")
    wire = result.model_dump_json(by_alias=True, exclude_none=True)
    assert '"_meta":{"miaou/web":{"site_name":"S"}}' in wire
    assert result.is_error is False


def test_http_upstream_client_trusts_env():
    """Le contrat --proxy/--noproxy vaut pour un upstream HTTP UNIQUEMENT parce
    que son client garde trust_env=True (défaut httpx2) : il lit alors
    os.environ, que main() a déjà modifié avant build_upstreams().

    Porte sur le client que HttpUpstream construit RÉELLEMENT. Avant le SDK
    2.x, c'était le SDK qui le construisait, et ce test visait le sien
    (`create_mcp_http_client`) — un test resté vert sur un client que plus
    personne n'emploie ne prouverait rien.
    """
    client = mcp_proxy.HttpUpstream("https://example.test/mcp")._build_http_client()
    assert client.trust_env is True


def test_noproxy_overrides_reach_http_upstream_via_process_env(monkeypatch):
    """--noproxy efface les variables du process, donc le client d'un
    HttpUpstream ne monte plus de proxy. Vérifié sur l'EFFET (un transport de
    proxy monté ou non), pas sur l'attribut trust_env : avec l'environnement
    d'origine, le même client en monte un."""
    monkeypatch.setenv("http_proxy", "http://from-env:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://from-env:3128")
    upstream = mcp_proxy.HttpUpstream("https://example.test/mcp")

    # Témoin : l'environnement d'origine fait bien monter un proxy.
    assert upstream._build_http_client()._mounts

    overrides = compute_proxy_env_overrides(proxy=None, noproxy=True)
    apply_proxy_env_overrides_to_process(overrides)

    for key in mcp_proxy._PROXY_ENV_KEYS:
        assert key not in os.environ
    assert not upstream._build_http_client()._mounts


@pytest.mark.parametrize("variable", ["ALL_PROXY", "all_proxy"])
def test_noproxy_also_clears_all_proxy_for_the_http_upstream(monkeypatch, variable):
    """httpx2 (trust_env) lit ALL_PROXY comme http_proxy ; urllib l'ignore.
    Mesuré le 2026-10-17 : sans cette clé, --noproxy laissait un proxy monté."""
    for key in mcp_proxy._PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(variable, "http://from-env:3128")
    upstream = mcp_proxy.HttpUpstream("https://example.test/mcp")
    assert upstream._build_http_client()._mounts  # témoin

    apply_proxy_env_overrides_to_process(compute_proxy_env_overrides(proxy=None, noproxy=True))

    assert variable not in os.environ
    assert not upstream._build_http_client()._mounts


# ---------------------------------------------------------------------------
# Magasin de confiance système — le chemin qui a motivé le besoin (AC interne)
# ---------------------------------------------------------------------------

def test_main_enables_system_trust_store_before_building_upstreams(tmp_path, monkeypatch):
    """`main()` doit activer le magasin système AVANT build_upstreams.

    C'est ici que se joue le cas réel : un upstream `http` en HTTPS dont le
    certificat est signé par une AC d'entreprise interne. L'ordre compte —
    build_upstreams importe les modules de serveurs, et un contexte SSL déjà
    construit garderait la classe stdlib d'origine, donc ignorerait le magasin
    système. Un test qui vérifierait seulement « le helper est appelé » laisserait
    passer un appel placé trop tard."""
    cfg = tmp_path / "config.json"
    cfg.write_text('{"port": 8765, "mcpServers": {}}')

    order = []
    monkeypatch.setattr(
        mcp_proxy.entry, "enable_system_trust_store", lambda: order.append("trust")
    )
    # `build_upstreams` est appelé par `prepare_config` (lot AV), qui le lit
    # dans SON module : c'est là qu'il se patche.
    real_build = mcp_proxy.configwatch.build_upstreams
    monkeypatch.setattr(
        mcp_proxy.configwatch,
        "build_upstreams",
        lambda *a, **kw: (order.append("upstreams"), real_build(*a, **kw))[1],
    )
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--config", str(cfg)])

    monkeypatch.setattr(mcp_proxy.entry, "serve_http", lambda *a, **kw: order.append("serve"))
    mcp_proxy.main()

    assert order == ["trust", "upstreams", "serve"]


def test_http_upstream_client_checks_the_system_trust_store():
    """Le client d'un upstream `http` doit vérifier les certificats contre le
    magasin de confiance du SYSTÈME — c'est le cas qui a motivé truststore (AC
    d'entreprise interne, `CERTIFICATE_VERIFY_FAILED` alors que le navigateur
    accepte).

    Depuis le SDK 2.x, c'est httpx2 qui le fait de lui-même
    (`truststore.SSLContext` par défaut), sans dépendre de l'injection de
    `enable_system_trust_store()` — qui reste utile pour urllib (serveurs). Le
    test porte sur le client que HttpUpstream construit RÉELLEMENT ; il visait
    avant la migration celui que construisait le SDK, que plus personne n'emploie.
    """
    import os as _os

    if _os.environ.get("SSL_CERT_FILE") or _os.environ.get("SSL_CERT_DIR"):
        pytest.skip("SSL_CERT_FILE/SSL_CERT_DIR posés : httpx2 les préfère, à dessein")
    client = mcp_proxy.HttpUpstream("https://example.test/mcp")._build_http_client()
    ctx = client._transport._pool._ssl_context
    assert type(ctx).__module__.startswith("truststore"), type(ctx)


# ---------------------------------------------------------------------------
# instructions — consigne de portée serveur (InitializeResult.instructions)
# ---------------------------------------------------------------------------

class _InstructedUpstream(InProcessUpstream):
    """Upstream inprocess qui publie des instructions.

    Aucun serveur du dépôt n'en déclare aujourd'hui : le lot livre le tuyau,
    pas le contenu. Ce double fournit donc la seule source d'instructions des
    tests, sans figer un texte dans un serveur réel."""

    def __init__(self, text: str | None, module: str = "mcp_bench") -> None:
        super().__init__(module)
        self._text = text

    async def start(self) -> None:
        await super().start()
        self.instructions = self._text


def test_upstream_instructions_default_none():
    """Avant start(), aucun upstream n'a été interrogé : la valeur est None."""
    assert InProcessUpstream("mcp_bench").instructions is None
    assert StdioUpstream("cmd", []).instructions is None


@pytest.mark.asyncio
async def test_bench_instructions_survive_aggregation():
    """`mcp_bench` publie une consigne durable ; elle doit rester exploitable
    une fois agrégée, c'est-à-dire lue et rattachée au bon serveur.

    Le texte se NOMME (« les outils `bench` », « sa skill MCP `bench` ») au lieu de
    se désigner (« ce serveur ») : agrégé, il vit sous un titre de section parmi
    N, où un déictique n'a plus d'antécédent stable. `bench` reste un segment
    littéral du nom d'outil en accès direct comme derrière le double préfixe
    côté MIAOU (`miaou-proxy__bench__echo`).

    Le marqueur « non contractuel » a migré dans la skill `bench` (cf.
    test_bench.py) : l'instruction ne fait plus que renvoyer à la skill, par son
    nom, jamais par une URI qu'un préfixe d'upstream rendrait fausse."""
    up = InProcessUpstream("mcp_bench")
    await up.start()
    text = mcp_proxy.aggregate_instructions({"bench": up})

    assert "## bench" in text
    section = text.split("## bench", 1)[1]
    assert "les outils `bench`" in section
    # « skill MCP », « par son URI » : un nom nu ressemble à un slug de skill
    # locale du client, et le modèle part la chercher là.
    assert "lire sa skill MCP `bench`, par son URI" in section
    assert "skill://" not in up.instructions
    # Aucun déictique non résolu : « ce serveur » redeviendrait ambigu ici.
    assert "ce serveur" not in section


@pytest.mark.asyncio
async def test_inprocess_upstream_captures_instructions():
    """Chemin inprocess : pas d'initialize, les instructions se lisent sur le
    MCPServer importé."""
    up = InProcessUpstream("mcp_bench")
    await up.start()
    import mcp_bench

    assert up.instructions == mcp_bench.mcp.instructions


def test_aggregate_instructions_none_when_no_upstream_declares():
    """Aucune instruction déclarée → None, donc InitializeResult inchangé par
    rapport à avant le lot.

    Upstreams muets choisis explicitement (`_InstructedUpstream(None)`) plutôt
    qu'un serveur réel : `mcp_bench` en publie désormais, et un serveur qui se
    met à parler ne doit pas transformer ce test en tautologie silencieuse."""
    ups = {"a": _InstructedUpstream(None), "b": _InstructedUpstream(None)}
    assert mcp_proxy.aggregate_instructions(ups) is None


def test_aggregate_instructions_ignores_blank():
    """Une chaîne vide ou blanche ne vaut pas une consigne : pas de section
    vide, et pas de préambule annonçant des sections inexistantes."""
    ups = {"a": _InstructedUpstream(""), "b": _InstructedUpstream("   \n  ")}
    for up in ups.values():
        up.instructions = up._text
    assert mcp_proxy.aggregate_instructions(ups) is None


def test_aggregate_instructions_sections_titled_by_tool_prefix():
    """Le titre de section est le préfixe d'outil : c'est ce qui rend la portée
    d'une consigne déductible sans convention supplémentaire."""
    ups = {
        "bench": _InstructedUpstream("Lire la skill `bench-usage`."),
        "quiet": _InstructedUpstream(None),
        "docs": _InstructedUpstream("Passer par `list` avant `read`."),
    }
    for up in ups.values():
        up.instructions = up._text
    text = mcp_proxy.aggregate_instructions(ups)

    assert text.startswith(mcp_proxy._INSTRUCTIONS_PREAMBLE)
    assert "## bench" in text
    assert "## docs" in text
    # Un upstream sans instructions n'a pas de section : un titre nu
    # laisserait croire à une consigne perdue.
    assert "## quiet" not in text
    assert "Lire la skill `bench-usage`." in text
    assert "Passer par `list` avant `read`." in text
    # Ordre de la table de routage, pas alphabétique.
    assert text.index("## bench") < text.index("## docs")


def test_aggregate_instructions_preamble_states_unprefixed_tool_form():
    """Le préambule énonce `<serveur>__<outil>`, littéralement vraie en accès
    direct. Un client qui re-préfixe (MIAOU : `miaou-proxy__bench__echo`) doit
    réécrire cette phrase — le proxy ignore le slug sous lequel il est publié,
    et le mettre en config dupliquerait une donnée qui vit chez le client."""
    assert "`<serveur>__<outil>`" in mcp_proxy._INSTRUCTIONS_PREAMBLE


def test_aggregate_instructions_publishes_unauthorized_upstream():
    """Un upstream non autorisé garde sa section : c'est de la documentation,
    pas une capability. `initialize` ne se rejoue pas après une autorisation
    obtenue en cours de route — une section omise manquerait définitivement."""
    up = _InstructedUpstream("Consigne d'un upstream pas encore autorisé.")
    up.instructions = up._text
    # Non démarré, donc non vivant : l'état d'autorisation ne doit pas peser.
    text = mcp_proxy.aggregate_instructions({"jira": up})
    assert "## jira" in text
    assert "Consigne d'un upstream pas encore autorisé." in text


def test_aggregate_instructions_appends_config_instructions():
    """La consigne de la config suit celle de l'upstream, dans SA section — et
    ne la remplace pas."""
    up = _InstructedUpstream("Consigne du serveur.")
    up.instructions = up._text
    up.config_instructions = "  Consigne de l'opérateur.\n"
    text = mcp_proxy.aggregate_instructions({"bench": up})
    assert text.endswith("## bench\n\nConsigne du serveur.\n\nConsigne de l'opérateur.")


def test_aggregate_instructions_config_instructions_alone_opens_a_section():
    """Un upstream muet reçoit une section pour la seule consigne de la config ;
    une consigne blanche n'en ouvre pas."""
    ups = {"quiet": _InstructedUpstream(None), "blank": _InstructedUpstream(None)}
    ups["quiet"].config_instructions = "Consigne de l'opérateur."
    ups["blank"].config_instructions = "  \n "
    text = mcp_proxy.aggregate_instructions(ups)
    assert text.endswith("## quiet\n\nConsigne de l'opérateur.")
    assert "## blank" not in text


def test_aggregate_instructions_config_instructions_precede_skills_block():
    """Le bloc généré des skills TERMINE la section : la consigne de la config
    s'insère avant lui, après le texte de l'upstream."""
    up = _InstructedUpstream("Consigne du serveur.")
    up.instructions = up._text
    up.config_instructions = "Consigne de l'opérateur."
    text = mcp_proxy.aggregate_instructions({"bench": up}, {"bench": "BLOC SKILLS"})
    assert text.endswith(
        "## bench\n\nConsigne du serveur.\n\nConsigne de l'opérateur.\n\nBLOC SKILLS"
    )


def test_aggregate_instructions_config_instructions_keep_skill_uris():
    """Écrite par l'opérateur du proxy, la consigne de la config vise déjà
    l'espace de noms publié : ses URI `skill://` ne sont pas re-préfixées,
    même pour un upstream dont les skills sont relayées."""

    class _Relaying(_InstructedUpstream):
        serves_skills = True

    up = _Relaying("Lire skill://usage/SKILL.md.")
    up.instructions = up._text
    up.config_instructions = "Lire aussi skill://remote/usage/SKILL.md."
    text = mcp_proxy.aggregate_instructions({"remote": up})
    assert "Lire skill://remote/usage/SKILL.md." in text
    assert "Lire aussi skill://remote/usage/SKILL.md." in text


@pytest.mark.asyncio
async def test_lifespan_publishes_instructions_after_start():
    """La construction du Server précède start() : les instructions y seraient
    vides. Le lifespan les écrit après, et le SDK relit l'attribut à chaque
    create_initialization_options() — donc tout initialize client les voit."""
    upstreams = {
        "bench": _InstructedUpstream("Lire la skill `bench-usage`."),
        "quiet": _InstructedUpstream(None),
    }
    server = build_proxy_server(upstreams, {})
    # À la construction : rien, précisément le piège que l'écriture différée évite.
    assert server.instructions is None

    app = build_app(server, upstreams)
    async with _run_lifespan(app):
        assert server.instructions is not None
        assert "## bench" in server.instructions
        assert "Lire la skill `bench-usage`." in server.instructions
        # Ce que verra le client, via le même chemin que le SDK.
        opts = server.create_initialization_options()
        assert opts.instructions == server.instructions


@pytest.mark.asyncio
async def test_lifespan_publishes_config_instructions():
    """Chemin complet depuis la config : la consigne de l'entrée arrive dans
    l'InitializeResult, après celle que l'upstream publie lui-même."""
    upstreams = build_upstreams({
        "port": 8765,
        "mcpServers": {
            "bench": {"type": "inprocess", "module": "mcp_bench", "instructions": "Consigne de l'opérateur."},
        },
    })
    server = build_proxy_server(upstreams, {})
    app = build_app(server, upstreams)
    async with _run_lifespan(app):
        import mcp_bench

        text = server.create_initialization_options().instructions
        section = text.split("## bench\n\n", 1)[1]
        own = mcp_bench.mcp.instructions.strip()
        assert section.startswith(own)
        assert section.index(own) < section.index("Consigne de l'opérateur.")


@pytest.mark.asyncio
async def test_lifespan_leaves_instructions_none_without_declarations():
    """Non-régression : sans upstream déclarant d'instructions, le champ reste
    None et l'InitializeResult est celui d'avant le lot, à l'octet près.

    Monté sur un upstream muet explicite, et non sur un serveur réel : la
    garantie porte sur le proxy (« rien à agréger → rien à publier »), pas sur
    le silence d'un serveur donné, qui peut cesser à tout moment — c'est
    précisément ce qui est arrivé à `mcp_bench`, deux fois : instructions,
    puis skill (dont le bloc généré remplirait le champ). D'où le module de
    fixture, construit sans `skills_dir`."""
    upstreams = {"quiet": _InstructedUpstream(None, module="tests.skills_fixture_server")}
    server = build_proxy_server(upstreams, {})
    app = build_app(server, upstreams)
    async with _run_lifespan(app):
        assert server.instructions is None
        assert server.create_initialization_options().instructions is None


# ---------------------------------------------------------------------------
# Redémarrage sur place (RESTART_SIGNAL)
# ---------------------------------------------------------------------------

class FakeUvicorn:
    """uvicorn.Server qui, en guise de service, s'envoie `signum` (None : rien)
    puis attend qu'on lui demande de s'arrêter, comme la boucle du vrai. Sert
    aussi le mode dev-auth : `serve()` ne s'envoie le signal que pour le
    serveur du proxy (le premier construit), l'AS se contente d'attendre."""

    signum: int | None = None
    started_ok = True
    instances: list["FakeUvicorn"] = []

    def __init__(self, config):
        self.config = config
        self.should_exit = False
        self.started = False
        FakeUvicorn.instances.append(self)

    def run(self):
        self.started = self.started_ok
        if self.signum is not None:
            os.kill(os.getpid(), self.signum)
        while not self.should_exit and self.signum is not None:
            pass

    async def serve(self):
        import asyncio

        if self is FakeUvicorn.instances[0] and self.signum is not None:
            os.kill(os.getpid(), self.signum)
        while not self.should_exit:
            await asyncio.sleep(0.01)


@pytest.fixture
def uvicorn_double(monkeypatch):
    import signal

    import uvicorn

    restart_signal = mcp_proxy.entry.RESTART_SIGNAL
    previous = restart_signal and signal.getsignal(restart_signal)
    monkeypatch.setattr(FakeUvicorn, "instances", [])
    monkeypatch.setattr(uvicorn, "Server", FakeUvicorn)
    execs = []
    monkeypatch.setattr(
        mcp_proxy.entry.os, "execv", lambda path, argv: execs.append((path, list(argv)))
    )
    monkeypatch.setattr(sys, "orig_argv", ["python", "/venv/bin/mcp_proxy", "--port", "8765"])
    # Suite lancée elle-même sous supervise.sh : les tests hors supervision
    # n'en héritent pas.
    monkeypatch.delenv("MIAOU_PROXY_SUPERVISED", raising=False)
    monkeypatch.delenv(mcp_proxy.entry.RESTART_BY_EXIT_ENV, raising=False)
    yield execs
    if restart_signal is not None:
        signal.signal(restart_signal, previous)


needs_restart_signal = pytest.mark.skipif(
    mcp_proxy.entry.RESTART_SIGNAL is None, reason="pas de SIGUSR1 (Windows)"
)


@needs_restart_signal
def test_restart_signal_reexecs_the_same_command_line(uvicorn_double, monkeypatch):
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert uvicorn_double == [
        (sys.executable, ["python", "/venv/bin/mcp_proxy", "--port", "8765"])
    ]
    assert FakeUvicorn.instances[0].config.timeout_graceful_shutdown == (
        mcp_proxy.entry.SHUTDOWN_GRACE_S
    )


def test_plain_shutdown_does_not_restart(uvicorn_double):
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert uvicorn_double == []


def test_ctrl_c_exits_quietly_like_uvicorn_run(uvicorn_double, monkeypatch):
    """`Server.run` relève le SIGINT capturé une fois l'arrêt fini ; comme
    `uvicorn.run`, serve_http doit l'avaler plutôt que laisser une trace."""

    def interrupted(self):
        self.started = True
        raise KeyboardInterrupt

    monkeypatch.setattr(FakeUvicorn, "run", interrupted)
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert uvicorn_double == []


def test_failed_startup_exits_like_uvicorn_run(uvicorn_double, monkeypatch):
    """`uvicorn.run` sort en 3 si le serveur n'a pas démarré (port pris) ;
    `Server.run` non — serve_http doit le reprendre, sinon un démarrage raté
    sortirait en 0."""
    monkeypatch.setattr(FakeUvicorn, "started_ok", False)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert exc.value.code == 3
    assert uvicorn_double == []


@needs_restart_signal
def test_restart_signal_also_restarts_with_dev_auth(uvicorn_double, monkeypatch, capsys):
    """Mode --with-dev-auth : le signal arrête le proxy, l'AS suit, puis exec ;
    la clé de l'AS étant régénérée, le journal dit que les jetons sont perdus."""
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    mcp_proxy.entry.run_with_dev_auth(
        object(), "127.0.0.1", 8765, 8787, "http://127.0.0.1:8787"
    )
    assert len(uvicorn_double) == 1
    assert all(s.should_exit for s in FakeUvicorn.instances)
    assert "jetons déjà émis sont invalides" in capsys.readouterr().err


def _supervised(monkeypatch, restart_by_exit=True):
    monkeypatch.setenv("MIAOU_PROXY_SUPERVISED", "1")
    if restart_by_exit:
        monkeypatch.setenv(mcp_proxy.entry.RESTART_BY_EXIT_ENV, "1")


@needs_restart_signal
def test_restart_signal_exits_with_43_under_supervision(uvicorn_double, monkeypatch):
    """Sous superviseur, le signal fait sortir au lieu de l'exec : la
    relance repasse par `uv run` et par la fonction de lancement."""
    _supervised(monkeypatch)
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert exc.value.code == mcp_proxy.entry.RESTART_EXIT_CODE == 43
    assert uvicorn_double == []


@needs_restart_signal
def test_restart_signal_still_reexecs_under_an_older_supervisor(uvicorn_double, monkeypatch):
    """Un supervise.sh d'avant le code 43, encore en mémoire après une mise à
    jour, ne pose que MIAOU_PROXY_SUPERVISED : sortir en 43 l'arrêterait pour
    de bon, le proxy s'exec donc comme hors supervision."""
    _supervised(monkeypatch, restart_by_exit=False)
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert len(uvicorn_double) == 1


@needs_restart_signal
def test_restart_by_exit_alone_is_not_supervision(uvicorn_double, monkeypatch):
    monkeypatch.setenv(mcp_proxy.entry.RESTART_BY_EXIT_ENV, "1")
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert len(uvicorn_double) == 1


@needs_restart_signal
def test_restart_signal_exits_with_43_with_dev_auth(uvicorn_double, monkeypatch):
    _supervised(monkeypatch)
    monkeypatch.setattr(FakeUvicorn, "signum", mcp_proxy.entry.RESTART_SIGNAL)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.run_with_dev_auth(
            object(), "127.0.0.1", 8765, 8787, "http://127.0.0.1:8787"
        )
    assert exc.value.code == 43
    assert all(s.should_exit for s in FakeUvicorn.instances)
    assert uvicorn_double == []


def test_no_restart_signal_serves_without_handler(uvicorn_double, monkeypatch):
    """Windows n'a pas de SIGUSR1 : RESTART_SIGNAL vaut None, le proxy doit
    démarrer quand même, sans poser de gestionnaire ni redémarrer."""
    import signal

    handlers = []
    monkeypatch.setattr(mcp_proxy.entry, "RESTART_SIGNAL", None)
    monkeypatch.setattr(signal, "signal", lambda *a: handlers.append(a))
    mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765)
    assert handlers == []
    assert uvicorn_double == []


def _exit_requested_while_serving(monkeypatch, exit_request, *, signum=None):
    """La demande de sortie arrive PENDANT le service, comme depuis le
    handler de `miaou/update/apply` : le double l'appelle depuis `run`."""
    real_run = FakeUvicorn.run

    def run(self):
        exit_request()
        if signum is not None:
            os.kill(os.getpid(), signum)
        self.started = True
        assert self.should_exit
        real_run(self)

    monkeypatch.setattr(FakeUvicorn, "run", run)


def test_update_exit_leaves_with_its_own_code(uvicorn_double, monkeypatch):
    exit_request = mcp_proxy.entry.ExitRequest()
    _exit_requested_while_serving(monkeypatch, exit_request)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765, exit_request=exit_request)
    assert exc.value.code == mcp_proxy.entry.UPDATE_EXIT_CODE == 42
    assert uvicorn_double == []


@needs_restart_signal
@pytest.mark.parametrize("supervised", [False, True])
def test_update_exit_wins_over_the_restart_signal(uvicorn_double, monkeypatch, supervised):
    """Les deux demandes posées : la sortie l'emporte, parce que seule la
    relance par `uv run` installe les dépendances d'une mise à jour — et,
    sous superviseur, parce que seul 42 arme l'indication de retour arrière."""
    if supervised:
        _supervised(monkeypatch)
    exit_request = mcp_proxy.entry.ExitRequest()
    _exit_requested_while_serving(
        monkeypatch, exit_request, signum=mcp_proxy.entry.RESTART_SIGNAL
    )
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765, exit_request=exit_request)
    assert exc.value.code == 42
    assert uvicorn_double == []


def test_restart_exit_leaves_with_43_and_its_own_journal(uvicorn_double, monkeypatch, capsys):
    """`miaou/lifecycle/restart` (lot AV) : même arrêt que la mise à jour,
    son propre code, son propre journal, jamais l'exec."""
    exit_request = mcp_proxy.entry.ExitRequest()
    _exit_requested_while_serving(
        monkeypatch, lambda: exit_request(mcp_proxy.entry.RESTART_EXIT_CODE)
    )
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.serve_http(object(), "127.0.0.1", 8765, exit_request=exit_request)
    assert exc.value.code == 43
    err = capsys.readouterr().err
    assert "sortie en 43 : redémarrage demandé par un client" in err
    assert "mise à jour" not in err
    assert uvicorn_double == []


def test_first_exit_request_fixes_the_code():
    exit_request = mcp_proxy.entry.ExitRequest()
    exit_request(mcp_proxy.entry.UPDATE_EXIT_CODE)
    exit_request(mcp_proxy.entry.RESTART_EXIT_CODE)
    assert exit_request.code == 42 and exit_request.pending


def test_restart_exit_with_dev_auth_says_tokens_are_lost(uvicorn_double, monkeypatch, capsys):
    exit_request = mcp_proxy.entry.ExitRequest()

    async def serve(self):
        import asyncio

        if self is FakeUvicorn.instances[0]:
            exit_request(mcp_proxy.entry.RESTART_EXIT_CODE)
        while not self.should_exit:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(FakeUvicorn, "serve", serve)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.run_with_dev_auth(
            object(), "127.0.0.1", 8765, 8787, "http://127.0.0.1:8787",
            exit_request=exit_request,
        )
    assert exc.value.code == 43
    assert "les jetons déjà émis sont invalides" in capsys.readouterr().err


def test_exit_request_before_bind_still_stops():
    exit_request = mcp_proxy.entry.ExitRequest()
    exit_request()
    server = FakeUvicorn(None)
    exit_request.bind(server)
    assert server.should_exit


def test_untouched_exit_request_changes_nothing(uvicorn_double):
    mcp_proxy.entry.serve_http(
        object(), "127.0.0.1", 8765, exit_request=mcp_proxy.entry.ExitRequest()
    )
    assert uvicorn_double == []


def test_update_exit_with_dev_auth(uvicorn_double, monkeypatch):
    exit_request = mcp_proxy.entry.ExitRequest()

    async def serve(self):
        import asyncio

        if self is FakeUvicorn.instances[0]:
            exit_request()
        while not self.should_exit:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(FakeUvicorn, "serve", serve)
    with pytest.raises(SystemExit) as exc:
        mcp_proxy.entry.run_with_dev_auth(
            object(), "127.0.0.1", 8765, 8787, "http://127.0.0.1:8787",
            exit_request=exit_request,
        )
    assert exc.value.code == 42
    assert all(s.should_exit for s in FakeUvicorn.instances)
    assert uvicorn_double == []


def test_dev_auth_plain_shutdown_does_not_restart(uvicorn_double, monkeypatch):
    async def stop_at_once(self):
        self.should_exit = True

    monkeypatch.setattr(FakeUvicorn, "serve", stop_at_once)
    mcp_proxy.entry.run_with_dev_auth(
        object(), "127.0.0.1", 8765, 8787, "http://127.0.0.1:8787"
    )
    assert uvicorn_double == []


# ---------------------------------------------------------------------------
# Lot de relecture L6 : upstreams, catalogue, arrêt, call_timeout, noms
# ---------------------------------------------------------------------------


def _tool(name: str, schema: dict | None = None) -> "types.Tool":
    return types.Tool(name=name, description="", inputSchema=schema or {"type": "object"})


@pytest.mark.parametrize(
    "name",
    ["a/b", "", "a__b", "a b", "trailing_", "dot.ted", "accentué"],
)
def test_build_upstreams_rejects_a_name_the_routing_cannot_carry(name):
    """Le nom préfixe les outils (`<nom>__<outil>`, coupé au premier `__`) et
    ouvre les URI de skills (`skill://<nom>/…`, coupé au premier `/`) : un nom
    qui contient l'un des séparateurs route mal, en silence."""
    cfg = {"port": 8765, "mcpServers": {name: {"command": "uv"}}}
    with pytest.raises(ValueError, match="nom d'upstream"):
        build_upstreams(cfg)


def test_build_upstreams_accepts_usual_names_and_ignores_disabled_ones():
    cfg = {
        "port": 8765,
        "mcpServers": {
            "bench": {"command": "uv"},
            "my-server_2": {"command": "uv"},
            "_example/with slash": {"disabled": True, "command": "uv"},
        },
    }
    assert set(build_upstreams(cfg)) == {"bench", "my-server_2"}


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "uv", "call_timeout": 12},
        {"command": "uv", "call_timeout": 0.5},
        {"type": "http", "url": "http://x/mcp", "call_timeout": 90},
    ],
)
def test_build_upstreams_call_timeout_is_carried(entry):
    [upstream] = build_upstreams({"port": 8765, "mcpServers": {"x": entry}}).values()
    assert upstream.call_timeout == entry["call_timeout"]


def test_call_timeout_defaults_to_300_seconds_for_stdio_and_http():
    cfg = {
        "port": 8765,
        "mcpServers": {"s": {"command": "uv"}, "h": {"type": "http", "url": "http://x/mcp"}},
    }
    upstreams = build_upstreams(cfg)
    assert upstreams["s"].call_timeout == 300
    assert upstreams["h"].call_timeout == 300


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "uv", "call_timeout": 0},
        {"command": "uv", "call_timeout": -3},
        {"command": "uv", "call_timeout": "60"},
        {"command": "uv", "call_timeout": True},
        {"command": "uv", "call_timeout": None},
        {"command": "uv", "call_timeout": float("nan")},
        {"command": "uv", "call_timeout": float("inf")},
        {"type": "http", "url": "http://x/mcp", "call_timeout": 0},
        {"type": "inprocess", "module": "mcp_bench", "call_timeout": 5},
    ],
)
def test_build_upstreams_rejects_an_invalid_call_timeout(entry):
    with pytest.raises(ValueError, match="'call_timeout'"):
        build_upstreams({"port": 8765, "mcpServers": {"x": entry}})


def test_stdio_timeout_is_carried_and_defaults_to_20_seconds():
    cfg = {
        "port": 8765,
        "mcpServers": {"slow": {"command": "uv", "timeout": 60}, "plain": {"command": "uv"}},
    }
    upstreams = build_upstreams(cfg)
    assert upstreams["slow"]._timeout == 60
    assert upstreams["plain"]._timeout == 20
    # La borne d'une requête de skills vise un subprocess déjà démarré.
    assert upstreams["slow"]._skills_timeout() == upstreams["plain"]._skills_timeout()


@pytest.mark.parametrize(
    "value", [0, -3, "60", True, None, float("nan"), float("inf")]
)
def test_build_upstreams_rejects_an_invalid_stdio_timeout(value):
    entry = {"command": "uv", "timeout": value}
    with pytest.raises(ValueError, match="'timeout'"):
        build_upstreams({"port": 8765, "mcpServers": {"x": entry}})


async def _hanging_server(timeout, in_flight):
    import asyncio

    upstream = MagicMock()
    upstream.call_timeout = timeout
    upstream.list_tools = AsyncMock(return_value=[_tool("slow")])

    async def never(name, arguments):
        await asyncio.sleep(3600)

    upstream.call_tool = never
    server = build_proxy_server({"hang": upstream}, {}, in_flight=in_flight)
    await list_tools(server)
    return server


async def test_a_call_past_call_timeout_is_a_clear_tool_error_and_frees_in_flight():
    from mcp_proxy.server import InFlight

    in_flight = InFlight()
    server = await _hanging_server(0.2, in_flight)
    result = await call_tool(server, "hang__slow", {})
    assert result.is_error is True
    text = result.content[0].text
    assert "'hang'" in text and "slow" in text and "0.2" in text
    assert in_flight.count == 0


async def test_call_without_a_bound_is_left_alone():
    """Un upstream sans `call_timeout` (inprocess) n'est pas borné par le proxy."""
    import asyncio

    upstream = MagicMock()
    upstream.call_timeout = None
    upstream.list_tools = AsyncMock(return_value=[_tool("ok")])

    async def slowish(name, arguments):
        await asyncio.sleep(0.2)
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])

    upstream.call_tool = slowish
    server = build_proxy_server({"u": upstream}, {})
    await list_tools(server)
    result = await call_tool(server, "u__ok", {})
    assert result.content[0].text == "done"


async def test_exception_with_an_empty_message_is_still_readable():
    upstream = MagicMock()
    upstream.call_timeout = None
    upstream.list_tools = AsyncMock(return_value=[_tool("t")])
    upstream.call_tool = AsyncMock(side_effect=TimeoutError())
    server = build_proxy_server({"u": upstream}, {})
    await list_tools(server)
    result = await call_tool(server, "u__t", {})
    assert result.is_error is True
    assert result.content[0].text == "TimeoutError"


# --- Catalogue en cache : schéma inattendu, écriture atomique -------------------


@pytest.mark.parametrize(
    "entry",
    [
        {"tools": None, "known_at": 1.0},
        {"tools": 3, "known_at": 1.0},
        {"tools": "abc", "known_at": 1.0},
        {"tools": [], "known_at": "x"},
        {"tools": [], "known_at": [1]},
        {"tools": [], "known_at": True},
    ],
)
def test_recall_tolerates_an_entry_of_another_schema(tmp_path, entry):
    import json

    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"u": entry}))
    tools, known_at = ToolCatalogCache(path).recall("u")
    assert tools == []
    assert known_at is None


def test_recall_keeps_the_good_part_of_a_partly_valid_entry(tmp_path):
    import json

    path = tmp_path / "cache.json"
    path.write_text(
        json.dumps({"u": {"known_at": 5, "tools": [{"name": "ok"}, "junk", {"nope": 1}]}})
    )
    tools, known_at = ToolCatalogCache(path).recall("u")
    assert [t.name for t in tools] == ["ok"]
    assert known_at == 5


def test_cache_write_is_atomic_when_the_replace_fails(tmp_path, monkeypatch, capsys):
    import json

    path = tmp_path / "cache.json"
    cache = ToolCatalogCache(path)
    cache.remember("a", [_tool("one")])
    before = path.read_text()

    def broken_replace(src, dst):
        raise OSError("disque plein")

    monkeypatch.setattr(mcp_proxy.server.os, "replace", broken_replace)
    cache.remember("b", [_tool("two")])
    assert path.read_text() == before
    assert list(json.loads(before)) == ["a"]
    assert [p.name for p in tmp_path.iterdir()] == ["cache.json"]
    assert "Cache d'outils non écrit" in capsys.readouterr().err


def test_cache_write_leaves_no_partial_file_behind(tmp_path):
    path = tmp_path / "cache.json"
    cache = ToolCatalogCache(path)
    cache.remember("a", [_tool("one")])
    cache.remember("b", [_tool("two")])
    assert [p.name for p in tmp_path.iterdir()] == ["cache.json"]


def test_cache_is_not_rewritten_when_nothing_changed(tmp_path, monkeypatch):
    cache = ToolCatalogCache(tmp_path / "cache.json")
    cache.remember_instructions("u", "consigne")
    calls = []
    real = mcp_proxy.server.os.replace
    monkeypatch.setattr(
        mcp_proxy.server.os, "replace", lambda s, d: (calls.append(d), real(s, d))[1]
    )
    cache.remember_instructions("u", "consigne")
    assert calls == []
    cache.remember_instructions("u", "autre")
    assert len(calls) == 1


def test_an_unreadable_cache_is_kept_aside_not_silently_overwritten(tmp_path, capsys):
    """Un fichier illisible n'est pas réécrit par-dessus : sa copie est gardée
    à côté, et la perte des autres entrées est dite dans le journal."""
    path = tmp_path / "cache.json"
    path.write_text('{"a": {"known_at": 1, "tools": [')  # tronqué
    ToolCatalogCache(path).remember("c", [_tool("t")])
    assert (tmp_path / "cache.json.corrupt").read_text() == '{"a": {"known_at": 1, "tools": ['
    assert "illisible" in capsys.readouterr().err


async def test_a_hostile_nested_schema_does_not_take_down_tools_list():
    deep: dict = {"type": "string"}
    for _ in range(1500):
        deep = {"type": "object", "properties": {"x": deep}}
    hostile = MagicMock()
    hostile.call_timeout = None
    hostile.list_tools = AsyncMock(return_value=[_tool("evil", deep)])
    fine = MagicMock()
    fine.call_timeout = None
    fine.list_tools = AsyncMock(return_value=[_tool("ok")])
    server = build_proxy_server({"hostile": hostile, "fine": fine}, {})
    names = [t.name for t in (await list_tools(server)).tools]
    assert "fine__ok" in names
    assert "hostile__evil" not in names


# --- Lifespan : démarrage interrompu, erreurs d'arrêt ---------------------------------


class _Recording(InProcessUpstream):
    def __init__(self) -> None:
        super().__init__("mcp_bench")
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True
        await super().stop()


class _HangingStart(InProcessUpstream):
    def __init__(self) -> None:
        super().__init__("mcp_bench")
        self.reached = None

    async def start(self) -> None:
        import anyio

        self.reached.set()
        await anyio.sleep_forever()


async def test_cancelled_startup_still_stops_the_upstreams_already_started():
    import anyio

    first = _Recording()
    hanging = _HangingStart()
    hanging.reached = anyio.Event()
    upstreams = {"first": first, "hang": hanging}
    app = build_app(build_proxy_server(upstreams, {}), upstreams)

    async def receive():
        return {"type": "lifespan.startup"} if not sent else await anyio.sleep_forever()

    sent: list = []

    async def send(message):
        sent.append(message)

    async with anyio.create_task_group() as tg:
        tg.start_soon(lambda: app({"type": "lifespan"}, receive, send))
        with anyio.fail_after(10):
            await hanging.reached.wait()
        tg.cancel_scope.cancel()
    assert first.stopped is True


async def test_a_failing_stop_is_logged_not_swallowed(capsys):
    class _BadStop(_Recording):
        async def stop(self) -> None:
            raise RuntimeError("zombie récalcitrant")

    good = _Recording()
    upstreams = {"bad": _BadStop(), "good": good}
    app = build_app(build_proxy_server(upstreams, {}), upstreams)
    async with _run_lifespan(app):
        pass
    import anyio

    await anyio.sleep(0.2)
    err = capsys.readouterr().err
    assert "'bad'" in err and "zombie récalcitrant" in err
    assert good.stopped is True


@pytest.mark.parametrize("name, module", [("duckduckgo", "mcp_ddg"), ("brave", "mcp_brave")])
def test_a_leftover_patch_of_a_removed_server_says_what_to_do(name, module):
    """mcp_ddg et mcp_brave supprimés : un config.json qui patchait leur entrée de
    config.defaults.json (clef d'API, `disabled: false`) n'en garde qu'un reste sans
    `type` ni `command`. Le message nomme la cause au lieu de « stdio sans command »."""
    cfg = {"mcpServers": {name: {"disabled": False, "config": {"api_key": "k"}}}}
    with pytest.raises(ValueError, match=f"{module} a été supprimé") as exc:
        mcp_proxy.build_upstreams(cfg)
    assert f"Retirer mcpServers.{name}" in str(exc.value)


# --- Q7 : plantage d'un outil inprocess -------------------------------------


@pytest.fixture
def crashing_upstream(monkeypatch):
    """Upstream inprocess dont un outil plante et l'autre refuse volontairement."""
    import types as pytypes

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_proxy.upstream import InProcessUpstream

    server = MCPServer("q7")

    @server.tool()
    async def boom() -> str:
        raise RuntimeError("cause-témoin /chemin/secret")

    @server.tool()
    async def refuse() -> str:
        raise ToolError("refus-volontaire")

    module = pytypes.ModuleType("mcp_fake_crashing")
    module.mcp = server
    monkeypatch.setitem(sys.modules, "mcp_fake_crashing", module)
    return InProcessUpstream("mcp_fake_crashing")


async def test_inprocess_crash_logs_its_cause_and_tells_the_model_nothing_of_it(crashing_upstream, capsys):
    from mcp_proxy.server import build_proxy_server

    await crashing_upstream.start()
    server = build_proxy_server({"w": crashing_upstream}, {})
    result = await call_tool(server, "w__boom", {})
    text = result.content[0].text
    assert result.is_error is True
    assert "w__boom" in text and "journal du proxy" in text
    assert "cause-témoin" not in text and "RuntimeError" not in text
    err = capsys.readouterr().err
    assert "ERROR:" in err and "w__boom" in err and "'w'" in err
    assert "Traceback (most recent call last):" in err
    assert "RuntimeError: cause-témoin /chemin/secret" in err
    # La trace porte la frame de l'outil, pas seulement le message.
    assert "in boom" in err


async def test_inprocess_deliberate_tool_error_passes_intact_and_logs_nothing(crashing_upstream, capsys):
    from mcp_proxy.server import build_proxy_server

    await crashing_upstream.start()
    server = build_proxy_server({"w": crashing_upstream}, {})
    capsys.readouterr()
    result = await call_tool(server, "w__refuse", {})
    assert result.is_error is True
    assert result.content[0].text == "Error executing tool refuse: refus-volontaire"
    assert capsys.readouterr().err == ""


def test_error_uses_the_uvicorn_format_red_on_a_tty(capsys, monkeypatch):
    from mcp_proxy import logging as proxy_logging

    proxy_logging._error("panne\nTraceback")
    assert capsys.readouterr().err == "ERROR:    panne\nTraceback\n"
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    proxy_logging._error("panne")
    assert capsys.readouterr().err == "\033[31mERROR\033[0m:    panne\n"


# --- Console sans PYTHONUTF8 : le proxy ne meurt pas sur un `→` ------------------------


def test_help_survives_a_cp1252_output():
    """Le vrai `main()` : `--help` cite un `→` (chaîne de config par défaut)."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env.update(PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
    done = subprocess.run(
        [sys.executable, "-m", "mcp_proxy", "--help"],
        cwd=Path(__file__).parent.parent, env=env, capture_output=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert b"config.defaults.jsonc" in done.stdout
