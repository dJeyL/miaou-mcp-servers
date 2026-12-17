"""Journal du proxy : couleurs, $NO_COLOR, horodatage, et les écrivains
(proxy, uvicorn, bibliothèques, `--debug-auth`) qui suivent les mêmes règles."""

import json
import logging
import re
import sys

import pytest

from mcp_proxy import configwatch as cw  # pose servers/ dans sys.path
from mcp_proxy import entry
from mcp_proxy import logging as plog
from mcp_proxy.pairing import Pairing, show_code

import mcp_base  # noqa: E402

DATE = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}"


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(plog, "_timestamps", False)
    monkeypatch.setattr(mcp_base, "_log_sink", mcp_base._print_log)


def _tty(monkeypatch, stream="stderr", value=True):
    monkeypatch.setattr(getattr(sys, stream), "isatty", lambda: value, raising=False)


def _access():
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5", "POST", "/mcp", "1.1", 200), None,
    )


def _general(message="démarré"):
    return logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, message, (), None)


def _uvicorn_formatter(name):
    config = plog.uvicorn_log_config()["formatters"][name]
    return config.pop("()")(**config)


# --- Couleurs -----------------------------------------------------------------


@pytest.mark.parametrize("tty, no_color, coloured", [
    (True, None, True), (True, "", True), (True, "1", False), (False, None, False),
])
def test_every_writer_follows_the_same_colour_rule(monkeypatch, capsys, tty, no_color, coloured):
    for stream in ("stdout", "stderr"):
        _tty(monkeypatch, stream, tty)
    if no_color is not None:
        monkeypatch.setenv("NO_COLOR", no_color)
    plog._log("info")
    lines = [
        capsys.readouterr().err,
        _uvicorn_formatter("default").format(_general()),
        _uvicorn_formatter("access").format(_access()),
        plog.DebugFormatter().format(_general()),
    ]
    assert [("\033" in line) for line in lines] == [coloured] * 4


def test_access_colours_are_judged_on_stdout(monkeypatch):
    """L'accès sort sur stdout : `mcp_proxy > acces.log` le laisse sans échappement."""
    _tty(monkeypatch, "stdout", False)
    _tty(monkeypatch, "stderr", True)
    assert "\033" not in _uvicorn_formatter("access").format(_access())
    assert "\033" in _uvicorn_formatter("default").format(_general())


def test_access_line_dims_the_client_and_leaves_the_record_alone(monkeypatch):
    _tty(monkeypatch, "stdout")
    record = _access()
    line = _uvicorn_formatter("access").format(record)
    assert "\033[2m127.0.0.1:5\033[0m - " in line
    assert record.args[0] == "127.0.0.1:5"


def test_plain_lines_are_those_of_uvicorn(monkeypatch):
    for stream in ("stdout", "stderr"):
        _tty(monkeypatch, stream, False)
    assert _uvicorn_formatter("default").format(_general()) == "INFO:     démarré"
    assert (_uvicorn_formatter("access").format(_access())
            == 'INFO:     127.0.0.1:5 - "POST /mcp HTTP/1.1" 200 OK')
    assert plog.DebugFormatter().format(_general()) == "DEBUG:    uvicorn.error démarré"


def test_pairing_code_stands_out_on_a_tty_only(monkeypatch, capsys):
    pairing = Pairing(None)
    code = show_code(pairing.code)
    _tty(monkeypatch)
    pairing.announce()
    assert f"code \033[1;7m {code} \033[0m — à saisir" in capsys.readouterr().err
    _tty(monkeypatch, value=False)
    pairing.announce()
    assert f"code {code} — à saisir" in capsys.readouterr().err


# --- Horodatage ---------------------------------------------------------------


def test_timestamps_reach_every_writer_even_built_before(monkeypatch, capsys):
    """`--debug-auth` pose son formateur avant la lecture de la config."""
    for stream in ("stdout", "stderr"):
        _tty(monkeypatch, stream, False)
    built = [(_uvicorn_formatter("default"), _general()),
             (_uvicorn_formatter("access"), _access()),
             (plog.DebugFormatter(), _general())]
    plog.set_timestamps(True)
    plog._warn("attention")
    assert re.fullmatch(DATE + r" WARNING:  attention\n", capsys.readouterr().err)
    for formatter, record in built:
        assert re.match(DATE + r" (INFO|DEBUG):", formatter.format(record))


