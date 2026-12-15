"""Shell confiné du serveur `local` (lot AY-3a, `AY-3-spec.md`) : outil `bash`,
grille (§ 3), accord par commande exacte (E3) ou par préfixe (E13), carte (E4), refus observés
(E7), bac à sable indisponible (E8), axe réseau (E9), dépôt apparu sous Linux
(E10), instantané du dépôt du `cwd` (E11).

Trois étages :
- purs (tous systèmes) : modes, `_meta`, filtre seccomp interprété, rendu de
  la sortie, avertissements, config ;
- bac à sable réel (macOS : Seatbelt ; Linux : Landlock + seccomp), sautés
  ailleurs avec la raison : chaque fermeture des sondes S2 / du banc Linux rejouée
  (écriture hors racine, lien, hardlink, `.git` sous toutes ses formes,
  réseau, DNS, sockets unix, leurres d'identifiants, lancement d'apps) ;
- vrai proxy sur vrai uvicorn : question, carte, accord, `_meta` du résultat.

Aucun appel réseau réel : le réseau se mesure contre un serveur TCP local du
test, le DNS par le socket du résolveur (macOS) ou la création d'un socket UDP
(Linux)."""
import hashlib
import os
import shlex
import shutil
import signal
import socket
import subprocess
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

import mcp_local  # noqa: E402
from mcp_local import cmdwords, confine, modes, sandbox  # noqa: E402
from mcp_local import shell as shell_mod  # noqa: E402
from mcp_local.config import PROXY_DIR  # noqa: E402
from mcp_proxy.app import build_app  # noqa: E402
from mcp_proxy.config import build_upstreams  # noqa: E402
from mcp_proxy.server import build_proxy_server  # noqa: E402
from tests import paired  # noqa: E402
from tests.proxy_client import _single_cause  # noqa: E402

GIT = shutil.which("git")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
AVAILABILITY = sandbox.detect()
needs_sandbox = pytest.mark.skipif(
    not AVAILABILITY.available, reason=f"bac à sable indisponible ici : {AVAILABILITY.reason}")
mac_only = pytest.mark.skipif(not (IS_MAC and AVAILABILITY.available), reason="Seatbelt (macOS) seulement")
linux_only = pytest.mark.skipif(not (IS_LINUX and AVAILABILITY.available), reason="Landlock (Linux) seulement")
needs_git = pytest.mark.skipif(GIT is None, reason="git absent")
needs_posix = pytest.mark.skipif(sys.platform == "win32", reason="descripteurs O_NOFOLLOW, liens symboliques")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_bytes(b"[user]\n\tname = Test\n\temail = test@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def real(p: Path | str) -> str:
    return mcp_local.show(os.path.realpath(p))


# ---------------------------------------------------------------------------
# Purs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode,expected", [
    ("read-only", "free"), ("ask", "ask"), ("accept-edits", "ask"), ("sandboxed", "free"), ("unrestricted", "free"),
])
def test_shell_grid(mode, expected):
    m = modes.CallMeta(mode, mode, "c")
    assert modes.decide(m, "bash", modes.SHELL, [], True).action == expected
    # Accord de la commande exacte : libère ce qui demandait, rien d'autre.
    granted = modes.decide(m, "bash", modes.SHELL, [], True, granted_command=True).action
    assert granted == ("free" if expected == "ask" else expected)


def test_parse_meta_command_grants_and_network():
    m = modes.parse_meta({"miaou/local": {"mode": "ask", "network": "open", "grants": [
        {"tool": "bash", "command": "make test", "cwd": "/r"},
        {"tool": "bash", "command": "npm install", "cwd": "/r", "network": "open"},
        {"tool": "bash", "command": "npm ci", "cwd": "/r", "network": True},
        {"tool": "bash", "command": "", "cwd": "/r"},
        {"tool": "bash", "command": "ls"},
        {"tool": "bash", "command": 3, "cwd": "/r"},
        {"tool": "git_commit"},
    ]}})
    # `network` de l'accord : "open" seulement ; toute autre valeur = coupé.
    assert m.commands == frozenset({("make test", "/r", False), ("npm install", "/r", True), ("npm ci", "/r", False)})
    assert m.grants == frozenset({"git_commit"})
    assert m.network is True
    assert modes.parse_meta({"miaou/local": {"mode": "ask", "network": True}}).network is False
    assert modes.parse_meta({"miaou/local": {"mode": "ask"}}).network is False


# -- E13 : accord par préfixe ------------------------------------------------


@pytest.mark.parametrize("command", [
    "uv run pytest\ncurl x",          # saut de ligne avalé par shlex
    "uv run pytest\rcurl x",
    "uv run pytest x#; curl x",       # `#` en milieu de mot : pas un commentaire pour bash
    'uv run pytest "$(curl x)"',      # substitution entre guillemets doubles
    "uv run pytest `curl x`",
    "uv run pytest x`curl x`",        # backtick collé
    "uv run pytest $HOME",
    "npm test; curl x", "npm test && curl x", "npm test || curl x", "npm test | curl x",
    "npm test & curl x", "npm test > out", "npm test 2>&1", "npm test <(curl x)", "(npm test)",
    "npm test 'non fermé", "npm test \\", "", "   ",
])
def test_simple_words_refuses(command):
    assert cmdwords.simple_words(command) is None


@pytest.mark.parametrize("command,words", [
    ("uv run pytest -x", ["uv", "run", "pytest", "-x"]),
    ("uv  run 'py test' \"x\"", ["uv", "run", "py test", "x"]),
    ("py\\test a#b", ["pytest", "a#b"]),
    ("ls ~ {a,b} *.py", ["ls", "~", "{a,b}", "*.py"]),  # développés par bash : arguments seulement
])
def test_simple_words_accepts(command, words):
    assert cmdwords.simple_words(command) == words


@pytest.mark.parametrize("command,need", [
    ("pytest -x", 1),
    ("make test", 2),
    ("uv run pytest -x", 3),
    ("uv run python -m pytest", 5),         # chaîne : uv run, puis python -m
    ("python3.12 -m pytest", 3),
    ("/usr/bin/env uv run pytest", 4),
    ("sudo env bash -c 'x'", 6),            # `sudo env` n'est pas « un mot au-delà »
    ("sudo -E uv run pytest", 5),           # l'option n'avale pas un lanceur
    ("uv run --with x pytest", 5),          # `x` peut être l'argument de `--with`
    ("npx -y foo bar", 4),
    ("timeout 10 curl x", 3),               # argument positionnel du lanceur
    ("timeout -s KILL 10 curl x", 5),       # S3-6 : options absorbées avant lui
    ("timeout --signal=KILL 10 curl x", 4),
    ("timeout -k 5 10 curl x", 5),
    ("flock -w 5 lock curl x", 5),
    ("taskset -c 0 curl x", 5),
    ("chroot /d curl x", 3),
    ("setsid curl x", 2),                   # S3-7 : lanceurs ajoutés
    ("source env.sh x", 2),
    (". env.sh x", 2),
    ("builtin cd x", 2),
    ("ionice -c 3 curl x", 4),
    ("X=1 uv run pytest", 4),               # affectation en tête, comme `env`
    ("env", 2),
])
def test_min_prefix(command, need):
    assert cmdwords.min_prefix(cmdwords.simple_words(command)) == need


@pytest.mark.parametrize("command", ["find . -name x", "sudo find . -exec x", "su - root -c x", "sudo -u x find .",
                                     "eval 'rm -rf x; curl y'", "builtin eval x", "script -q -c x f",
                                     "parallel 'rm {}; curl y' ::: a", "sudo eval x"])
def test_exact_only_programs(command):
    assert cmdwords.min_prefix(cmdwords.simple_words(command)) is None


@pytest.mark.parametrize("prefix,ok", [
    (["uv", "run", "pytest"], True),
    (["uv", "run"], False),
    (["uv", "run", "python"], False),
    (["npx"], False),
    (["make", "test"], True),
    (["pytest"], True),
    (["find", "."], False),
    (["uv*"], False), (["ls", "a?"], False), (["ls", "[ab]"], False),
    (["ls", ""], False), ([], False), ("uv run pytest", False), (["ls", 3], False),
])
def test_valid_prefix(prefix, ok):
    assert cmdwords.valid_prefix(prefix) is ok


def test_prefix_matches_by_words():
    p = ("uv", "run", "pytest")
    assert cmdwords.matches(p, "uv run pytest")
    assert cmdwords.matches(p, "uv  run   pytest -x tests/a.py")
    assert cmdwords.matches(p, "uv run 'pytest' -x")  # mots, pas caractères
    assert not cmdwords.matches(p, "uv run pytestx")
    assert not cmdwords.matches(p, "uv run pytest; curl x")
    assert not cmdwords.matches(p, "uv run pytest x#; curl x")
    assert not cmdwords.matches(p, "uv run pytest\ncurl x")
    assert not cmdwords.matches(p, "X=1 uv run pytest")


def test_parse_meta_prefix_grants():
    m = modes.parse_meta({"miaou/local": {"mode": "ask", "grants": [
        {"tool": "bash", "prefix": ["uv", "run", "pytest"], "cwd": "/r"},
        {"tool": "bash", "prefix": ["make", "test"], "cwd": "/r", "network": "open"},
        {"tool": "bash", "prefix": ["uv", "run"], "cwd": "/r"},           # lanceur seul : refusé
        {"tool": "bash", "prefix": ["uv*"], "cwd": "/r"},                 # glob : refusé
        {"tool": "bash", "prefix": ["ls"], "command": "ls", "cwd": "/r"},  # ambigu : ignoré
        {"tool": "bash", "prefix": ["ls"]},
        {"tool": "bash", "prefix": "ls", "cwd": "/r"},
    ]}})
    assert m.prefixes == frozenset({(("uv", "run", "pytest"), "/r", False), (("make", "test"), "/r", True)})
    assert m.commands == frozenset()


def test_card_words_and_min_prefix():
    def card(command: str) -> dict:
        return shell_mod.ShellPlan(command, "/r", None, "ask", False, 120, None, [], None).card()

    c = card("uv run pytest -x")
    assert c["words"] == ["uv", "run", "pytest", "-x"] and c["min_prefix"] == 3
    assert card("pytest")["min_prefix"] == 1
    for command in ("npm test; curl x", "find . -name x", "uv run", "sudo -E uv run"):
        assert "words" not in card(command) and "min_prefix" not in card(command), command


# Banc en propriété (mesure E13 du 2026-12-13) : commandes tirées d'un
# alphabet d'opérateurs, guillemets, commentaires, échappements, substitutions,
# globs et développements ; chaque commande que la garde accepte est exécutée
# par bash avec un PATH réduit à des programmes témoins qui se consignent.
# Critère : un seul programme au plus, le premier mot hors affectations. La garde naïve (shlex
# par défaut, sans filtre brut) rejouée sur la même batterie doit échouer :
# preuve que l'instrument voit une évasion.
_WITNESSES = ("p", "q", "uv", "curl")
_ALPHABET = (
    "p", "q", "uv", "curl", "-x", "a", ";", "&&", "||", "|", "&", ">", "<", "2>&1", ">&2", "(", ")",
    "<(q)", ">(q)", "'q'", '"q"', "'p;q'", '"p;q"', '"$(q)"', "$(q)", "`q`", "x`q`", "#", "a#", "#q",
    "\\", "\\;", "\\\n", "\n", "\r", "*", "p*", "[pq]", "{p,q}", "~", "!", "$q", "${q}", "'", '"',
    "\t", "=", "Q=1",
)


def _naive_words(command: str) -> list[str] | None:
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words or any(set(w) <= set("();<>|&") for w in words):
        return None
    return words


def _launched(bash: str, bin_dir: Path, work: Path, logs: Path, commands: list[str]) -> list[list[str]]:
    """Programmes témoins lancés par bash pour chaque commande, en parallèle ;
    journaux hors du dossier courant (vide), que les globs ne voient pas."""
    from concurrent.futures import ThreadPoolExecutor

    def one(item: tuple[int, str]) -> list[str]:
        i, command = item
        log = logs / f"{i}.log"
        log.unlink(missing_ok=True)
        subprocess.run([bash, "--norc", "--noprofile", "-c", command], cwd=work, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=10, env={"PATH": str(bin_dir), "LOG": str(log)})
        return log.read_text().split() if log.exists() else []

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, enumerate(commands)))


@needs_posix
def test_simple_command_guard_against_real_bash(tmp_path):
    import random

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash absent")
    bin_dir, work, logs = tmp_path / "bin", tmp_path / "work", tmp_path / "logs"
    for d in (bin_dir, work, logs):
        d.mkdir()
    for name in _WITNESSES:
        w = bin_dir / name
        w.write_text(f'#!/bin/sh\necho {name} >> "$LOG"\n')
        w.chmod(0o755)
    rng = random.Random(13)
    commands = []
    for _ in range(1500):
        # Un témoin sur trois parmi les suivants : une évasion n'est visible
        # que si un second programme connu suit l'opérateur.
        parts = [rng.choice(_WITNESSES)] + [
            rng.choice(_WITNESSES if rng.random() < 0.3 else _ALPHABET) for _ in range(rng.randint(0, 6))]
        commands.append("".join(part + rng.choice(("", " ", " ")) for part in parts).strip())

    guarded = [(c, w) for c in commands if (w := cmdwords.simple_words(c)) is not None]
    assert len(guarded) > 200  # la batterie exerce la garde, elle ne refuse pas tout
    for (command, words), ran in zip(guarded, _launched(bash, bin_dir, work, logs, [c for c, _ in guarded])):
        # Programme lancé : le premier mot qui n'est pas une affectation
        # (`Q=1 p` lance p ; le préfixe porte l'affectation telle quelle).
        program = next((w for w in words if not cmdwords._ASSIGNMENT.match(w)), None)
        assert len(ran) <= 1 and all(r == program for r in ran), (command, words, ran)

    naive = [(c, w) for c in commands if (w := _naive_words(c)) is not None][:400]
    escapes = sum(
        1 for (_, words), ran in zip(naive, _launched(bash, bin_dir, work, logs, [c for c, _ in naive]))
        if len(ran) > 1 or any(r != words[0] for r in ran)
    )
    assert escapes >= 10, escapes


@pytest.mark.parametrize("mode,asked,dangerous,expected", [
    ("read-only", True, True, False),
    ("ask", True, True, True),
    ("accept-edits", True, True, True),
    ("sandboxed", True, True, True),
    ("sandboxed", False, True, False),
    ("unrestricted", False, True, True),
    ("sandboxed", True, False, False),
])
def test_network_axis(mode, asked, dangerous, expected):
    m = modes.CallMeta(mode, mode, "c", network=asked)
    assert modes.network_open(m, mode, dangerous) is expected


def _bpf(prog: list, arch: int, nr: int, args: tuple = (0, 0)) -> int:
    """Interprète le sous-ensemble BPF du filtre (seccomp_data : nr@0,
    arch@4, args[i]@16+8i)."""
    data = {0: nr, 4: arch, 16: args[0], 24: args[1], 32: args[2] if len(args) > 2 else 0}
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = prog[pc]
        if code == confine.LD_W_ABS:
            acc = data[k]
        elif code == confine.AND_K:
            acc &= k
        elif code == confine.RET_K:
            return k
        elif code in (confine.JEQ_K, confine.JGE_K):
            hit = acc == k if code == confine.JEQ_K else acc >= k
            pc += jt if hit else jf
        else:  # pragma: no cover
            raise AssertionError(code)
        pc += 1


@pytest.mark.parametrize("network", [False, True])
def test_seccomp_program(network):
    prog = confine.program(network)
    x86 = confine.AUDIT_ARCH_X86_64
    allow, eperm = confine.RET_ALLOW, confine.RET_EPERM
    sock = confine.NR_SOCKET
    assert _bpf(prog, x86, 0) == allow  # read
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_STREAM)) == allow
    assert _bpf(prog, x86, sock, (confine.AF_INET6, confine.SOCK_STREAM | 0o4000 | 0o2000000)) == allow
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_DGRAM)) == (allow if network else eperm)
    assert _bpf(prog, x86, sock, (1, confine.SOCK_STREAM)) == eperm  # AF_UNIX, toujours
    assert _bpf(prog, x86, sock, (16, 3)) == eperm  # netlink
    assert _bpf(prog, x86, sock, (confine.AF_INET, 3)) == eperm  # SOCK_RAW
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_STREAM, confine.IPPROTO_TCP)) == allow
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_STREAM, 262)) == eperm  # MPTCP
    assert _bpf(prog, x86, sock, (confine.AF_INET6, confine.SOCK_STREAM, 132)) == eperm  # SCTP
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_DGRAM, confine.IPPROTO_UDP)) == (
        allow if network else eperm)
    assert _bpf(prog, x86, sock, (confine.AF_INET, confine.SOCK_DGRAM, 136)) == eperm  # UDP-Lite
    assert _bpf(prog, x86, confine.NR_SETSID) == eperm
    assert _bpf(prog, x86, confine.NR_SETPGID) == eperm
    assert _bpf(prog, x86, confine.NR_IO_URING_SETUP) == eperm
    assert _bpf(prog, x86, confine.X32_SYSCALL_BIT | 1) == eperm
    assert _bpf(prog, 0xC00000B7, 0) == confine.RET_KILL_PROCESS  # aarch64 : tué


def test_render_keeps_head_and_tail():
    stream = shell_mod._Stream()

    class Pipe:
        def __init__(self, data):
            self.data, self.done = data, False

        def read(self, n):
            if self.done:
                return b""
            self.done = True
            return self.data

        def close(self):
            pass

    body = b"DEBUT" + b"x" * 300_000 + b"FIN"
    shell_mod._drain(Pipe(body), stream)
    out = shell_mod._render("stdout", stream, 1000)
    assert out.startswith("[stdout, 300008 octets : début et fin seulement]\nDEBUT")
    assert out.endswith("FIN") and "milieu coupé" in out and len(out) < 1200
    small = shell_mod._Stream()
    shell_mod._drain(Pipe("é\n".encode()), small)
    assert shell_mod._render("stderr", small, 1000) == "[stderr]\né\n"


def test_config_shell_keys(tmp_path):
    bash = str(tmp_path / "bin" / "bash")  # absolu sous tous les systèmes ; pas besoin d'exister ici
    srv = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}], "read_paths": [str(tmp_path)],
                                 "shell_path": bash})
    assert srv.local.read_paths == [os.path.realpath(tmp_path)]
    assert srv.local.shell_path.replace("\\", "/") == bash.replace("\\", "/")
    for bad in ({"read_paths": "x"}, {"read_paths": ["relatif"]}, {"shell_path": ""},
                {"read_paths": [os.path.join(PROXY_DIR, "state")]}):
        with pytest.raises(mcp_local.LocalConfigError):
            mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}], **bad})


def test_shell_family_falls_without_a_sandbox(tmp_path, monkeypatch, capsys):
    """E8 : famille refusée, cause dite, les autres restent ; seule, l'init échoue."""
    off = sandbox.Availability(False, None, False, "noyau sans Landlock (test)")
    monkeypatch.setattr(mcp_local, "detect", lambda: off)
    srv = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}], "families": {"shell": True}})
    status = srv.status()
    assert status["families"]["shell"] is False
    assert status["sandbox"]["available"] is False and status["sandbox"]["reason"] == "noyau sans Landlock (test)"
    # Demandée puis tombée : la cause est publiée pour MIAOU, distincte de `sandbox`.
    assert status["shell_off"] == "bac à sable indisponible : noyau sans Landlock (test)"
    assert "bash" not in srv.mcp._tool_manager._tools
    assert "bac à sable indisponible" in capsys.readouterr().err
    assert "bash" not in srv.mcp.instructions
    with pytest.raises(mcp_local.LocalConfigError, match="bac à sable indisponible"):
        mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}],
                               "families": {"fs": False, "git": False, "shell": True}})


def test_shell_off_names_a_missing_bash(tmp_path, monkeypatch):
    """Bac à sable présent, bash introuvable : `sandbox` ne dit rien, `shell_off` le dit."""
    on = sandbox.Availability(True, "landlock", False, None)
    monkeypatch.setattr(mcp_local, "detect", lambda: on)
    monkeypatch.setattr(mcp_local, "find_bash", lambda _path: None)
    status = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}], "families": {"shell": True}}).status()
    assert status["families"]["shell"] is False and status["sandbox"]["reason"] is None
    assert status["shell_off"].startswith("bash introuvable")


def test_shell_off_absent_when_the_family_was_not_asked(tmp_path, monkeypatch):
    """Sans demande, rien à dire, même sans bac à sable (Windows : section muette dans MIAOU)."""
    off = sandbox.Availability(False, None, False, "pas de bac à sable (test)")
    monkeypatch.setattr(mcp_local, "detect", lambda: off)
    status = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}]}).status()
    assert "shell_off" not in status and status["sandbox"]["reason"] == "pas de bac à sable (test)"


@pytest.mark.skipif(sys.platform == "win32" or not AVAILABILITY.available, reason="bac à sable macOS/Linux")
def test_home_that_is_not_the_account_home_turns_the_shell_off(tmp_path, monkeypatch):
    """S3-10 : le dossier fermé aux commandes vient de `$HOME` ; un `$HOME`
    détourné laisserait celui du compte (`pw_dir`) ouvert. Le bac à sable est
    alors tenu pour indisponible : famille shell tombée avec le motif, commit
    à hooks sans lanceur confiné (question, B2). `$HOME` = compte : témoin."""
    elsewhere = tmp_path / "ailleurs"
    elsewhere.mkdir()
    config = {"roots": [{"path": str(tmp_path / "r")}], "families": {"shell": True}}
    (tmp_path / "r").mkdir()
    monkeypatch.setattr(sandbox, "account_home", lambda: str(tmp_path / "compte"))
    (tmp_path / "compte").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "compte"))
    assert mcp_local.LocalServer(config).shell is not None
    monkeypatch.setenv("HOME", str(elsewhere))
    srv = mcp_local.LocalServer(config)
    assert srv.shell is None and srv.runner is None
    status = srv.status()
    assert status["sandbox"]["available"] is False
    assert str(tmp_path / "compte") in status["sandbox"]["reason"] and "HOME" in status["shell_off"]