def test_timestamp_is_the_one_of_the_logging_module(monkeypatch):
    _tty(monkeypatch, "stderr", False)
    plog.set_timestamps(True)
    record = _general()
    reference = logging.Formatter("%(asctime)s").format(record)
    assert _uvicorn_formatter("default").format(record).startswith(reference[:-3])


def test_timestamp_is_dimmed_on_a_tty(monkeypatch, capsys):
    _tty(monkeypatch)
    plog.set_timestamps(True)
    plog._log("info")
    assert re.match(r"\033\[2m" + DATE + r"\033\[0m \033\[32mINFO", capsys.readouterr().err)


def test_uvicorn_accepts_the_log_config():
    import uvicorn

    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {n: (logging.getLogger(n).handlers[:], logging.getLogger(n).level,
                 logging.getLogger(n).propagate) for n in names}
    try:
        uvicorn.Config(lambda: None, log_config=plog.uvicorn_log_config())
        handler, = logging.getLogger("uvicorn.access").handlers
        assert isinstance(handler.formatter, plog.ProxyAccessFormatter)
    finally:
        for name, (handlers, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers, logger.propagate = handlers, propagate
            logger.setLevel(level)


def test_library_lines_survive_the_sdk_handler(monkeypatch, capsys):
    """Le constructeur de `MCPServer` pose un handler au message nu sur une
    racine qui n'en a pas : le nôtre, posé avant, reste seul."""
    from mcp.server.mcpserver import MCPServer

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    _tty(monkeypatch, value=False)
    plog.log_libraries()
    MCPServer("x")
    logging.getLogger("bibliotheque").info("prête")
    assert capsys.readouterr().err == "INFO:     prête\n"


# --- Clef et option -----------------------------------------------------------


@pytest.mark.parametrize("cfg, cli, expected", [
    ({}, None, False), ({"log_timestamps": None}, None, False),
    ({"log_timestamps": True}, None, True), ({"log_timestamps": False}, None, False),
    ({"log_timestamps": True}, False, False), ({}, True, True),
])
def test_resolve_log_timestamps(cfg, cli, expected):
    assert cw.resolve_log_timestamps(cfg, cli) is expected


def _run_main(tmp_path, monkeypatch, capsys, cfg, *argv):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"port": 8765, "mcpServers": {}, **cfg}), encoding="utf-8")
    monkeypatch.setattr(entry, "enable_system_trust_store", lambda: None)
    monkeypatch.setattr(entry, "serve_http", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--config", str(path), *argv])
    entry.main()
    return capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("cfg, argv, stamped", [
    ({}, [], False),
    ({"log_timestamps": True}, [], True),
    ({}, ["--log-timestamps"], True),
    ({"log_timestamps": True}, ["--no-log-timestamps"], False),
])
def test_main_stamps_every_line_or_none(tmp_path, monkeypatch, capsys, cfg, argv, stamped):
    lines = _run_main(tmp_path, monkeypatch, capsys, cfg, *argv)
    assert any("miaou-proxy →" in line for line in lines)
    assert {bool(re.match(DATE, line)) for line in lines} == {stamped}


def test_unset_variable_is_a_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MIAOU_TEST_ABSENTE", raising=False)
    lines = _run_main(tmp_path, monkeypatch, capsys, {"x": "${MIAOU_TEST_ABSENTE}"})
    assert any(line.startswith("WARNING:  ${MIAOU_TEST_ABSENTE} non définie") for line in lines)


# --- Lignes des serveurs --------------------------------------------------------


def test_server_lines_are_bare_alone_and_levelled_behind_the_proxy(tmp_path, monkeypatch, capsys):
    mcp_base.server_log("miaou-x : prêt", "WARNING")
    assert capsys.readouterr().err == "miaou-x : prêt\n"
    _run_main(tmp_path, monkeypatch, capsys, {})
    mcp_base.server_log("miaou-x : prêt", "WARNING")
    assert capsys.readouterr().err == "WARNING:  miaou-x : prêt\n"