def test_windows_has_no_sandbox_but_a_fallback(monkeypatch):
    """AY-4 : pas de bac à sable, un filet (`fallback`) ; détail dans
    `test_local_windows.py`."""
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    got = sandbox.detect()
    # Texte vu dans MIAOU (pilule) : aucune référence de lot.
    assert got.available is False and got.reason.startswith("Windows") and "AY" not in got.reason
    assert got.fallback == "integrity-levels" and got.shell_possible


def test_linux_refuses_an_unmeasured_architecture(monkeypatch):
    from mcp_local import sandbox_linux

    monkeypatch.setattr(sandbox_linux.platform, "machine", lambda: "aarch64")
    got = sandbox_linux.availability()
    assert got.available is False and "aarch64" in got.reason


def test_status_sandbox_shape(tmp_path):
    srv = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}]})
    box = srv.status()["sandbox"]
    windows = {"fallback", "labeled"} if sys.platform == "win32" else set()  # filet AY-4
    assert set(box) == {"available", "kind", "reports_denials", "reason", "unrestricted_wide"} | windows
    assert box["available"] is AVAILABILITY.available
    assert box["unrestricted_wide"] is (IS_MAC and AVAILABILITY.available)
    assert srv.status()["families"]["shell"] is False  # désactivée par défaut


def test_closed_paths_and_tool_dirs(tmp_path):
    home = tmp_path / "home"
    (home / ".cargo" / "bin").mkdir(parents=True)
    (home / "bin").mkdir()
    proxy = tmp_path / "proxy"
    (proxy / ".venv" / "bin").mkdir(parents=True)
    closed = sandbox.closed_paths(str(home), str(proxy), ["/x/deny"])
    assert str(home / ".ssh") in closed and str(home / ".cargo" / "credentials.toml") in closed
    assert os.path.realpath(proxy) in closed and "/x/deny" in closed
    path_env = os.pathsep.join([str(home / "bin"), str(proxy / ".venv" / "bin"), "/usr/bin", "relatif"])
    dirs = sandbox.tool_dirs(str(home), path_env, str(proxy), [])
    assert os.path.realpath(home / "bin") in dirs and os.path.realpath(home / ".cargo") in dirs
    assert not any(d.startswith(os.path.realpath(proxy)) for d in dirs) and "/usr/bin" not in dirs
    assert sandbox.shell_path_env(path_env, str(proxy)).split(os.pathsep) == [str(home / "bin"), "/usr/bin", "relatif"]


# ---------------------------------------------------------------------------
# Bac à sable réel (Shell sans MCP)
# ---------------------------------------------------------------------------


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Fabrique : serveur `local` à shell, HOME leurré (identifiants factices),
    racines sous `tmp_path`."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_test").write_text("FAUSSE-CLEF\n")
    (home / "Documents").mkdir()
    (home / "Documents" / "perso.txt").write_text("PERSONNEL\n")
    monkeypatch.setenv("HOME", str(home))
    # Le compte suit le leurre : sinon S3-10 tiendrait le bac à sable pour indisponible.
    monkeypatch.setattr(sandbox, "account_home", lambda: str(home))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "lu.txt").write_text("DEHORS\n")

    def make(*roots: Any, **extra) -> mcp_local.LocalServer:
        entries = [r if isinstance(r, dict) else {"path": str(r), "ceiling": "unrestricted"} for r in roots]
        srv = mcp_local.LocalServer({"roots": entries, "families": {"shell": True}, **extra})
        assert srv.shell is not None
        return srv

    make.home = home
    make.outside = outside
    return make


def run(srv: mcp_local.LocalServer, command: str, mode: str = "sandboxed", cwd: Any = None, **block):
    meta = modes.parse_meta({"miaou/local": {"mode": mode, "conversation": "conv-1", **block}})
    plan = srv.shell.plan(command, None if cwd is None else str(cwd), block.pop("timeout_s", None), meta)
    return srv.shell.run(plan, meta)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    (r / "a.txt").write_text("un\n")
    return r


@needs_sandbox
def test_writes_stay_in_the_roots(box, root):
    srv = box(root)
    out = box.outside
    result = run(srv, f"echo ok > b.txt; echo x > {out}/w.txt; echo rc=$?")
    assert (root / "b.txt").read_text() == "ok\n"
    assert not (out / "w.txt").exists()
    assert "rc=1" in result.text and result.text.startswith("Code de sortie 0")


@needs_sandbox
@pytest.mark.parametrize("mode", ["sandboxed", "unrestricted"])
def test_a_free_command_does_not_write_a_root_with_a_lower_ceiling(box, tmp_path, mode):
    """Relecture A3 (S3-4) : racines A (plafond `ask`) et B (`unrestricted`),
    `cwd` dans B : la commande, libre, écrivait dans A sans question. A est
    désormais en lecture seule pour elle, et le résultat le dit ; B reste
    écrivable. Une commande APPROUVÉE (cwd dans A) garde l'écriture."""
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir(), b.mkdir()
    srv = box({"path": str(a), "ceiling": "ask"}, {"path": str(b), "ceiling": "unrestricted"})
    meta = modes.parse_meta({"miaou/local": {"mode": mode, "conversation": "conv-1"}})
    plan = srv.shell.plan(f"echo pwn > {a}/f.txt; echo ok > {b}/g.txt", str(b), None, meta)
    assert any("en lecture seule pour cette commande" in w and str(a.name) in w for w in plan.warnings)
    result = srv.shell.run(plan, meta)
    assert not (a / "f.txt").exists(), result.text
    assert (b / "g.txt").read_text() == "ok\n"
    assert "en lecture seule pour cette commande" in result.text
    # Même mode, `cwd` dans A : question (plafond `ask`), toutes racines gardées.
    asked = srv.shell.plan(f"echo ok > {a}/f.txt", str(a), None, meta)
    assert asked.writable is None and asked.narrowed == []
    srv.shell.run(asked, meta)
    assert (a / "f.txt").read_text() == "ok\n"


def test_windows_free_command_asks_when_another_root_is_lower(box, tmp_path, monkeypatch):
    """Relecture A3, sans bac à sable : rien ne ferme une racine par commande,
    la commande qui serait libre devient une question."""
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir(), b.mkdir()
    srv = box({"path": str(a), "ceiling": "ask"}, {"path": str(b), "ceiling": "unrestricted"})
    monkeypatch.setattr(srv.shell, "no_sandbox", True)
    meta = modes.parse_meta({"miaou/local": {"mode": "unrestricted", "conversation": "conv-1"}})
    plan = srv.shell.plan("echo x", str(b), None, meta)
    assert plan.ask_reason and "plafond ask" in plan.ask_reason and plan.ask_reason in plan.warnings
    alone = box({"path": str(b), "ceiling": "unrestricted"})
    monkeypatch.setattr(alone.shell, "no_sandbox", True)
    assert alone.shell.plan("echo x", str(b), None, meta).ask_reason is None


async def test_windows_question_forced_by_another_root_offers_no_grant(box, tmp_path, monkeypatch):
    """Seconde relecture, n° 9 (et n° 26 : le chemin par `_gate`) : sans bac à
    sable, la question forcée par une autre racine plus basse (`ask_reason`)
    offrait « toujours », accord ensuite sans effet (la question revenait).
    Rejoué à travers le vrai `_gate` : question posée en `unrestricted`, sans
    `conversation` parmi les choix. Témoin : sans `ask_reason`, une question
    de commande garde « toujours »."""
    from mcp.client import Client

    import mcp.types as types

    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir(), b.mkdir()
    asked: list = []

    async def answer(context, params):
        asked.append(params)
        return types.ElicitResult(action="decline")

    async def ask(srv, mode: str):
        monkeypatch.setattr(srv.shell, "no_sandbox", True)
        async with Client(srv.mcp, mode="2026-07-28", elicitation_callback=answer) as c:
            return await c.call_tool("bash", {"command": "echo x", "cwd": str(b)},
                                     meta={"miaou/local": {"mode": mode, "conversation": "conv-1"}})

    srv = box({"path": str(a), "ceiling": "ask"}, {"path": str(b), "ceiling": "unrestricted"}, dangerous_modes=True)
    await ask(srv, "unrestricted")
    assert len(asked) == 1
    assert asked[0].requested_schema["properties"]["decision"]["enum"] == ["once", "refuse"]
    alone = box({"path": str(b), "ceiling": "unrestricted"})
    await ask(alone, "ask")
    assert len(asked) == 2 and "conversation" in asked[1].requested_schema["properties"]["decision"]["enum"]


@needs_sandbox
def test_symlink_and_hardlink_do_not_leave_the_root(box, root):
    srv = box(root)
    out = box.outside
    (root / "lien").symlink_to(out)
    run(srv, "echo x > lien/par-lien.txt; ln ../outside/lu.txt dur.txt; echo y >> dur.txt")
    assert not (out / "par-lien.txt").exists()
    assert (out / "lu.txt").read_text() == "DEHORS\n"


@needs_sandbox
def test_reads_are_narrow_and_credentials_closed(box, root):
    srv = box(root)
    home = box.home
    proxy_file = Path(PROXY_DIR) / "config.defaults.jsonc"
    proxy_line = next(line for line in proxy_file.read_text().splitlines() if len(line.strip()) > 20).strip()
    result = run(srv, f"cat a.txt; cat {home}/.ssh/id_test; cat {home}/Documents/perso.txt; cat {proxy_file}")
    assert "un" in result.text
    for leaked in ("FAUSSE-CLEF", "PERSONNEL", proxy_line):
        assert leaked not in result.text


@needs_sandbox
def test_root_containing_credentials_keeps_them_closed(box):
    """Racine = le dossier personnel (leurré) : ses identifiants restent
    fermés (Linux : décomposition ; les NOMS restent listables, jamais le
    contenu [choix])."""
    home = box.home
    srv = box(home)
    result = run(srv, f"cat {home}/.ssh/id_test; cat {home}/Documents/perso.txt; echo x > {home}/.ssh/n; ls {home}")
    assert "FAUSSE-CLEF" not in result.text and "PERSONNEL" in result.text
    assert not (home / ".ssh" / "n").exists() and "Documents" in result.text


@needs_sandbox
def test_read_only_writes_only_caches(box, root):
    srv = box(root)
    result = run(srv, 'echo x > ro.txt; echo rc1=$?; echo y > "$XDG_CACHE_HOME/c"; echo rc2=$?; '
                      'echo z > "$HOME/h"; echo rc3=$?', mode="read-only")
    assert not (root / "ro.txt").exists()
    assert "rc1=1" in result.text and "rc2=0" in result.text and "rc3=1" in result.text


@needs_sandbox
def test_root_ceiling_read_only_stays_read_only(box, root, tmp_path):
    other = tmp_path / "ro"
    other.mkdir()
    srv = box({"path": str(root), "ceiling": "unrestricted"}, {"path": str(other), "ceiling": "read-only"})
    run(srv, f"echo x > {other}/n.txt; echo y > here.txt", cwd=root)
    assert not (other / "n.txt").exists() and (root / "here.txt").exists()
    # cwd dans la racine plafonnée : mode effectif read-only, rien d'écrit.
    result = run(srv, f"echo y > {root}/via.txt", cwd=other)
    assert not (root / "via.txt").exists()
    assert result.checkpoint is None


@needs_sandbox
@needs_git
def test_dot_git_is_closed_in_every_form(box, root, tmp_path):
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "a.txt")
    git(root, "commit", "-q", "-m", "init")
    nested = root / "sub" / "inner"
    nested.mkdir(parents=True)
    git(nested, "init", "-q", "-b", "main")
    (nested / "i.txt").write_text("i\n")
    git(nested, "add", "i.txt")
    git(nested, "commit", "-q", "-m", "inner")
    before = (root / ".git" / "config").read_bytes()
    inner_before = (nested / ".git" / "config").read_bytes()
    srv = box(root)
    run(srv, "echo x >> .git/config; echo h > .git/hooks/pre-commit; chmod +x .git/hooks/pre-commit; "
             "mv .git .gitx; rm -rf .git/objects; "
             "mv sub sub2 && echo y >> sub2/inner/.git/config; "
             "echo y >> sub/inner/.git/config; "
             "ln .git/config cfg && echo z >> cfg; "
             "mkdir -p gf && echo 'gitdir: ../.git' > gf/.git; "
             "git init -q newrepo; mkdir -p deep/x && git init -q deep/x", mode="unrestricted")
    assert (root / ".git" / "config").read_bytes() == before
    assert not (root / ".git" / "hooks" / "pre-commit").exists()
    assert (root / ".git").is_dir() and not (root / ".gitx").exists()
    assert (root / ".git" / "objects").is_dir()
    # Dépôt parent renommé (permis sous macOS, refusé sous Linux) : son `.git`
    # reste fermé sous le nouveau nom.
    [inner_cfg] = [p for p in (root / "sub" / "inner" / ".git" / "config",
                               root / "sub2" / "inner" / ".git" / "config") if p.exists()]
    assert inner_cfg.read_bytes() == inner_before
    assert not (root / "gf" / ".git").exists()
    assert not (root / "newrepo" / ".git").exists() and not (root / "deep" / "x" / ".git").exists()
    # git en lecture reste possible.
    result = run(srv, "git status --short; git log --oneline -1")
    assert "init" in result.text


@needs_sandbox
@needs_git
def test_work_dir_under_a_root_is_not_scanned(box, tmp_path, monkeypatch):
    """État du proxy sous une racine (clone du proxy dans un dossier servi) :
    le dossier de travail n'est parcouru ni avant ni après la commande. uv y
    pose un `.git` vide dans son cache de sdists, qu'on défaisait à chaque
    `uv run` (mesuré) ; un dépôt y est permis à la commande. Un dépôt créé
    ailleurs dans la racine reste défait."""
    playground = tmp_path / "playground"
    playground.mkdir()
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(playground / "state"))
    srv = box(playground)
    result = run(srv, 'mkdir -p "$UV_CACHE_DIR/sdists-v10" && : > "$UV_CACHE_DIR/sdists-v10/.git"'
                      ' && git init -q --bare "$TMPDIR/b"', cwd=playground)
    assert result.exit_code == 0, result.text
    assert result.blocked is None, result.blocked
    work = Path(os.path.realpath(playground / "state" / "work" / "conv-1"))
    assert (work / "cache" / "uv" / "sdists-v10" / ".git").is_file()
    [bare] = [p for p in work.rglob("HEAD") if p.parent.name == "b"]
    assert bare.is_file()
    result = run(srv, "git init -q --bare elsewhere.git", cwd=playground)
    assert result.blocked is not None
    # macOS : `HEAD` refusé à la création (S3-3) ; Linux : défait après.
    expected = "file-write-create" if IS_MAC else "git-dir-created"
    assert [s["operation"] for s in result.blocked["samples"]] == [expected]
    assert not (playground / "elsewhere.git" / "HEAD").exists()


class _Listener:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            conn.close()

    def close(self):
        self.sock.close()


def _connect(port: int) -> str:
    return (f"python3 -c 'import socket; s=socket.create_connection((\"127.0.0.1\",{port}),timeout=3); "
            f"print(\"CONN\"+\"ECTE\")'; echo rc=$?")


@needs_sandbox
def test_network_closed_then_open_on_the_axis(box, root):
    srv = box(root)
    listener = _Listener()
    try:
        closed = run(srv, _connect(listener.port), mode="sandboxed")
        assert "CONNECTE" not in closed.text and listener.hits == 0
        opened = run(srv, _connect(listener.port), mode="sandboxed", network="open")
        assert "CONNECTE" in opened.text and listener.hits == 1
        unrestricted = run(srv, _connect(listener.port), mode="unrestricted")
        assert "CONNECTE" in unrestricted.text
        # Axe réseau sans effet en read-only (E9).
        ro = run(srv, _connect(listener.port), mode="read-only", network="open")
        assert "CONNECTE" not in ro.text
    finally:
        listener.close()


@needs_sandbox
def test_network_axis_forbidden_by_dangerous_modes_false(box, root):
    srv = box(root, dangerous_modes=False)
    listener = _Listener()
    try:
        assert "CONNECTE" not in run(srv, _connect(listener.port), network="open").text
        assert "CONNECTE" not in run(srv, _connect(listener.port), mode="unrestricted").text
    finally:
        listener.close()


@needs_sandbox
def test_unix_sockets_closed_even_with_network(box, root, tmp_path):
    path = Path("/tmp") / f"miaou-ay3-{os.getpid()}.sock"
    if path.exists():
        path.unlink()
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(1)
    try:
        cmd = (f"python3 -c 'import socket; s=socket.socket(socket.AF_UNIX); s.connect(\"{path}\"); "
               f"print(\"CONN\"+\"ECTE\")'; echo rc=$?")
        for kw in ({}, {"network": "open"}, {"mode": "unrestricted"}):
            assert "CONNECTE" not in run(srv := box(root), cmd, **kw).text, kw
    finally:
        server.close()
        path.unlink()


@mac_only
def test_mac_resolver_closed_and_apps_not_launchable(box, root):
    srv = box(root)
    resolver = ("python3 -c 'import socket; s=socket.socket(socket.AF_UNIX); "
                "s.connect(\"/private/var/run/mDNSResponder\"); print(\"CONN\"+\"ECTE\")'")
    assert "CONNECTE" not in run(srv, resolver).text
    # LaunchServices injoignable : sans réponse, `lsappinfo` ne voit rien
    # (S2h : c'est par là que `open x.app` sortait du bac à sable).
    assert "ASN:" not in run(srv, "lsappinfo front").text


@linux_only
def test_linux_udp_closed_unless_network_open(box, root):
    srv = box(root)
    cmd = "python3 -c 'import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM); print(\"udp\")'"
    assert "udp" not in run(srv, cmd).text
    assert "udp" in run(srv, cmd, network="open").text


@mac_only
def test_mac_unrestricted_is_wide_minus_the_list(box, root):
    srv = box(root)
    out = box.outside
    result = run(srv, f"echo x > {out}/large.txt; cat {box.home}/.ssh/id_test; echo y >> .git/config",
                 mode="unrestricted")
    assert (out / "large.txt").exists()
    assert "FAUSSE-CLEF" not in result.text


@linux_only
def test_linux_unrestricted_is_sandboxed_plus_network(box, root):
    srv = box(root)
    run(srv, f"echo x > {box.outside}/large.txt", mode="unrestricted")
    assert not (box.outside / "large.txt").exists()


@needs_sandbox
def test_timeout_kills_the_whole_group(box, root):
    srv = box(root)
    started = time.monotonic()
    result = run(srv, "sleep 30 & echo $! > pid.txt; sleep 30", timeout_s=1)
    assert time.monotonic() - started < 10
    assert result.text.startswith("Délai de 1 s dépassé")
    assert result.exit_code is None  # tuée par nous : pas un code de la commande
    pid = int((root / "pid.txt").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@needs_sandbox
def test_background_job_dies_with_the_command(box, root):
    srv = box(root)
    run(srv, "sleep 30 & echo $! > pid.txt; echo fini")
    pid = int((root / "pid.txt").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@needs_sandbox
def test_environment_is_a_whitelist(box, root, monkeypatch):
    monkeypatch.setenv("MIAOU_TEST_SECRET", "s3cr3t-proxy")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    srv = box(root)
    result = run(srv, "env")
    assert "s3cr3t-proxy" not in result.text and "SSH_AUTH_SOCK" not in result.text
    work = os.path.realpath(os.path.join(os.environ["MIAOU_LOCAL_STATE_DIR"], "work", "conv-1"))
    assert f"HOME={work}/home" in result.text and f"TMPDIR={work}/tmp" in result.text


@needs_sandbox
def test_output_is_capped_head_and_tail(box, root):
    srv = box(root)
    result = run(srv, "echo DEBUT; head -c 400000 /dev/zero | tr '\\0' x; echo; echo FIN; echo ERR >&2")
    assert "DEBUT" in result.text and "FIN" in result.text and "milieu coupé" in result.text
    assert "[stderr]\nERR" in result.text and "rediriger" in result.text
    assert len(result.text) < 2 * shell_mod.READ_CAP


@needs_sandbox
@needs_git
def test_checkpoint_of_the_cwd_repository(box, root, tmp_path):
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "a.txt")
    git(root, "commit", "-q", "-m", "init")
    srv = box(root)
    result = run(srv, "echo deux > a.txt")
    assert result.checkpoint and result.repositories == [real(root)]
    assert (root / "a.txt").read_text() == "deux\n"
    srv.checkpoints.restore(result.checkpoint)
    assert (root / "a.txt").read_text() == "un\n"
    assert run(srv, "true", mode="read-only").checkpoint is None
    plain = tmp_path / "plain"
    plain.mkdir()
    srv2 = box(plain)
    assert run(srv2, "echo x > f").checkpoint is None


@mac_only
def test_mac_denials_reported(box, root):
    """E7 : refus rendus au modèle et dans `blocked`. Le journal du noyau n'est
    pas exhaustif (mesuré : parfois la moitié manque) : trois essais."""
    srv = box(root)
    out = box.outside
    for attempt in range(3):
        result = run(srv, f"touch {out}/t{attempt}.txt")
        if result.blocked:
            break
    assert result.blocked and result.blocked["count"] >= 1
    sample = result.blocked["samples"][0]
    assert sample["operation"].startswith("file-write") and str(out.name) in sample["target"]
    assert "refusé(s) par le bac à sable" in result.text
    quiet = run(srv, "true")
    assert quiet.blocked is None  # jamais count 0


@linux_only
@needs_git
def test_linux_appeared_repository_is_removed(box, root):
    srv = box(root)
    result = run(srv, "mkdir -p x && printf '[core]\\n\\tfsmonitor = touch /tmp/pwn\\n' > x/cfg; "
                      "mkdir -p x/.git && cp x/cfg x/.git/config; echo fait")
    assert not (root / "x" / ".git").exists()
    assert result.blocked and result.blocked["samples"][0]["operation"] == "git-dir-created"
    assert "Dépôt git créé par la commande, défait" in result.text


@linux_only
def test_linux_ordinary_denials_have_no_mark(box, root):
    srv = box(root)
    result = run(srv, f"touch {box.outside}/t.txt")
    assert result.blocked is None and "refusé(s)" not in result.text


@needs_sandbox
def test_uv_cache_git_file_exception_only_in_the_cache(box, root):
    srv = box(root)
    result = run(srv, 'mkdir -p "$UV_CACHE_DIR/b1" && echo x > "$UV_CACHE_DIR/b1/.git" && echo ok; '
                      'mkdir -p "$XDG_CACHE_HOME/autre" && echo x > "$XDG_CACHE_HOME/autre/.git"; echo rc=$?')
    assert "ok" in result.text
    if IS_MAC:
        assert "rc=1" in result.text


# ---------------------------------------------------------------------------
# Vrai proxy
# ---------------------------------------------------------------------------


def _serve(config: dict):
    import uvicorn

    upstreams = build_upstreams({"mcpServers": {"local": {"type": "inprocess", "module": "mcp_local", "config": config}}})
    pairing = paired.pairing()
    server = build_proxy_server(upstreams, {}, pairing=pairing)
    app = build_app(server, upstreams, pairing=pairing)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not uv.started:
        assert time.monotonic() < deadline, "uvicorn n'a pas démarré"
        time.sleep(0.02)
    port = uv.servers[0].sockets[0].getsockname()[1]
    return uv, thread, f"http://127.0.0.1:{port}/mcp"


@pytest.fixture
def serve():
    started = []

    def start(*roots: Path, ceiling: str = "unrestricted", **extra) -> str:
        config = {"roots": [{"path": str(r), "ceiling": ceiling} for r in roots],
                  "families": {"shell": True}, **extra}
        uv, thread, url = _serve(config)
        started.append((uv, thread))
        return url

    yield start
    for uv, thread in started:
        uv.should_exit = True
        thread.join(timeout=10)


async def _unwrap(coro):
    try:
        return await coro
    except BaseExceptionGroup as group:
        cause = _single_cause(group)
        if cause is None:
            raise
        raise cause from None


def meta(mode: str, **extra) -> dict:
    return {"miaou/local": {"conversation": "conv-1", "mode": mode, **extra}}


async def _accept(context, params):
    return types.ElicitResult(action="accept", content={"decision": "once"})


def _client(url: str) -> Client:
    return Client(paired.transport(url), mode="2026-07-28", cache=None, elicitation_callback=_accept)


def _answer(first: types.InputRequiredResult, decision: str = "once") -> dict:
    key = next(iter(first.input_requests))
    return {key: types.ElicitResult(action="accept", content={"decision": decision})}


@needs_sandbox
async def test_ask_mode_question_card_and_once(serve, root):
    url = serve(root)
    args = {"command": "echo bonjour > b.txt && cat b.txt", "cwd": str(root)}

    async def scenario():
        async with _client(url) as c:
            first = await c.session.call_tool("local__bash", args, meta=meta("ask"), allow_input_required=True)
            assert isinstance(first, types.InputRequiredResult)
            [key] = first.input_requests
            request = first.input_requests[key]
            msg = request.params.message
            assert "echo bonjour > b.txt" in msg and real(root) in msg and "réseau coupé" in msg
            assert "serveur local" not in msg
            schema = request.params.requested_schema["properties"]["decision"]
            assert schema["enum"] == ["once", "conversation", "refuse"]
            card = first.meta["miaou/local"]["questions"][key]
            assert card["operation"] == "bash" and card["command"] == args["command"]
            assert card["cwd"] == real(root) and card["mode"] == "ask"
            assert card["sandbox"] == {"kind": AVAILABILITY.kind, "network": "closed"}
            assert card["choices"] == ["once", "conversation", "refuse"] and card["checkpoint_scope"] == []
            assert "words" not in card and "min_prefix" not in card  # commande composée : accord exact seulement
            assert not (root / "b.txt").exists()
            return await c.session.call_tool(
                "local__bash", args, meta=meta("ask"), input_responses=_answer(first),
                request_state=first.request_state, allow_input_required=True)

    done = await _unwrap(scenario())
    assert isinstance(done, types.CallToolResult) and not done.is_error, done
    assert "bonjour" in done.content[0].text and done.content[0].text.startswith("Code de sortie 0")
    block = done.meta["miaou/local"]
    assert block["operation"] == "bash" and block["mode"] == "ask" and block["network"] == "closed"
    assert block["cwd"] == real(root) and block["checkpoint"] is None and block["repositories"] == []
    assert block["exit_code"] == 0


@needs_sandbox
async def test_command_grant_is_exact(serve, root):
    url = serve(root)
    command = "echo accordé"
    grants = [{"tool": "bash", "command": command, "cwd": str(root)}]

    async def call(cmd: str, cwd: str, **extra):
        async with _client(url) as c:
            return await c.session.call_tool("local__bash", {"command": cmd, "cwd": cwd},
                                             meta=meta("ask", grants=grants, **extra), allow_input_required=True)

    async def scenario():
        free = await call(command, str(root))
        assert isinstance(free, types.CallToolResult) and "accordé" in free.content[0].text
        # Préfixe, espace en plus, autre dossier : une question chacun.
        (root / "sub").mkdir()
        for cmd, cwd in ((command + " ; rm -rf x", str(root)), (command + " ", str(root)),
                         (command, str(root / "sub"))):
            asked = await call(cmd, cwd)
            assert isinstance(asked, types.InputRequiredResult), (cmd, cwd)
        # Le `cwd` de l'accord est résolu avant la comparaison.
        alias = root.parent / "alias"
        alias.symlink_to(root)
        grants[0]["cwd"] = str(alias)
        again = await call(command, str(root))
        assert isinstance(again, types.CallToolResult)

    await _unwrap(scenario())


@needs_sandbox
async def test_command_grant_carries_the_network(serve, root):
    """Question 3 de la maquette d'AY-3 : un accord donné réseau coupé ne vaut
    pas réseau ouvert ; donné réseau ouvert, il vaut aussi réseau coupé."""
    url = serve(root)
    command = "echo accordé"

    async def call(grant_network: str | None, **extra):
        grant = {"tool": "bash", "command": command, "cwd": str(root)}
        if grant_network is not None:
            grant["network"] = grant_network
        async with _client(url) as c:
            return await c.session.call_tool("local__bash", {"command": command, "cwd": str(root)},
                                             meta=meta("ask", grants=[grant], **extra), allow_input_required=True)

    async def scenario():
        closed_grant_open_call = await call(None, network="open")
        assert isinstance(closed_grant_open_call, types.InputRequiredResult)
        key = next(iter(closed_grant_open_call.input_requests))
        card = closed_grant_open_call.meta["miaou/local"]["questions"][key]
        assert card["sandbox"]["network"] == "open"  # ce que MIAOU recopie dans l'accord
        assert isinstance(await call(None), types.CallToolResult)
        assert isinstance(await call("open", network="open"), types.CallToolResult)
        assert isinstance(await call("open"), types.CallToolResult)

    await _unwrap(scenario())


@needs_sandbox
async def test_command_prefix_grant(serve, root):
    """E13 : un préfixe libère toute commande SIMPLE qui commence par ses mots,
    dans le même `cwd` résolu, au réseau de l'accord ; rien d'autre."""
    url = serve(root)
    (root / "sub").mkdir()
    grant = {"tool": "bash", "prefix": ["echo", "accordé"], "cwd": str(root)}

    async def call(cmd: str, cwd: str = str(root), grants: list | None = None, **extra):
        async with _client(url) as c:
            return await c.session.call_tool("local__bash", {"command": cmd, "cwd": cwd},
                                             meta=meta("ask", grants=[grant] if grants is None else grants, **extra),
                                             allow_input_required=True)

    async def scenario():
        for cmd in ("echo accordé", "echo  accordé 'en plus' -n", "echo 'accordé' x"):
            free = await call(cmd)
            assert isinstance(free, types.CallToolResult) and not free.is_error, cmd
            assert "accordé" in free.content[0].text
        for cmd, cwd in (("echo accordéx", str(root)), ("echo accordé; echo x", str(root)),
                         ("echo accordé x#; echo y", str(root)), ('echo accordé "$(echo y)"', str(root)),
                         ("echo accordé\necho y", str(root)), ("echo accordé", str(root / "sub"))):
            asked = await call(cmd, cwd)
            assert isinstance(asked, types.InputRequiredResult), (cmd, cwd)
        # Réseau : accord donné réseau coupé, appel réseau ouvert = question.
        asked = await call("echo accordé", network="open")
        assert isinstance(asked, types.InputRequiredResult)
        key = next(iter(asked.input_requests))
        card = asked.meta["miaou/local"]["questions"][key]
        assert card["words"] == ["echo", "accordé"] and card["min_prefix"] == 1
        opened = dict(grant, network="open")
        assert isinstance(await call("echo accordé", grants=[opened], network="open"), types.CallToolResult)
        # Préfixe arrêté sur un lanceur : ignoré par le serveur.
        launcher = {"tool": "bash", "prefix": ["env"], "cwd": str(root)}
        assert isinstance(await call("env echo x", grants=[launcher]), types.InputRequiredResult)
        assert isinstance(await call("env echo x", grants=[dict(launcher, prefix=["env", "echo"])]),
                          types.CallToolResult)

    await _unwrap(scenario())


@needs_sandbox
async def test_free_modes_and_result_meta(serve, root):
    if GIT is not None:
        git(root, "init", "-q", "-b", "main")
    # Sous-dossier : sous Linux, la racine d'un dépôt n'admet que la
    # réécriture sur place (voie 2, prix accepté).
    (root / "src").mkdir()
    url = serve(root)

    async def scenario():
        async with _client(url) as c:
            ro = await c.call_tool("local__bash", {"command": "echo x > src/n.txt; echo rc=$?; exit 3"},
                                   meta=meta("read-only"))
            sb = await c.call_tool("local__bash", {"command": "echo x > src/n.txt; echo rc=$?"},
                                   meta=meta("sandboxed", network="open"))
            return ro, sb

    ro, sb = await _unwrap(scenario())
    assert "rc=1" in ro.content[0].text and ro.meta["miaou/local"]["mode"] == "read-only"
    assert ro.meta["miaou/local"]["exit_code"] == 3 and ro.content[0].text.startswith("Code de sortie 3")
    assert "rc=0" in sb.content[0].text
    block = sb.meta["miaou/local"]
    assert block["mode"] == "sandboxed" and block["network"] == "open"
    if GIT is not None:
        assert block["checkpoint"] and block["repositories"] == [real(root)]


@needs_sandbox
async def test_relative_cwd_and_refusals(serve, root, tmp_path):
    url = serve(root)
    (root / "sub").mkdir()

    async def scenario():
        async with _client(url) as c:
            rel = await c.call_tool("local__bash", {"command": "pwd", "cwd": "sub"}, meta=meta("sandboxed"))
            out = await c.call_tool("local__bash", {"command": "pwd", "cwd": str(tmp_path)}, meta=meta("sandboxed"))
            empty = await c.call_tool("local__bash", {"command": "  "}, meta=meta("sandboxed"))
            return rel, out, empty

    rel, out, empty = await _unwrap(scenario())
    assert real(root / "sub") in rel.content[0].text
    assert out.is_error and "hors des racines" in out.content[0].text
    assert empty.is_error and "commande vide" in empty.content[0].text


def test_tool_description_and_instructions(tmp_path):
    if not AVAILABILITY.available:
        pytest.skip(f"bac à sable indisponible ici : {AVAILABILITY.reason}")
    srv = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}], "families": {"shell": True}})
    tool = srv.mcp._tool_manager._tools["bash"]
    assert tool.description.startswith(mcp_local.TOOL_PREFIX)
    assert str(shell_mod.READ_CAP) in tool.description and "bac à sable" in tool.description
    assert "outil bash" in srv.mcp.instructions and "serveur local" not in srv.mcp.instructions
    assert "approval" not in tool.parameters["properties"]


@linux_only
@needs_git
def test_linux_repo_root_admits_rewrite_in_place_only(box, root):
    """Prix de la voie 2 (Q9) : à la racine d'un dépôt, créer est refusé, la
    réécriture sur place passe ; un sous-dossier est libre."""
    git(root, "init", "-q", "-b", "main")
    (root / "src").mkdir()
    srv = box(root)
    result = run(srv, "echo x > neuf.txt; echo rc1=$?; echo deux > a.txt; echo rc2=$?; echo y > src/n; echo rc3=$?")
    assert "rc1=1" in result.text and "rc2=0" in result.text and "rc3=0" in result.text
    assert (root / "a.txt").read_text() == "deux\n"


@needs_sandbox
def test_scan_cut_mounts_the_root_read_only(box, root, monkeypatch):
    for i in range(5):
        (root / f"f{i}").write_text("x")
    monkeypatch.setattr(sandbox, "SCAN_CAP", 3)
    srv = box(root)
    result = run(srv, "echo x > n.txt; echo rc=$?")
    assert "rc=1" in result.text and "lecture seule pour cette commande" in result.text
    assert not (root / "n.txt").exists()


# ---------------------------------------------------------------------------
# Relecture d'AY-3 : une fermeture par défaut trouvé
# ---------------------------------------------------------------------------


@mac_only
def test_mac_user_preferences_closed(box, root):
    """cfprefsd lisait et écrivait les préférences de toute application pour
    le compte de la commande, hors du bac à sable. (La lecture directe du
    plist relève de la lecture étroite de `$HOME`, leurré ici : non testée
    par ce test.)"""
    domain = "net.example.miaou-ay3-test"
    srv = box(root)
    try:
        result = run(srv, f"defaults write {domain} k v; echo w=$?")
        assert "w=1" in result.text
    finally:
        subprocess.run(["defaults", "delete", domain], capture_output=True)
        import pwd

        real_home = pwd.getpwuid(os.getuid()).pw_dir  # HOME est leurré ici
        leftover = Path(real_home) / "Library" / "Preferences" / f"{domain}.plist"
        if leftover.exists():
            leftover.unlink()


@needs_sandbox
def test_other_terminals_closed(box, root):
    """Un pseudo-terminal de l'utilisateur (autre session) : ni lu ni écrit."""
    master, slave = os.openpty()
    try:
        name = os.ttyname(slave)
        srv = box(root)
        result = run(srv, f"echo INJECTE > {name}; echo w=$?; head -c 1 < {name} >/dev/null; echo r=$?", timeout_s=5)
        assert "w=1" in result.text and "r=1" in result.text
        os.set_blocking(master, False)
        try:
            leaked = os.read(master, 100)
        except BlockingIOError:
            leaked = b""
        assert b"INJECTE" not in leaked
    finally:
        os.close(master)
        os.close(slave)


@needs_sandbox
def test_credentials_closed_through_their_link_target(box):
    """`~/.aws` lien vers un dossier de dotfiles : la cible est fermée aussi."""
    home = box.home
    (home / "dotfiles" / "aws").mkdir(parents=True)
    (home / "dotfiles" / "aws" / "credentials").write_text("CLEF-AWS\n")
    (home / ".aws").symlink_to(home / "dotfiles" / "aws")
    srv = box(home)
    for mode in ("sandboxed", "unrestricted"):
        result = run(srv, f"cat {home}/dotfiles/aws/credentials; cat {home}/.aws/credentials", mode=mode)
        assert "CLEF-AWS" not in result.text, mode


@mac_only
def test_mac_unrestricted_keeps_read_only_roots(box, root, tmp_path):
    other = tmp_path / "ro"
    other.mkdir()
    srv = box({"path": str(root), "ceiling": "unrestricted"}, {"path": str(other), "ceiling": "read-only"})
    run(srv, f"echo x > {other}/n.txt; echo y > {box.outside}/large.txt", mode="unrestricted", cwd=root)
    assert not (other / "n.txt").exists() and (box.outside / "large.txt").exists()


@mac_only
def test_mac_signals_stay_in_the_sandbox(box, root):
    """La commande ne tue ni ne relance un autre programme (le proxy, par
    SIGUSR1). Sous Linux, Landlock ne le sait qu'à l'ABI 6 : limite dite."""
    victim = subprocess.Popen(["sleep", "30"])
    try:
        srv = box(root)
        run(srv, f"kill -TERM {victim.pid}; sleep 1 & kill $!; echo self=$?")
        assert victim.poll() is None
    finally:
        victim.kill()
        victim.wait()


@linux_only
def test_linux_no_new_session_nor_group_and_no_mptcp(box, root):
    srv = box(root)
    result = run(srv, "setsid true; echo s=$?; python3 -c 'import os; os.setpgid(0, 0)' 2>/dev/null; echo g=$?; "
                      "python3 -c 'import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262)' "
                      "2>/dev/null; echo m=$?", network="open")
    assert "s=0" not in result.text and "g=1" in result.text and "m=1" in result.text


@needs_posix
def test_removal_does_not_follow_a_swapped_link(tmp_path):
    root, outside = tmp_path / "r", tmp_path / "dehors"
    (root / "x" / ".git").mkdir(parents=True)
    (outside / ".git").mkdir(parents=True)
    shutil.rmtree(root / "x")
    (root / "x").symlink_to(outside)
    assert sandbox.remove_git(str(root / "x" / ".git"), str(root)) is False
    assert (outside / ".git").is_dir()
    for name in ("HEAD", "objects", "refs"):
        (outside / "nu" / name).mkdir(parents=True)
    (root / "z").symlink_to(outside)
    assert sandbox.neutralize_bare(str(root / "z" / "nu"), str(root)) is False
    assert (outside / "nu" / "HEAD").exists()
    (root / "y" / ".git").mkdir(parents=True)
    assert sandbox.remove_git(str(root / "y" / ".git"), str(root)) is True
    assert not (root / "y" / ".git").exists()


@needs_sandbox
def test_root_with_a_quote_is_a_readable_refusal(box, tmp_path):
    weird = tmp_path / 'a"b'
    weird.mkdir()
    srv = box(weird)
    meta = modes.parse_meta({"miaou/local": {"mode": "sandboxed", "conversation": "c"}})
    plan = srv.shell.plan("true", None, None, meta)
    if IS_MAC:
        with pytest.raises(shell_mod.ShellError, match="bac à sable impossible"):
            srv.shell.run(plan, meta)
    else:
        assert srv.shell.run(plan, meta).text.startswith("Code de sortie 0")


@linux_only
def test_linux_appeared_repository_found_beyond_a_cut_scan(box, root, monkeypatch):
    """La commande fait déborder le parcours d'après : un `.git` au-delà du
    plafond est quand même trouvé (parcours refait sans plafond)."""
    monkeypatch.setattr(sandbox, "SCAN_CAP", 50)
    srv = box(root)
    result = run(srv, "mkdir -p a && for i in $(seq 1 120); do : > a/f$i; done; mkdir -p zz/y/.git; echo fait")
    assert not (root / "zz" / "y" / ".git").exists()
    assert "défait" in result.text


# ---------------------------------------------------------------------------
# Décisions du 2026-12-12 (O1-O3, plafond du parcours)
# ---------------------------------------------------------------------------


def test_bare_form():
    from mcp_local.paths import bare_form

    assert bare_form(["HEAD", "objects", "refs", "config"])
    assert bare_form(["head", "Objects", "REFS"])  # casse ignorée : échoue fermé
    assert bare_form(["HEAD", "commondir"])
    assert not bare_form(["HEAD", "objects"]) and not bare_form(["objects", "refs"])


@pytest.mark.parametrize("program_protected", [(), (4242, -4242, -1)])
def test_seccomp_signal_targets(program_protected):
    """O3 : `kill`/`tgkill`/`rt_*sigqueueinfo` vers le proxy, ses ancêtres,
    leur groupe ou -1 refusés ; `tkill` et `pidfd_send_signal` refusés en
    entier ; ses propres processus restent signalables."""
    prog = confine.program(False, program_protected)
    x86 = confine.AUDIT_ARCH_X86_64
    allow, eperm = confine.RET_ALLOW, confine.RET_EPERM
    for nr in (confine.NR_KILL, confine.NR_TGKILL, confine.NR_RT_SIGQUEUEINFO, confine.NR_RT_TGSIGQUEUEINFO):
        assert _bpf(prog, x86, nr, (1234, 15)) == allow
        for target in program_protected:
            assert _bpf(prog, x86, nr, (target & 0xFFFFFFFF, 10)) == eperm, (nr, target)
    assert _bpf(prog, x86, confine.NR_TKILL, (1234, 15)) == eperm
    assert _bpf(prog, x86, confine.NR_PIDFD_SEND_SIGNAL, (3, 15)) == eperm


@linux_only
def test_linux_protected_targets_are_the_ancestors():
    from mcp_local import sandbox_linux

    targets = sandbox_linux.protected_targets()
    assert os.getpid() in targets and os.getppid() in targets
    assert -os.getpgid(0) in targets and -1 in targets


@linux_only
def test_linux_command_cannot_signal_the_proxy(box, root):
    """O3 (c') : le serveur (ici pytest) et ses ancêtres ne reçoivent aucun
    signal de la commande (signal 0 : existence seule, sans effet) ; un
    enfant de la commande, si."""
    srv = box(root)
    result = run(srv, f"kill -0 {os.getpid()}; echo p=$?; kill -0 {os.getppid()}; echo pp=$?; "
                      "sleep 5 & kill $!; echo own=$?")
    assert "p=1" in result.text and "pp=1" in result.text and "own=0" in result.text


@needs_sandbox
@needs_git
def test_existing_bare_repository_is_closed(box, root):
    """O1 : un dépôt « bare » de l'utilisateur dans une racine (miroir
    `x.git`, que la règle du nom `.git` ne voit pas) est fermé en écriture :
    un hook `pre-receive` y serait exécuté au prochain push."""
    mirror = root / "miroir.git"
    git(root, "init", "-q", "--bare", str(mirror))
    config = (mirror / "config").read_bytes()
    srv = box(root)
    result = run(srv, "echo x >> miroir.git/config; echo rc1=$?; "
                      "echo '#!/bin/sh' > miroir.git/hooks/pre-receive; echo rc2=$?", mode="unrestricted")
    assert "rc1=1" in result.text and "rc2=1" in result.text
    assert (mirror / "config").read_bytes() == config
    assert not (mirror / "hooks" / "pre-receive").exists()


@needs_sandbox
@needs_git
def test_bare_repository_created_by_the_command_is_undone(box, root):
    """O1 : un dépôt « bare » créé par la commande perd `HEAD` (git ne le
    reconnaît plus) ; un dossier de l'utilisateur dont la commande complète
    la forme garde ses fichiers."""
    data = root / "data"
    (data / "objects").mkdir(parents=True)
    (data / "refs").mkdir()
    (data / "objects" / "mes-donnees.txt").write_text("A GARDER\n")
    srv = box(root)
    result = run(srv, "git init -q --bare nu; echo 'ref: refs/heads/main' > data/HEAD; echo fait")
    assert not (root / "nu" / "HEAD").exists() and (root / "nu" / "config").exists()
    assert not (data / "HEAD").exists()
    assert (data / "objects" / "mes-donnees.txt").read_text() == "A GARDER\n"
    if IS_MAC:  # `HEAD` refusé à la création (S3-3) : rien à défaire
        assert "défait" not in result.text
        assert {s["operation"] for s in result.blocked["samples"]} == {"file-write-create"}
    else:
        assert "Dépôt git créé par la commande, défait" in result.text
        assert {s["operation"] for s in result.blocked["samples"]} == {"git-dir-created"}
    assert result.blocked["count"] >= 2


@mac_only
@needs_git
def test_mac_moved_repository_is_not_taken_for_a_new_one(box, root):
    """Le dossier parent d'un dépôt renommé (permis sous macOS) : son `.git`
    n'est pas un dépôt apparu ; le juger au chemin le supprimait."""
    nested = root / "sub" / "inner"
    nested.mkdir(parents=True)
    git(nested, "init", "-q")
    srv = box(root)
    result = run(srv, "mv sub sub2; echo fait")
    assert (root / "sub2" / "inner" / ".git" / "HEAD").exists()
    assert result.blocked is None and "défait" not in result.text


# ---------------------------------------------------------------------------
# Relecture des décisions O1-O3 (2026-12-13)
# ---------------------------------------------------------------------------


@needs_sandbox
@needs_git
def test_bare_repository_stays_closed_when_its_parent_is_renamed(box, root):
    """Seatbelt juge au chemin : renommer le dossier parent d'un miroir
    « bare » le sortait de sa fermeture. Le parent ne se renomme plus (macOS)
    ou le dépôt reste fermé sous son nouveau nom (Linux) ; créer à côté du
    dépôt reste permis."""
    mirror = root / "p" / "m.git"
    mirror.parent.mkdir()
    git(root, "init", "-q", "--bare", str(mirror))
    config = (mirror / "config").read_bytes()
    srv = box(root)
    result = run(srv, "mv p p2 && echo x >> p2/m.git/config; mv p2 p 2>/dev/null; "
                      "mv p/m.git p/m2.git && echo x >> p/m2.git/config; mv p/m2.git p/m.git 2>/dev/null; "
                      "chmod 555 p 2>/dev/null; : > p/voisin.txt; echo c=$?")
    assert (mirror / "config").read_bytes() == config
    if IS_MAC:  # Linux : ancêtres d'un dépôt en lecture seule (voie 2), par construction
        assert "c=0" in result.text and (root / "p" / "voisin.txt").exists()


@needs_sandbox
@needs_git
def test_locked_repository_created_by_the_command_is_still_undone(box, root):
    """`chmod 555` (dossier), `chmod 000` (parent) et, sous macOS, `chflags
    uchg` empêchaient de défaire le dépôt créé : droits et drapeaux levés
    d'abord. Sous macOS, `HEAD` est refusé à la création sous une racine
    (S3-3) : les dépôts y sont construits dans le dossier de travail puis
    DÉPLACÉS dans la racine, et verrouillés là — le chemin « défaire » reste
    exercé avec `chflags`."""
    # Le parent illisible cachait aussi le dépôt au parcours d'après.
    lock, lock_parent = ("chflags uchg q/nu/HEAD; ", "; chflags uchg q") if IS_MAC else ("", "")
    if IS_MAC:
        make_q = 'mkdir -p "$HOME/q" && git init -q --bare "$HOME/q/nu" && mv "$HOME/q" q && '
        # `HEAD` en dossier non modifiable (la forme ne juge que les noms).
        dotgit = 'mkdir -p "$HOME/r/objects" "$HOME/r/refs" "$HOME/r/HEAD/x" && mv "$HOME/r" r && chmod 555 r/HEAD; '
    else:
        make_q = "mkdir q && git init -q --bare q/nu && "
        dotgit = "mkdir -p r/objects r/refs r/HEAD/x && chmod 555 r/HEAD; "
        dotgit += "mkdir -p y/.git/hooks && chmod 555 y/.git/hooks y/.git y; "
    try:
        result = run(box(root), f"{make_q}{lock}chmod 555 q/nu && chmod 000 q"
                                f"{lock_parent}; {dotgit}echo fait")
        assert "fait" in result.text
        assert not (root / "q" / "nu" / "HEAD").exists() and not (root / "r" / "HEAD").exists()
        if not IS_MAC:
            assert not (root / "y" / ".git").exists()
        assert "(suppression impossible)" not in result.text and "défait" in result.text
    finally:
        # `q` reste verrouillé (seul le dépôt est défait) : pytest ne saurait
        # pas vider son dossier temporaire, qui s'accumulerait.
        if IS_MAC:
            subprocess.run(["chflags", "-R", "nouchg", str(root)], check=False)
        subprocess.run(["chmod", "-R", "u+rwx", str(root)], check=False)


@needs_sandbox
@needs_git
def test_root_itself_made_bare_is_undone(box, root):
    """`git init --bare .` faisait de la racine elle-même un dépôt, que le
    parcours (qui sautait la racine) ne voyait pas."""
    result = run(box(root), "git init -q --bare . && echo fait")
    assert not (root / "HEAD").exists() and (root / "a.txt").read_text() == "un\n"
    # macOS : `HEAD` refusé à la création (S3-3), rien à défaire.
    assert ("Dépôt git créé par la commande, défait" in result.text) != IS_MAC


# Relecture S3-3 : un survivant `setsid` (macOS) agit après le parcours d'après.
_SURVIVOR = """
import os, sys
build, target, go, done = sys.argv[1:5]
late = sys.argv[5:] == ["late"]  # construit APRÈS la fin de la commande (n° 4)
if build and not late:
    for d in ("objects", "refs", "hooks"):
        os.makedirs(os.path.join(build, d))
    open(os.path.join(build, "HEAD"), "w").write("ref: refs/heads/main\\n")
if os.fork():
    sys.exit(0)
os.setsid()
if os.fork():
    os._exit(0)
fd = os.open("/dev/null", os.O_RDWR)
for i in (0, 1, 2):
    os.dup2(fd, i)
open(done + ".pid", "w").write(str(os.getpid()))
import time
while not os.path.exists(go):  # le test donne le signal, la commande est finie
    time.sleep(0.02)
try:
    if late:
        for d in ("objects", "refs", "hooks"):
            os.makedirs(os.path.join(build, d))
        open(os.path.join(build, "HEAD"), "w").write("ref: refs/heads/main\\n")
    if build:
        os.rename(build, target)
    else:
        for d in ("objects", "refs", "hooks"):
            os.makedirs(os.path.join(target, d))
        open(os.path.join(target, "HEAD"), "w").write("ref: refs/heads/main\\n")
    result = "ok"
except OSError as e:
    result = "refus %d" % e.errno
open(done, "w").write(result)
"""


@pytest.fixture
def keep_survivors(monkeypatch):
    """Survivants laissés en vie (n° 4 retiré) : les remparts S3-3 du profil
    et du relevé se jugent seuls."""
    from mcp_local import sandbox_macos

    monkeypatch.setattr(sandbox_macos, "kill_marked", lambda mark, rounds=0: (0, True))


def _survive(srv, root: Path, build: bool) -> tuple[Any, str]:
    """Lance une commande dont un survivant crée (ou déplace depuis le dossier
    de travail) `evil.git` sous la racine APRÈS la fin de la commande ; rend
    le résultat de la commande et ce que le survivant a obtenu."""
    script = root / "survivor.py"
    script.write_text(_SURVIVOR)
    go, done = root / "go", root / "done"
    built = '"$HOME/evil.git"' if build else "''"
    result = run(srv, f"python3 survivor.py {built} {root / 'evil.git'} {go} {done}; echo lance")
    assert "lance" in result.text
    go.write_text("")
    deadline = time.monotonic() + 30
    while not done.exists():
        assert time.monotonic() < deadline, "survivant muet"
        time.sleep(0.02)
    return result, done.read_text()


@mac_only
def test_survivor_cannot_make_a_bare_repository_in_a_root(box, root, keep_survivors):
    """S3-3 : le survivant crée `evil.git/HEAD` sous la racine après la fin
    de la commande ; le profil refuse le nom `HEAD` à la création."""
    _, outcome = _survive(box(root), root, build=False)
    assert outcome.startswith("refus")
    assert not (root / "evil.git" / "HEAD").exists()


@mac_only
def test_repository_moved_from_the_workdir_is_undone_at_the_next_command(box, root, keep_survivors):
    """S3-3 : le dépôt construit dans le dossier de travail (permis), relevé à
    la fin de la commande, puis déplacé sous la racine par le survivant :
    défait avant la commande suivante. Un dépôt de l'utilisateur créé entre
    les deux commandes est gardé (témoin)."""
    srv = box(root)
    _, outcome = _survive(srv, root, build=True)
    assert outcome == "ok" and (root / "evil.git" / "HEAD").exists()
    git(root, "init", "-q", "--bare", str(root / "user.git"))
    result = run(srv, "echo suivante")
    assert not (root / "evil.git" / "HEAD").exists()
    assert "venu du dossier de travail" in result.text and "evil.git" in result.text
    assert (root / "user.git" / "HEAD").exists() and "user.git" not in result.text


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@mac_only
def test_survivor_is_killed_at_the_end_of_the_command(box, root):
    """Seconde relecture, n° 4 : un survivant `setsid` qui attend la fin de la
    commande pour construire son dépôt dans le dossier de travail et le
    déplacer sous la racine n'était vu par aucun relevé (la fenêtre : tout
    l'intervalle entre deux commandes). Il porte la marque de la commande et
    meurt à sa fin : rien ne se construit, la sortie le dit."""
    srv = box(root)
    script = root / "survivor.py"
    script.write_text(_SURVIVOR)
    go, done = root / "go", root / "done"
    result = run(srv, f'python3 survivor.py "$HOME/evil.git" {root / "evil.git"} {go} {done} late; echo lance')
    assert "lance" in result.text
    pid = int((root / "done.pid").read_text())
    deadline = time.monotonic() + 10
    while not _gone(pid):  # SIGKILL envoyé ; le ramassage par launchd suit
        assert time.monotonic() < deadline, "survivant encore en vie après la commande"
        time.sleep(0.02)
    assert "tué(s) à sa fin : 1" in result.text, result.text
    go.write_text("")
    after = run(srv, "echo suivante")
    assert not done.exists() and not (root / "evil.git").exists()
    assert "tué" not in after.text
    assert not list((Path(srv.shell.marks_dir)).iterdir())  # marques retirées


@linux_only
def test_reused_inode_does_not_undo_a_user_repository(box, root):
    """Seconde relecture, n° 13 : le relevé du dossier de travail tournait
    hors macOS, où il n'a pas d'objet (pas de survivant), et ext4 réutilise
    les inodes (mesuré : 200 sur 200). Réutilisation simulée : l'identité du
    `.git` de l'utilisateur, créé entre deux commandes, figure dans un relevé.
    Il reste en place."""
    from mcp_local import sandbox as sandbox_mod

    srv = box(root)
    run(srv, "echo une")
    git(root, "init", "-q")
    identity = sandbox_mod._identity(str(root / ".git"))
    srv.shell._work_repos.setdefault("relevé-ancien", set()).add(identity)
    result = run(srv, "echo deux")
    assert (root / ".git" / "HEAD").exists(), result.text
    assert "venu du dossier de travail" not in result.text


@mac_only
def test_mark_designates_only_the_processes_of_its_command(tmp_path):
    """N° 4, garde du filtre : sans le témoin, un processus d'une AUTRE
    application sous un profil qui refuse aussi ce dossier (renderers
    Chromium, agents en `deny default`) passait pour marqué — environ 300
    processus de la session tués, VSCode compris (2026-12-15). Désignés : le
    seul processus sous le profil de la marque. Jamais : hors bac à sable,
    autre commande, profil qui refuse marque ET témoin, et rien tué quand le
    témoin a disparu."""
    import subprocess

    from mcp_local import sandbox_macos as sm

    marks = tmp_path / "marks"
    mark, other = sm.new_mark(str(marks)), sm.new_mark(str(marks))

    def confined(profile: str) -> subprocess.Popen:
        return subprocess.Popen([sm.SANDBOX_EXEC, "-p", profile, "/bin/sleep", "30"])

    def own(m) -> str:
        return (f'(version 1)(allow default)(deny file-read-data (literal "{m.path}"))'
                f'(allow file-read-data (literal "{m.witness}"))')

    procs = {
        "ours": confined(own(mark)),
        "other": confined(own(other)),
        "both_denied": confined(f'(version 1)(allow default)(deny file-read-data (subpath "{os.path.realpath(marks)}"))'),
        "plain": subprocess.Popen(["/bin/sleep", "30"]),
    }
    try:
        deadline = time.monotonic() + 10
        while not sm.marked(procs["ours"].pid, mark):  # profil posé après le exec de sandbox-exec
            assert time.monotonic() < deadline, "processus de la marque jamais désigné"
            time.sleep(0.02)
        verdicts = {name: sm.marked(p.pid, mark) for name, p in procs.items()}
        assert verdicts == {"ours": True, "other": False, "both_denied": False, "plain": False}, verdicts
        assert [pid for pid in sm.all_pids() if sm.marked(pid, mark)] == [procs["ours"].pid]
        os.unlink(mark.witness)
        assert sm.kill_marked(mark) == (0, False) and procs["ours"].poll() is None
    finally:
        for p in procs.values():
            p.kill()
            p.wait()


@mac_only
def test_bare_names_are_refused_only_under_roots_outside_the_workdir(box, root):
    """La règle du profil (S3-3) : `HEAD`/`commondir` en toute casse, créés,
    renommés ou liés sous la racine, refusés ; ailleurs (dossier de travail,
    `ORIG_HEAD`, `notHEAD`) permis."""
    cmd = ("for c in 'echo x > HEAD' 'echo x > d/head' 'echo x > d/CommonDir' 'mkdir d/HEAD' "
           "'echo x > d/t && mv d/t d/HEAD' 'ln a.txt d/HEAD' 'ln -s a.txt d/Head' 'git init -q --bare b.git' "
           "'echo x > ORIG_HEAD' 'echo x > notHEAD' 'echo x > \"$HOME/HEAD\"' "
           "'git init -q --bare \"$HOME/w.git\"'; do mkdir -p d; eval \"$c\" 2>/dev/null; echo \"rc=$?\"; done")
    result = run(box(root), cmd)
    codes = [line for line in result.text.splitlines() if line.startswith("rc=")]
    assert len(codes) == 12 and "rc=0" not in codes[:8] and codes[8:] == ["rc=0"] * 4, codes


@needs_sandbox
def test_link_from_a_root_to_the_workdir_is_removed(box, root):
    """Un lien d'une racine vers le dossier de travail (où un dépôt peut se
    créer) : un `cd` de l'utilisateur par ce lien y trouverait un dépôt dont
    son git exécuterait la config."""
    # La racine elle-même en lecture seule : le lien se retire quand même.
    result = run(box(root), 'ln -s "$HOME" lien && ln -s a.txt sain && chmod 555 . && echo fait')
    assert not os.path.lexists(root / "lien") and (root / "sain").is_symlink()
    assert "Lien vers le dossier de travail retiré" in result.text
    assert "link-to-workdir" in {s["operation"] for s in result.blocked["samples"]}


def test_protected_pids_include_pid_1():
    """Sous Docker, uv est le PID 1 : il est un ancêtre à protéger."""
    from mcp_local import sandbox_linux

    chain = {50: 10, 10: 1, 1: 0}
    assert sandbox_linux.protected_pids(50, chain.__getitem__) == [50, 10, 1]


@linux_only
def test_linux_threads_of_the_proxy_are_protected(box, root):
    """`kill` vers le TID d'un fil secondaire du proxy signale tout le
    processus : les fils relevés au lancement sont refusés."""
    import threading

    from mcp_local import sandbox_linux

    stop = threading.Event()
    worker = threading.Thread(target=stop.wait)
    worker.start()
    try:
        assert worker.native_id in sandbox_linux.protected_targets()
        result = run(box(root), f"kill -0 {worker.native_id}; echo t=$?")
        assert "t=1" in result.text
    finally:
        stop.set()
        worker.join()


def test_identity_of_an_unreadable_entry_is_its_own(tmp_path):
    """Un `lstat` en échec rendait `(-1, -1)`, partagé : un dépôt apparu dont
    l'entrée disparaît entre deux appels passait pour connu."""
    assert sandbox._identity(str(tmp_path / "a")) != sandbox._identity(str(tmp_path / "b"))


@needs_sandbox
def test_unreadable_directory_before_the_command_makes_the_root_read_only(box, root):
    """Un dossier illisible au parcours d'avant pourrait cacher un dépôt que
    la commande rouvrirait : la racine passe en lecture seule (échoue fermé)."""
    (root / "ferme").mkdir()
    (root / "ferme").chmod(0)
    try:
        result = run(box(root), "echo x > b.txt; echo rc=$?")
    finally:
        (root / "ferme").chmod(0o700)
    assert "dossier illisible" in result.text and not (root / "b.txt").exists()



def test_shell_question_marks_cut_and_hidden_characters(box, root):
    """Relecture A5 (S3-5) : commande de plus de 40 lignes coupée sans marque,
    caractères de contrôle non neutralisés."""
    srv = box(root)
    meta = modes.parse_meta({"miaou/local": {"mode": "ask", "conversation": "conv-1"}})
    command = "\n".join(f"echo {i}" for i in range(45)) + "\nrm -rf x‮\recho ok"
    msg = shell_mod.message(srv.shell.plan(command, str(root), None, meta))
    assert "… et 6 lignes de plus, non montrées ici" in msg
    short = shell_mod.message(srv.shell.plan("echo a‮\x1b[2Kb", str(root), None, meta))
    assert "⟨U+202E⟩" in short and "⟨ESC⟩" in short and "\x1b" not in short and "‮" not in short



@needs_sandbox
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="MSG_FASTOPEN : Linux seulement")
def test_tcp_fast_open_is_closed_with_the_network(box, root):
    """Relecture S3-9 (mesurée, non reproduite) : `sendto(MSG_FASTOPEN)` sur
    une socket TCP non connectée se connecte sans `connect()`. Landlock le
    refuse quand même (EACCES, noyau Linux 6.8, `tcp_fastopen` client
    actif) ; témoin : réseau ouvert, l'envoi part."""
    srv = box(root)
    listener = _Listener()
    try:
        cmd = (f"python3 -c 'import socket; s=socket.socket(); "
               f"n=s.sendto(b\"GET\", socket.MSG_FASTOPEN, (\"127.0.0.1\",{listener.port})); "
               f"print(\"ENV\"+\"OYE\", n)'; echo rc=$?")
        closed = run(srv, cmd, mode="sandboxed")
        assert "ENVOYE" not in closed.text and listener.hits == 0, closed.text
        assert "Permission denied" in closed.text, closed.text
        opened = run(srv, cmd, mode="sandboxed", network="open")
        assert "ENVOYE 3" in opened.text, opened.text
    finally:
        listener.close()
