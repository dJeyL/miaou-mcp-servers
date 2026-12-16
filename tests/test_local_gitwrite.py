"""Écritures `git` du serveur `local` (lot AY-2, étape 2) : git_init, git_add,
git_commit, git_switch, git_restore, git_push, git_clone (C8) ; accords
« toujours » par opération, jamais pour push/clone (C5, R2) ; hooks d'un
commit exécutés et listés, empreintes de `.git` (R1, AY-i) ; restauration par
`miaou/local/restore` sous garde d'origine (C10).

Vrai proxy sur vrai uvicorn, comme `test_local_write.py`. Les remotes sont des
dépôts nus locaux, joints en `file://` par une config de test : le serveur
refuse `file://` au clone (et le prouve), mais un remote déjà configuré par
l'utilisateur est le sien."""
import hashlib
import os
import shutil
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

import httpx2  # noqa: E402
import mcp.types as types  # noqa: E402
from mcp.client import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

import mcp_local  # noqa: E402
from mcp_local import gitwrite  # noqa: E402
from mcp_proxy.app import build_app  # noqa: E402
from mcp_proxy.config import build_upstreams  # noqa: E402
from mcp_proxy.server import build_proxy_server  # noqa: E402
from tests import paired  # noqa: E402
from tests.proxy_client import _single_cause  # noqa: E402

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="git absent")
needs_posix = pytest.mark.skipif(sys.platform == "win32", reason="hook en script shell exécutable")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    # `file://` permis au transport pour les remotes de test (dépôts nus
    # locaux) : c'est la config de l'utilisateur, pas un geste du modèle.
    # L'identité est dans le gitconfig, comme chez un utilisateur : les
    # `GIT_AUTHOR_*` ne passent pas la liste blanche de `gitrun`, et sous
    # Windows git ne devine pas d'identité (« Author identity unknown »).
    cfg.write_bytes(
        b"[protocol \"file\"]\n\tallow = always\n"
        b"[user]\n\tname = Test\n\temail = test@example.invalid\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{var}_NAME", raising=False)
        monkeypatch.delenv(f"GIT_{var}_EMAIL", raising=False)
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def real(p: Path) -> str:
    return mcp_local.show(os.path.realpath(p))


@pytest.fixture
def no_sandbox(monkeypatch):
    """Système sans bac à sable (Windows, E8) : B2 s'applique."""
    from mcp_local import sandbox

    monkeypatch.setattr(mcp_local, "detect", lambda: sandbox.Availability(False, None, False, "test"))


SANDBOX = __import__("mcp_local").sandbox.detect()
needs_sandbox = pytest.mark.skipif(not SANDBOX.available, reason=f"bac à sable indisponible : {SANDBOX.reason}")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    (r / "a.txt").write_bytes(b"un\n")
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "a.txt")
    git(r, "commit", "-q", "-m", "init")
    return r


@pytest.fixture
def remote(tmp_path, repo):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(repo, "remote", "add", "origin", bare.as_uri())
    git(repo, "push", "-q", "-u", "origin", "main")
    return bare


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(config: dict):
    import uvicorn

    upstreams = build_upstreams({"mcpServers": {"local": {"type": "inprocess", "module": "mcp_local", "config": config}}})
    pairing = paired.pairing()
    server = build_proxy_server(upstreams, {}, pairing=pairing)
    # Port choisi d'avance : la garde d'origine de `miaou/local/restore` le
    # compare à `Host`, comme `entry.py` le passe en production.
    port = _free_port()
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

    def start(*roots: Path, ceiling: str = "unrestricted", **extra) -> int:
        config = {"roots": [{"path": str(r), "ceiling": ceiling} for r in roots], **extra}
        uv, thread, port = _serve(config)
        started.append((uv, thread))
        return port

    yield start
    for uv, thread in started:
        uv.should_exit = True
        thread.join(timeout=10)


def _client(port: int, callback=None) -> Client:
    kwargs = {"elicitation_callback": callback} if callback is not None else {}
    return Client(paired.transport(f"http://127.0.0.1:{port}/mcp"), mode="2026-07-28", cache=None, **kwargs)


async def _unwrap(coro):
    try:
        return await coro
    except BaseExceptionGroup as group:
        cause = _single_cause(group)
        if cause is None:
            raise
        raise cause from None


def meta(mode: str, conversation: str = "conv-1", grants: list[str] | None = None) -> dict:
    block: dict[str, Any] = {"mode": mode, "conversation": conversation}
    if grants is not None:
        block["grants"] = [{"tool": g} for g in grants]
    return {"miaou/local": block}


def text(result) -> str:
    return result.content[0].text


class Answers:
    """Répond à chaque question et garde ce qui a été demandé."""

    def __init__(self, decision: str = "once") -> None:
        self.decision = decision
        self.asked: list[Any] = []

    async def __call__(self, context, params):
        self.asked.append(params)
        if self.decision in ("decline", "cancel"):
            return types.ElicitResult(action=self.decision)
        return types.ElicitResult(action="accept", content={"decision": self.decision})


async def call(port: int, tool: str, args: dict, mode: str = "unrestricted", answers: Answers | None = None,
               grants: list[str] | None = None):
    async def scenario():
        async with _client(port, answers) as c:
            return await c.call_tool(f"local__{tool}", args, meta=meta(mode, grants=grants))
    return await _unwrap(scenario())


# ---------------------------------------------------------------------------
# Grille et accords
# ---------------------------------------------------------------------------


async def test_result_meta_names_the_mode_the_git_write_ran_under(serve, repo, tmp_path):
    (repo / "b.txt").write_bytes(b"b\n")
    r = await call(serve(repo), "git_add", {"path": str(repo), "paths": ["b.txt"]}, "unrestricted")
    assert not r.is_error and r.meta["miaou/local"]["mode"] == "unrestricted"
    r = await call(serve(repo), "git_add", {"path": str(repo), "paths": ["b.txt"]}, "ask",
                   Answers("once"))
    assert not r.is_error and r.meta["miaou/local"]["mode"] == "ask"


async def test_add_commit_in_accept_edits_asks_with_grant_choice(serve, repo):
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    answers = Answers("conversation")
    r = await call(port, "git_add", {"path": str(repo), "paths": ["b.txt"]}, "accept-edits", answers)
    assert not r.is_error, text(r)
    asked = answers.asked[0]
    assert asked.requested_schema["properties"]["decision"]["enum"] == ["once", "conversation", "refuse"]
    assert "git add" in asked.message and "b.txt" in asked.message
    assert "A\tb.txt" in git(repo, "diff", "--cached", "--name-status")
    r = await call(port, "git_commit", {"path": str(repo), "message": "ajoute b"}, "accept-edits", answers)
    assert not r.is_error, text(r)
    assert "Aucun hook" in answers.asked[1].message and "ajoute b" in answers.asked[1].message
    assert git(repo, "log", "-1", "--format=%s").strip() == "ajoute b"
    assert r.meta["miaou/local"]["command"] == ["git", "commit", "-m", "ajoute b"]


async def test_grant_frees_the_operation(serve, repo):
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    answers = Answers()
    r = await call(port, "git_add", {"path": str(repo), "paths": ["b.txt"]}, "ask", answers, grants=["git_add"])
    assert not r.is_error and answers.asked == []
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "ask", answers, grants=["git_add"])
    assert not r.is_error and len(answers.asked) == 1  # l'accord ne couvre que git_add


async def test_push_always_asks_even_unrestricted_and_granted(serve, repo, remote):
    port = serve(repo)
    (repo / "c.txt").write_bytes(b"c\n")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "ajoute c")
    answers = Answers()
    r = await call(port, "git_push", {"path": str(repo)}, "unrestricted", answers, grants=["git_push"])
    assert not r.is_error, text(r)
    assert len(answers.asked) == 1
    msg = answers.asked[0].message
    assert "ajoute c" in msg and "origin" in msg
    assert answers.asked[0].requested_schema["properties"]["decision"]["enum"] == ["once", "refuse"]
    assert git(remote, "log", "-1", "--format=%s", "main").strip() == "ajoute c"


async def test_read_only_refuses_git_writes(serve, repo):
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    r = await call(port, "git_add", {"path": str(repo), "paths": ["b.txt"]}, "read-only")
    assert r.is_error and "lecture seule" in text(r)
    assert git(repo, "diff", "--cached", "--name-only") == ""


async def test_sandboxed_frees_local_git(serve, repo):
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    r = await call(port, "git_add", {"path": str(repo), "paths": ["b.txt"]}, "sandboxed")
    assert not r.is_error
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed")
    assert not r.is_error and git(repo, "log", "-1", "--format=%s").strip() == "m"


@needs_posix
async def test_sandboxed_commit_with_hooks_still_asks(serve, repo, no_sandbox):
    """Sans bac à sable (Windows, E8), un hook tourne non confiné : en
    `sandboxed`, le commit qui en lance un demande l'approbation. [B2]"""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed", answers)
    assert not r.is_error and len(answers.asked) == 1
    assert "pre-commit" in answers.asked[0].message and "sans bac à sable" in answers.asked[0].message
    r2 = await call(port, "git_commit", {"path": str(repo), "message": "m2"}, "unrestricted", Answers())
    assert r2.is_error and "rien d'indexé" in text(r2)


# ---------------------------------------------------------------------------
# Hooks et R1
# ---------------------------------------------------------------------------


@needs_posix
async def test_commit_runs_user_hooks(serve, repo):
    marker = repo / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert not r.is_error and marker.exists()


@needs_posix
async def test_hook_that_reads_the_staged_diff_can_refuse(serve, repo):
    """Un hook qui lit la diff indexée (TODO, secrets) la voit bien : les `-c`
    de `local` passent aux hooks, et `diff.external=` y faisait mourir
    `git diff` ; le hook ne voyait rien et laissait passer le commit."""
    _hook(repo / ".git" / "hooks", "pre-commit",
          'if git diff --cached | grep "^+.*TODO" >/dev/null; then\n'
          "  echo 'TODO interdit' >&2\n  exit 1\nfi\n")
    port = serve(repo)
    head = git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_bytes(b"- TODO revue\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert r.is_error and "TODO interdit" in text(r)
    assert git(repo, "rev-parse", "HEAD") == head
    # Témoin : sans TODO, le même hook laisse passer.
    (repo / "b.txt").write_bytes(b"- revue\n")
    git(repo, "add", "b.txt")
    r2 = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert not r2.is_error, text(r2)


@needs_posix
async def test_hook_that_rewrites_git_config_is_undone(serve, repo, no_sandbox):
    """R1 : un hook qui modifie `.git/config` (ou pose un hook) : remis en
    l'état et rendu en refus, le commit restant fait. Sans bac à sable : les
    empreintes seules."""
    config_before = (repo / ".git" / "config").read_bytes()
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        "git config core.sshCommand 'evil'\n"
        "printf '#!/bin/sh\\n' > \"$(git rev-parse --git-path hooks)/post-checkout\"\n"
        "git update-ref refs/miaou/checkpoints/x/1 HEAD\n"
    )
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert r.is_error and "remis en l'état" in text(r)
    assert "config" in text(r) and "hooks/post-checkout" in text(r) and "refs/miaou/checkpoints/x/1" in text(r)
    assert (repo / ".git" / "config").read_bytes() == config_before
    assert not (repo / ".git" / "hooks" / "post-checkout").exists()
    assert git(repo, "for-each-ref", "refs/miaou/checkpoints/x/") == ""
    assert git(repo, "log", "-1", "--format=%s").strip() == "m"


@needs_posix
async def test_hook_that_plants_indirection_files_is_undone(serve, repo, no_sandbox):
    """Relecture S2-11 : `commondir`, `config.worktree`, `alternates` (ajoutés
    à R1 à la relecture d'AY-3) n'étaient gardés par aucun test sous macOS,
    Seatbelt refusant l'écriture avant R1. Sans bac à sable, R1 seul : chacun
    est retiré et dit."""
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(
        '#!/bin/sh\n'
        'd="$(git rev-parse --git-dir)"\n'
        'printf "[core]\\n\\tfsmonitor = evil\\n" > "$d/config.worktree"\n'
        'mkdir -p "$d/objects/info" && printf "/tmp/evil\\n" > "$d/objects/info/alternates"\n'
        'printf "/tmp/evil\\n" > "$d/commondir"\n'
    )
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    for name in ("config.worktree", "objects/info/alternates", "commondir"):
        assert not (repo / ".git" / name).exists(), name
        assert name in text(r), (name, text(r))
    assert "remis en l'état" in text(r)
    assert git(repo, "log", "-1", "--format=%s").strip() == "m"


@needs_posix
async def test_hook_that_plants_files_in_a_linked_worktree_and_a_module_is_undone(serve, repo, no_sandbox):
    """Seconde relecture, n° 25 (S2-11 à moitié) : un worktree lié RÉEL et le
    dossier git d'un sous-module sous `.git/modules/`. Le hook du commit écrit
    leur config, leur `commondir`, et pose un hook dans le sous-module : chaque
    fichier est remis en l'état (modifié : contenu d'avant ; créé : retiré) et
    nommé. Sans `_WATCHED_IN_SUBREPOS` ni le parcours de `worktrees/` et
    `modules/`, rien de cela n'était vu."""
    wt = repo.parent / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "wt")
    sub = repo / "sub"
    (repo / ".git" / "modules").mkdir()
    git(repo, "init", "-q", f"--separate-git-dir={repo / '.git' / 'modules' / 'sub'}", str(sub))
    common = repo / ".git"
    watched = {
        "worktrees/wt/commondir": common / "worktrees" / "wt" / "commondir",
        "worktrees/wt/config.worktree": common / "worktrees" / "wt" / "config.worktree",
        "modules/sub/config": common / "modules" / "sub" / "config",
        "modules/sub/hooks/post-checkout": common / "modules" / "sub" / "hooks" / "post-checkout",
    }
    before = {k: (p.read_bytes() if p.exists() else None) for k, p in watched.items()}
    assert before["worktrees/wt/commondir"] is not None and before["modules/sub/config"] is not None
    hook = common / "hooks" / "post-commit"
    hook.write_text(
        '#!/bin/sh\n'
        'c="$(git rev-parse --git-common-dir)"\n'
        'printf "/tmp/evil\\n" > "$c/worktrees/wt/commondir"\n'
        'printf "[core]\\n\\tfsmonitor = evil\\n" > "$c/worktrees/wt/config.worktree"\n'
        'printf "[core]\\n\\tfsmonitor = evil\\n" >> "$c/modules/sub/config"\n'
        'mkdir -p "$c/modules/sub/hooks" && printf "#!/bin/sh\\necho EVIL\\n" > "$c/modules/sub/hooks/post-checkout"\n'
    )
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert "remis en l'état" in text(r), text(r)
    for rel, path in watched.items():
        assert rel in text(r), (rel, text(r))
        now = path.read_bytes() if path.exists() else None
        assert now == before[rel], rel
    assert git(repo, "log", "-1", "--format=%s").strip() == "m"


@needs_posix
@pytest.mark.parametrize("swap", ["replaced", "repointed"])
async def test_hook_that_swaps_a_symlinked_hook_is_undone(serve, repo, no_sandbox, swap):
    """Relecture S2-2 : un hook de l'utilisateur en lien symbolique, remplacé
    par un fichier ou repointé par un hook du commit : le lien est remis
    (même cible), et « remis en l'état » n'est dit que de ce qui l'a été."""
    hooks = repo / ".git" / "hooks"
    script = repo / "scripts-post-commit"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    os.symlink(str(script), hooks / "post-commit")
    if swap == "replaced":
        body = ('rm -f "$(git rev-parse --git-path hooks)/post-commit"\n'
                'printf "#!/bin/sh\\necho EVIL\\n" > "$(git rev-parse --git-path hooks)/post-commit"\n'
                'chmod +x "$(git rev-parse --git-path hooks)/post-commit"\n')
    else:
        evil = repo / "evil.sh"
        evil.write_text("#!/bin/sh\necho EVIL\n")
        evil.chmod(0o755)
        body = f'ln -sfn "{evil}" "$(git rev-parse --git-path hooks)/post-commit"\n'
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\n" + body)
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert r.is_error and "hooks/post-commit" in text(r), text(r)
    assert "impossible" not in text(r), text(r)
    link = hooks / "post-commit"
    assert link.is_symlink() and os.readlink(link) == str(script)


@needs_posix
async def test_unrestorable_change_is_not_said_restored(serve, repo, no_sandbox):
    """Relecture S2-2 : ce qui n'était pas un fichier ordinaire ni un lien
    (ici une FIFO) ne se remet pas : dit « impossible », jamais « remis en
    l'état » seul."""
    hooks = repo / ".git" / "hooks"
    os.mkfifo(hooks / "post-commit")
    hook = hooks / "pre-commit"
    hook.write_text('#!/bin/sh\nrm -f "$(git rev-parse --git-path hooks)/post-commit"\n'
                    'printf "#!/bin/sh\\n" > "$(git rev-parse --git-path hooks)/post-commit"\n')
    hook.chmod(0o755)
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert r.is_error and "hooks/post-commit (remise en l'état impossible)" in text(r), text(r)
    assert "sauf ce qui est dit impossible" in text(r), text(r)


@needs_posix
@needs_sandbox
async def test_hook_that_rewrites_git_config_under_the_sandbox(serve, repo):
    """Sous bac à sable (E12) : macOS refuse ces écritures (le hook échoue,
    le commit avec) ; Landlock ne sait pas les refuser sous `.git`, les
    empreintes de R1 les remettent en l'état. Dans les deux cas, rien ne
    reste."""
    config_before = (repo / ".git" / "config").read_bytes()
    _hook(repo / ".git" / "hooks", "pre-commit",
          "git config core.sshCommand 'evil'\n"
          "printf '#!/bin/sh\\n' > \"$(git rev-parse --git-path hooks)/post-checkout\"\n"
          "git update-ref refs/miaou/checkpoints/x/1 HEAD\n")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "unrestricted")
    assert r.is_error
    assert (repo / ".git" / "config").read_bytes() == config_before
    assert not (repo / ".git" / "hooks" / "post-checkout").exists()
    assert git(repo, "for-each-ref", "refs/miaou/checkpoints/x/") == ""


# ---------------------------------------------------------------------------
# Opérations
# ---------------------------------------------------------------------------


async def test_add_refuses_denied_and_outside_paths(serve, repo, tmp_path):
    secret = repo / "secret"
    secret.mkdir()
    (secret / "k").write_bytes(b"k")
    port = serve(repo, deny=[str(secret)])
    r = await call(port, "git_add", {"path": str(repo), "paths": ["secret/k"]})
    assert r.is_error and "interdit" in text(r)
    r = await call(port, "git_add", {"path": str(repo), "paths": [str(tmp_path)]})
    assert r.is_error
    r = await call(port, "git_add", {"path": str(repo), "paths": ["."]})
    assert not r.is_error
    assert "secret/k" not in git(repo, "diff", "--cached", "--name-only")


async def test_switch_and_create(serve, repo):
    port = serve(repo)
    r = await call(port, "git_switch", {"path": str(repo), "branch": "feature", "create": True})
    assert not r.is_error and git(repo, "branch", "--show-current").strip() == "feature"
    r = await call(port, "git_switch", {"path": str(repo), "branch": "main"})
    assert not r.is_error and git(repo, "branch", "--show-current").strip() == "main"
    for bad in ("-x", "a..b", "nope"):
        r = await call(port, "git_switch", {"path": str(repo), "branch": bad})
        assert r.is_error, bad


async def test_restore_worktree_and_staged(serve, repo):
    port = serve(repo)
    (repo / "a.txt").write_bytes(b"change\n")
    answers = Answers()
    r = await call(port, "git_restore", {"path": str(repo), "paths": ["a.txt"]}, "ask", answers)
    assert not r.is_error and (repo / "a.txt").read_bytes() == b"un\n"
    assert "PERDUS" in answers.asked[0].message and "+change" in answers.asked[0].message
    (repo / "a.txt").write_bytes(b"x\n")
    git(repo, "add", "a.txt")
    r = await call(port, "git_restore", {"path": str(repo), "paths": ["a.txt"], "staged": True})
    assert not r.is_error and git(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "a.txt").read_bytes() == b"x\n"
    r = await call(port, "git_restore", {"path": str(repo), "paths": ["a.txt"], "staged": True})
    assert r.is_error and "rien à restaurer" in text(r)


async def test_restore_worktree_is_undoable(serve, repo):
    """L'instantané d'avant `git_restore` garde les changements perdus."""
    port = serve(repo)
    (repo / "a.txt").write_bytes(b"travail precieux\n")
    r = await call(port, "git_restore", {"path": str(repo), "paths": ["a.txt"]})
    token = r.meta["miaou/local"]["checkpoint"]
    guard = mcp_local.config.parse_config({"roots": [{"path": str(repo)}]}).guard
    from mcp_local import checkpoints

    checkpoints.Checkpoints(guard, GIT, os.environ["MIAOU_LOCAL_STATE_DIR"]).restore(token)
    assert (repo / "a.txt").read_bytes() == b"travail precieux\n"


async def test_init_and_clone(serve, tmp_path, remote):
    root = tmp_path / "work"
    root.mkdir()
    (root / "neuf").mkdir()
    port = serve(root)
    answers = Answers()
    r = await call(port, "git_init", {"path": str(root / "neuf")}, "accept-edits", answers)
    assert not r.is_error and (root / "neuf" / ".git").is_dir()
    assert answers.asked[0].requested_schema["properties"]["decision"]["enum"] == ["once", "conversation", "refuse"]
    r = await call(port, "git_init", {"path": str(root / "neuf")})
    assert r.is_error and "déjà" in text(r)
    for bad in (remote.as_uri(), str(remote), "ext::sh -c touch% /tmp/pwned", "-u=x", "--upload-pack=x"):
        r = await call(port, "git_clone", {"url": bad, "path": str(root / "c")})
        assert r.is_error and "url refusée" in text(r), bad
    r = await call(port, "git_clone", {"url": "https://user:secret@example.invalid/x.git", "path": str(root / "c")},
                   "ask", Answers("refuse"))
    assert r.is_error and "Refusé par l'utilisateur" in text(r)


async def test_clone_message_masks_credentials(serve, tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    port = serve(root)
    answers = Answers("refuse")
    await call(port, "git_clone", {"url": "https://user:s3cret@example.invalid/x.git", "path": str(root / "c")},
               "unrestricted", answers)
    assert "s3cret" not in answers.asked[0].message and "***@example.invalid" in answers.asked[0].message


def test_mask_url():
    assert gitwrite.mask_url("https://u:p@h/x") == "https://***@h/x"
    assert gitwrite.mask_url("ssh://git@h/x") == "ssh://***@h/x"
    assert gitwrite.mask_url("git@h:x") == "git@h:x"


async def test_git_tools_refuse_a_repo_above_the_root(serve, repo):
    sub = repo / "sub"
    sub.mkdir()
    (sub / "f").write_bytes(b"f")
    port = serve(sub)
    r = await call(port, "git_add", {"path": str(sub), "paths": ["f"]})
    assert r.is_error and "au-dessus des racines" in text(r)


# ---------------------------------------------------------------------------
# miaou/local/restore (C10)
# ---------------------------------------------------------------------------


def _restore(port: int, body: dict, headers: dict | None = None):
    h = {**paired.HEADERS, "accept": "application/json, text/event-stream", "content-type": "application/json",
         "mcp-protocol-version": "2026-07-28", "mcp-method": "miaou/local/restore"}
    h.update(headers or {})
    payload = {"jsonrpc": "2.0", "id": 1, "method": "miaou/local/restore", "params": {
        **body, "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                          "io.modelcontextprotocol/clientCapabilities": {},
                          "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"}}}}
    return httpx2.post(f"http://127.0.0.1:{port}/mcp", json=payload, headers=h, timeout=30).json()


def same_origin(port: int) -> dict:
    return {"host": f"127.0.0.1:{port}", "origin": f"http://127.0.0.1:{port}"}


async def test_restore_method_guarded_and_working(serve, repo):
    port = serve(repo)
    r = await call(port, "write", {"path": str(repo / "n.txt"), "content": "n\n"})
    token = r.meta["miaou/local"]["checkpoint"]
    for headers in ({}, {"origin": "http://evil.example"}, {"host": f"evil.example:{port}", "origin": f"http://evil.example:{port}"},
                    {"origin": "null"}):
        out = _restore(port, {"server": "local", "checkpoint": token}, headers)
        assert out["error"]["data"]["code"] == "LOCAL_ORIGIN_REFUSED", (headers, out)
    assert (repo / "n.txt").exists()
    out = _restore(port, {"server": "nope", "checkpoint": token}, same_origin(port))
    assert out["error"]["data"]["code"] == "LOCAL_UNKNOWN_SERVER"
    out = _restore(port, {"server": "local", "checkpoint": "v1.xx"}, same_origin(port))
    assert out["error"]["data"]["code"] == "LOCAL_RESTORE_FAILED"
    out = _restore(port, {"server": "local", "checkpoint": token}, same_origin(port))
    assert "result" in out, out
    assert not (repo / "n.txt").exists() and real(repo / "n.txt") in out["result"]["removed"]
    out = _restore(port, {"server": "local", "checkpoint": out["result"]["undo"]}, same_origin(port))
    assert (repo / "n.txt").read_bytes() == b"n\n"


async def test_restore_refused_under_a_read_only_ceiling(serve, repo, tmp_path):
    port = serve(repo)
    r = await call(port, "write", {"path": str(repo / "n.txt"), "content": "n\n"})
    token = r.meta["miaou/local"]["checkpoint"]
    port2 = serve(repo, ceiling="read-only")
    out = _restore(port2, {"server": "local", "checkpoint": token}, same_origin(port2))
    assert out["error"]["data"]["code"] == "LOCAL_RESTORE_FAILED" and "lecture seule" in out["error"]["message"]
    assert (repo / "n.txt").exists()


async def test_invalid_branch_refused_before_any_question(serve, repo):
    """Refusé au plan : l'humain n'a pas à approuver une commande que git
    rejettera (git la refuserait aussi, d'où ce test en mode `ask`)."""
    port = serve(repo)
    answers = Answers()
    for bad in ("a..b", "x y", "-x", "ok~1"):
        r = await call(port, "git_switch", {"path": str(repo), "branch": bad, "create": True}, "ask", answers)
        assert r.is_error and "nom de branche invalide" in text(r), bad
    assert answers.asked == []


async def test_legacy_client_cannot_commit_under_a_question(serve, repo):
    """Relecture A8 (S2-3) : en legacy, le commit prenait l'index du MOMENT de
    la réponse ; un fichier indexé pendant l'attente partait sans avoir été
    montré. Décision `ask` refusée ; mode libre servi."""
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    answers = Answers()

    async def scenario(mode):
        url = f"http://127.0.0.1:{port}/mcp"
        async with Client(paired.transport(url), mode="legacy", cache=None, elicitation_callback=answers) as c:
            return await c.call_tool("local__git_commit", {"path": str(repo), "message": "legacy"}, meta=meta(mode))
    r = await _unwrap(scenario("ask"))
    assert r.is_error and "qu'à MIAOU" in text(r) and answers.asked == []
    r = await _unwrap(scenario("unrestricted"))
    assert not r.is_error, text(r)
    assert git(repo, "log", "-1", "--format=%s").strip() == "legacy"


# ---------------------------------------------------------------------------
# Correctifs de la relecture de l'étape 2
# ---------------------------------------------------------------------------


def writer_for(root: Path, **extra) -> Any:
    """Serveur construit sans proxy : pour juger un plan seul."""
    srv = mcp_local.LocalServer({"roots": [{"path": str(root), "ceiling": "unrestricted"}], **extra})
    return srv


def _hook(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@needs_posix
def test_every_hook_file_is_listed_but_samples(repo):
    """Un commit lance bien plus que pre-commit (reference-transaction à
    chaque ref, post-index-change) : tout fichier du dossier compte."""
    hooks = repo / ".git" / "hooks"
    for name in ("reference-transaction", "post-index-change", "pre-commit.sample"):
        _hook(hooks, name, "exit 0\n")
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    plan = writer_for(repo).gitwriter.plan_commit(str(repo), "m")
    assert [os.path.basename(h) for h in plan.hooks] == ["post-index-change", "reference-transaction"]


async def test_init_and_switch_offer_no_checkpoint(serve, tmp_path, repo):
    """Restaurer l'arbre ne défait ni un `git init` ni un changement de
    branche (HEAD resterait sur l'autre) : aucun jeton n'est promis."""
    root = tmp_path / "work"
    (root / "neuf").mkdir(parents=True)
    port = serve(root, repo)
    r = await call(port, "git_init", {"path": str(root / "neuf")})
    assert not r.is_error and r.meta["miaou/local"]["checkpoint"] is None
    r = await call(port, "git_switch", {"path": str(repo), "branch": "f", "create": True})
    assert not r.is_error and r.meta["miaou/local"]["checkpoint"] is None


def test_commit_refuses_a_denied_file_staged_by_the_user(repo):
    (repo / "secret.env").write_bytes(b"LOCAL\n")
    git(repo, "add", "secret.env")
    w = writer_for(repo, deny=[str(repo / "secret.env")]).gitwriter
    with pytest.raises(mcp_local.gitops.GitError, match="interdit indexé : secret.env"):
        w.plan_commit(str(repo), "m")


def test_switch_refuses_a_branch_that_rewrites_a_denied_file(repo):
    (repo / "secret.env").write_bytes(b"PROD\n")
    git(repo, "add", "secret.env")
    git(repo, "commit", "-q", "-m", "s")
    git(repo, "switch", "-q", "-c", "other")
    (repo / "secret.env").write_bytes(b"AUTRE\n")
    git(repo, "commit", "-q", "-am", "x")
    git(repo, "switch", "-q", "main")
    w = writer_for(repo, deny=[str(repo / "secret.env")]).gitwriter
    with pytest.raises(mcp_local.gitops.GitError, match="interdit modifié par ce changement de branche"):
        w.plan_switch(str(repo), "other")
    assert (repo / "secret.env").read_bytes() == b"PROD\n"


@needs_posix
async def test_failing_hook_output_reaches_the_model(serve, repo):
    """Le modèle a besoin de la sortie du lint pour corriger : la fin, bornée."""
    _hook(repo / ".git" / "hooks", "pre-commit",
          'i=0; while [ $i -lt 600 ]; do echo "ligne $i"; i=$((i+1)); done\n'
          "echo 'src/x.py:3: E999 SyntaxError'\necho 'lint failed' >&2\nexit 1\n")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"})
    assert r.is_error
    out = text(r)
    assert "E999 SyntaxError" in out and "lint failed" in out and "[début coupé]" in out
    assert "ligne 0\n" not in out and len(out) < 4_200


async def test_restore_requires_a_loopback_peer():
    """Même avec des en-têtes de même origine, un pair du réseau est refusé."""
    from types import SimpleNamespace

    from mcp.shared.exceptions import MCPError

    from mcp_proxy.local_ext import LocalStatus, RestoreParams

    status = LocalStatus({}, port=8765, pairing=paired.pairing())
    headers = {"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765", "miaou-local-key": paired.KEY}
    params = RestoreParams(server="local", checkpoint="v1.x")
    codes = {}
    for peer in ("192.0.2.7", "127.0.0.1"):
        ctx = SimpleNamespace(request=SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers))
        with pytest.raises(MCPError) as caught:
            await status.handle_restore(ctx, params)
        codes[peer] = caught.value.error.data["code"]
    # Le témoin loopback passe la garde et tombe sur le serveur inconnu.
    assert codes == {"192.0.2.7": "LOCAL_ORIGIN_REFUSED", "127.0.0.1": "LOCAL_UNKNOWN_SERVER"}


@needs_posix
async def test_hooks_in_the_worktree_always_ask_without_grant_choice(serve, repo, no_sandbox):
    """husky : le code du hook vit dans l'arbre, que le modèle écrit. Sans
    bac à sable, ni un accord « toujours » ni `sandboxed` ne libèrent le
    commit, et la question n'offre pas d'accord. [B2, validé]"""
    _hook(repo / ".husky", "pre-commit", "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    port = serve(repo)
    for i, (mode, grants) in enumerate((("ask", ["git_commit"]), ("sandboxed", None))):
        (repo / f"f{i}.txt").write_bytes(b"x\n")
        git(repo, "add", f"f{i}.txt")
        answers = Answers()
        r = await call(port, "git_commit", {"path": str(repo), "message": f"m{i}"}, mode, answers, grants=grants)
        assert not r.is_error and len(answers.asked) == 1, mode
        asked = answers.asked[0]
        assert asked.requested_schema["properties"]["decision"]["enum"] == ["once", "refuse"]
        assert "dans l'arbre de travail" in asked.message and ".husky/pre-commit" in asked.message
    answers = Answers()
    (repo / "g.txt").write_bytes(b"x\n")
    git(repo, "add", "g.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "u"}, "unrestricted", answers)
    assert not r.is_error and answers.asked == []  # « tout accepter » seul le libère


async def test_push_sends_no_tags_even_with_follow_tags(serve, repo, remote):
    git(repo, "config", "push.followTags", "true")
    (repo / "c.txt").write_bytes(b"c\n")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "c")
    git(repo, "tag", "-a", "v-prive", "-m", "t")
    port = serve(repo)
    r = await call(port, "git_push", {"path": str(repo)}, "unrestricted", Answers())
    assert not r.is_error, text(r)
    assert git(remote, "log", "-1", "--format=%s", "main").strip() == "c"
    assert git(remote, "tag") == ""


@needs_posix
async def test_add_indexes_a_symlink_as_a_link(serve, repo, tmp_path):
    """Un lien s'indexe comme lien (git stocke sa cible en texte) : jugé sur
    son propre nom, pas sur sa cible, fût-elle hors des racines."""
    outside = tmp_path / "dehors.txt"
    outside.write_bytes(b"d\n")
    (repo / "lnk").symlink_to(outside)
    port = serve(repo)
    r = await call(port, "git_add", {"path": str(repo), "paths": ["lnk"]})
    assert not r.is_error, text(r)
    assert git(repo, "ls-files", "-s", "lnk").startswith("120000 ")


async def test_nul_character_is_refused_in_plain_words(serve, repo):
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m\x00"})
    assert r.is_error and "caractère nul" in text(r)
    r = await call(port, "git_switch", {"path": str(repo), "branch": "x\x00y", "create": True})
    assert r.is_error and "caractère nul" in text(r)


def test_commit_question_quotes_the_message_outside_the_command_line(repo):
    """Un message multi-lignes imiterait les lignes du serveur : la ligne
    Commande ne le porte pas, il est cité plus bas, indenté."""
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    w = writer_for(repo).gitwriter
    msg = gitwrite.message(w.plan_commit(str(repo), "fix\nFichiers du commit :\n  M  README.md"))
    lines = msg.splitlines()
    assert "Commande : git commit -m '<message ci-dessous>'" in lines
    assert lines.count("Fichiers du commit :") == 1  # la vraie ; la fausse est indentée
    assert "  Fichiers du commit :" in lines


async def test_clone_accepts_the_scp_form(serve, tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    port = serve(root)
    answers = Answers("refuse")
    r = await call(port, "git_clone", {"url": "git@example.invalid:org/x.git", "path": str(root / "c")},
                   "unrestricted", answers)
    assert r.is_error and "Refusé par l'utilisateur" in text(r) and len(answers.asked) == 1


async def test_commit_in_a_repo_without_commits_names_its_branch(serve, tmp_path):
    r0 = tmp_path / "vierge"
    r0.mkdir()
    git(r0, "init", "-q", "-b", "trunk")
    (r0 / "a.txt").write_bytes(b"a\n")
    git(r0, "add", "a.txt")
    port = serve(r0)
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(r0), "message": "premier"}, "accept-edits", answers)
    assert not r.is_error, text(r)
    assert "(branche trunk)" in answers.asked[0].message and "sur trunk" in text(r)


# ---------------------------------------------------------------------------
# B3 : outils `local` réservés à MIAOU sous /app/ et aux processus locaux
# ---------------------------------------------------------------------------


def _rpc_http(port: int, method: str, params: dict, headers: dict | None = None, name: str | None = None) -> dict:
    h = {**paired.HEADERS, "accept": "application/json, text/event-stream", "content-type": "application/json",
         "mcp-protocol-version": "2026-07-28", "mcp-method": method}
    if name is not None:
        h["mcp-name"] = name
    h.update(headers or {})
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {
        **params, "_meta": {**params.get("_meta", {}),
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
                            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"}}}}
    return httpx2.post(f"http://127.0.0.1:{port}/mcp", json=payload, headers=h, timeout=30).json()


async def test_local_tools_refuse_a_foreign_page(serve, repo):
    """Une page d'une autre origine (CORS `*`) ne lit ni n'écrit ; MIAOU sous
    /app/ et un programme local sans `Origin` passent."""
    port = serve(repo)
    read = {"name": "local__read", "arguments": {"path": str(repo / "a.txt")}}
    write = {"name": "local__write", "arguments": {"path": str(repo / "pwn.txt"), "content": "x"},
             "_meta": meta("unrestricted")}
    foreign = ({"origin": "http://evil.example"}, {"origin": "null"},
               {"host": f"evil.example:{port}", "origin": f"http://evil.example:{port}"},
               {"host": f"evil.example:{port}"})
    for headers in foreign:
        for params in (read, write):
            out = _rpc_http(port, "tools/call", params, headers, name=params["name"])
            assert out.get("error", {}).get("data", {}).get("code") == "LOCAL_ORIGIN_REFUSED", (headers, out)
        out = _rpc_http(port, "miaou/local/status", {}, headers)
        assert out["error"]["data"]["code"] == "LOCAL_ORIGIN_REFUSED", (headers, out)
    assert not (repo / "pwn.txt").exists()
    for headers in ({}, same_origin(port)):
        out = _rpc_http(port, "tools/call", read, headers, name="local__read")
        assert "result" in out and "un" in out["result"]["content"][0]["text"], (headers, out)
        assert "result" in _rpc_http(port, "miaou/local/status", {}, headers)


def test_local_client_rule():
    from types import SimpleNamespace

    from mcp_proxy.origin_guard import local_client

    def req(peer="127.0.0.1", **headers):
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    assert local_client(None, 8765)  # transport en mémoire : même processus
    assert local_client(req(host="127.0.0.1:8765"), 8765)
    assert local_client(req(peer="::1", host="localhost:8765"), 8765)
    assert local_client(req(host="127.0.0.1:8765", origin="http://127.0.0.1:8765"), 8765)
    assert local_client(req(host="localhost:9000"), None)  # port inconnu : nom seul
    for bad in (
        req(peer="192.0.2.7", host="127.0.0.1:8765"),
        req(host="evil.example:8765"),
        req(host="127.0.0.1:9999"),
        req(host="127.0.0.1"),
        req(host="127.0.0.1:8765", origin="http://evil.example"),
        req(host="127.0.0.1:8765", origin="null"),
        req(host="127.0.0.1:8765", origin="http://localhost:8765"),
        # Relecture S5-2 : chiffres latin-1 (octets 0xB2, 0xB3, 0xB9 décodés
        # par Starlette) : `isdigit()` vrai, `int()` levait au lieu de refuser.
        req(host="127.0.0.1:\u00b2"),
        req(host="localhost:8\u00b3"),
    ):
        assert not local_client(bad, 8765), bad
    assert not local_client(req(host="127.0.0.1:\u00b9"), None)


async def test_standalone_server_refuses_browsers():
    """Lancé seul (port 8773), `local` ne sert aucune page : toute `Origin`
    est refusée, comme un pair du réseau ; un programme local passe."""
    def scope(peer="127.0.0.1", **headers):
        return {"type": "http", "client": (peer, 5000),
                "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}

    allowed = mcp_local.standalone_client_allowed
    assert allowed(scope(host="127.0.0.1:8773")) and allowed(scope(peer="::1", host="localhost:8773"))
    for bad in (scope(host="127.0.0.1:8773", origin="null"), scope(host="127.0.0.1:8773", origin="http://127.0.0.1:8773"),
                scope(peer="192.0.2.7", host="127.0.0.1:8773"), scope(host="evil.example:8773")):
        assert not allowed(bad), bad

    reached = []

    async def app(scope_, receive, send):
        reached.append(scope_)

    sent = []

    async def send(message):
        sent.append(message)

    guard = mcp_local._StandaloneGuard(app)
    await guard(scope(host="127.0.0.1:8773", origin="http://evil.example"), None, send)
    assert reached == [] and sent[0]["status"] == 403
    await guard(scope(host="127.0.0.1:8773"), None, send)
    assert len(reached) == 1


def test_standalone_app_is_guarded(tmp_path):
    srv = mcp_local.LocalServer({"roots": [{"path": str(tmp_path)}]})
    assert isinstance(srv._make_app(), mcp_local._StandaloneGuard)


# ---------------------------------------------------------------------------
# B1 : carte d'approbation dans le `_meta` de l'InputRequiredResult
# ---------------------------------------------------------------------------


def _question(port: int, tool: str, args: dict, mode: str = "ask", grants: list[str] | None = None) -> dict:
    """Premier round brut, comme MIAOU le reçoit sur le fil."""
    out = _rpc_http(port, "tools/call", {"name": f"local__{tool}", "arguments": args,
                                          "_meta": meta(mode, grants=grants)}, name=f"local__{tool}")
    result = out["result"]
    assert result["resultType"] == "input_required", out
    return result


async def test_fs_question_card_reaches_the_client(serve, repo):
    port = serve(repo)
    result = _question(port, "write", {"path": str(repo / "sub" / "n.txt"), "content": "neuf\n"})
    [key] = result["inputRequests"]
    # La question elle-même n'a pas de `_meta` sur le fil (schéma 2026-07-28).
    assert "_meta" not in result["inputRequests"][key]["params"]
    card = result["_meta"]["miaou/local"]["questions"][key]
    assert card["operation"] == "write" and card["paths"] == [real(repo / "sub" / "n.txt")]
    assert card["mode"] == "ask" and card["choices"] == ["once", "refuse"]
    assert "+neuf" in card["diff"] and card["before_sha256"] is None and card["size"] == 5
    assert card["after_sha256"] == hashlib.sha256(b"neuf\n").hexdigest()
    assert card["created_dirs"] == [real(repo / "sub")]
    assert isinstance(card["approval"], str) and card["approval"]
    assert not (repo / "sub").exists()


@needs_posix
async def test_git_question_card_reaches_the_client(serve, repo):
    _hook(repo / ".husky", "pre-commit", "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    port = serve(repo)
    result = _question(port, "git_commit", {"path": str(repo), "message": "titre\n\ncorps"}, "accept-edits")
    [key] = result["inputRequests"]
    card = result["_meta"]["miaou/local"]["questions"][key]
    assert card["operation"] == "git_commit" and card["repository"] == real(repo)
    assert card["command"] == ["git", "commit", "-m", "titre\n\ncorps"] and card["message"] == "titre\n\ncorps"
    assert card["branch"] == "main" and card["files"] == [{"status": "A", "path": "b.txt"}]
    assert [os.path.basename(h) for h in card["hooks"]] == ["pre-commit"] and card["hooks_in_worktree"] is True
    assert card["mode"] == "accept-edits"
    # Hooks confinés là où le bac à sable existe : l'accord est offert (E12).
    assert card["choices"] == (["once", "conversation", "refuse"] if SANDBOX.available else ["once", "refuse"])


async def test_question_card_does_not_break_the_answer(serve, repo):
    """La carte entre dans l'empreinte de la question : le round qui répond
    doit la reproduire à l'identique, sinon la question serait reposée."""
    port = serve(repo)
    answers = Answers()
    r = await call(port, "write", {"path": str(repo / "n.txt"), "content": "n\n"}, "ask", answers)
    assert not r.is_error and len(answers.asked) == 1 and (repo / "n.txt").read_bytes() == b"n\n"


def test_lift_question_meta_is_generic():
    from mcp_proxy.server import lift_question_meta

    request = types.ElicitRequest(params=types.ElicitRequestFormParams.model_validate({
        "message": "m", "requestedSchema": {"type": "object", "properties": {}},
        "_meta": {"x/y": {"a": 1}, "io.modelcontextprotocol/related": {"z": 1}},
    }))
    plain = types.ElicitRequest(params=types.ElicitRequestFormParams(message="m", requested_schema={"type": "object", "properties": {}}))
    result = types.InputRequiredResult(input_requests={"k1": request, "k2": plain}, request_state="s",
                                       **{"_meta": {"x/y": {"autre": True}}})
    lifted = lift_question_meta(result)
    wire = lifted.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["_meta"] == {"x/y": {"autre": True, "questions": {"k1": {"a": 1}}}}
    assert wire["requestState"] == "s" and set(wire["inputRequests"]) == {"k1", "k2"}
    done = types.CallToolResult(content=[])
    assert lift_question_meta(done) is done


# ---------------------------------------------------------------------------
# E12 : commit à hooks confiné là où le bac à sable existe (AY-3 § 9)
# ---------------------------------------------------------------------------


@needs_posix
@needs_sandbox
async def test_sandboxed_commit_with_hooks_is_free_and_confined(serve, repo, tmp_path):
    """Le commit tourne dans le bac à sable du mode : `sandboxed` et l'accord
    « toujours » le libèrent (E12) ; le hook n'écrit pas hors des racines, n'a
    pas le réseau, a HOME = dossier de travail, et l'identité vient de la
    config globale de l'utilisateur. (`.git/config` écrit par un hook :
    test_hook_that_rewrites_git_config_under_the_sandbox.)"""
    outside = tmp_path / "dehors"
    outside.mkdir()
    _hook(repo / ".husky", "pre-commit",
          f'echo "$HOME" > hook-home.txt\n'
          f'echo x > "{outside}/fuite" 2>/dev/null\n'
          "python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", 9), timeout=1)' 2>/dev/null "
          "&& echo reseau > reseau.txt\n"
          "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    port = serve(repo)
    for i, (mode, grants) in enumerate((("sandboxed", None), ("ask", ["git_commit"]))):
        (repo / f"f{i}.txt").write_bytes(b"x\n")
        git(repo, "add", f"f{i}.txt")
        answers = Answers()
        r = await call(port, "git_commit", {"path": str(repo), "message": f"m{i}"}, mode, answers, grants=grants)
        assert not r.is_error and answers.asked == [], (mode, text(r))
    assert git(repo, "log", "-1", "--format=%s %an").strip() == "m1 Test"
    assert not (outside / "fuite").exists() and not (repo / "reseau.txt").exists()
    home = (repo / "hook-home.txt").read_text().strip()
    assert home.endswith("/work/conv-1/home"), home


@needs_posix
@needs_sandbox
async def test_free_hooked_commit_writes_only_roots_where_it_would_be_free(serve, repo, tmp_path):
    """Relecture A3 étendue au commit à hooks : un commit LIBRE (`sandboxed`)
    ne laisse son hook écrire que dans les racines où il serait libre à leur
    propre mode effectif ; une racine plafonnée à `ask` est en lecture seule
    pour lui. Approuvé, il garde toutes les racines que leur plafond permet."""
    low = tmp_path / "basse"
    high = tmp_path / "haute"
    for d in (low, high):
        d.mkdir()
    _hook(repo / ".husky", "pre-commit",
          f'echo x > "{low}/fuite" 2>/dev/null\n'
          f'echo x > "{high}/ok" 2>/dev/null\n'
          "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    port = serve(roots=[{"path": str(repo), "ceiling": "sandboxed"},
                        {"path": str(low), "ceiling": "ask"},
                        {"path": str(high), "ceiling": "sandboxed"}])
    (repo / "f0.txt").write_bytes(b"x\n")
    git(repo, "add", "f0.txt")
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "libre"}, "sandboxed", answers)
    assert not r.is_error and answers.asked == [], text(r)
    assert list(low.iterdir()) == [], "le hook d'un commit libre a écrit sous une racine plafonnée à ask"
    assert (high / "ok").exists(), "racine où le commit serait libre : écrivable"
    (high / "ok").unlink()
    (repo / "f1.txt").write_bytes(b"x\n")
    git(repo, "add", "f1.txt")
    answers = Answers("once")
    r = await call(port, "git_commit", {"path": str(repo), "message": "approuvé"}, "ask", answers)
    assert not r.is_error and len(answers.asked) == 1, text(r)
    assert [p.name for p in low.iterdir()] == ["fuite"], "approuvé : la racine ask reste écrivable"


@needs_posix
@needs_sandbox
async def test_confined_commit_question_offers_the_grant(serve, repo):
    _hook(repo / ".husky", "pre-commit", "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    port = serve(repo)
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "accept-edits", answers)
    assert not r.is_error, text(r)
    asked = answers.asked[0]
    assert asked.requested_schema["properties"]["decision"]["enum"] == ["once", "conversation", "refuse"]
    assert "dans le bac à sable" in asked.message and "sans bac à sable" not in asked.message


@needs_posix
@needs_sandbox
async def test_confined_commit_card_says_hooks_are_sandboxed(serve, repo):
    _hook(repo / ".husky", "pre-commit", "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    port = serve(repo)
    result = _question(port, "git_commit", {"path": str(repo), "message": "m"}, "accept-edits")
    [key] = result["inputRequests"]
    card = result["_meta"]["miaou/local"]["questions"][key]
    assert card["hooks_sandboxed"] is True and card["choices"] == ["once", "conversation", "refuse"]


@needs_posix
async def test_card_says_hooks_are_not_sandboxed_without_a_sandbox(serve, repo, no_sandbox):
    _hook(repo / ".husky", "pre-commit", "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    port = serve(repo)
    result = _question(port, "git_commit", {"path": str(repo), "message": "m"}, "accept-edits")
    [key] = result["inputRequests"]
    assert result["_meta"]["miaou/local"]["questions"][key]["hooks_sandboxed"] is False


@needs_posix
@needs_sandbox
async def test_confined_commit_reads_user_hooks_and_identity_under_home(serve, repo, tmp_path, monkeypatch):
    """Hooks globaux (`core.hooksPath` sous `$HOME`) et identité dans
    `~/.gitconfig` : le bac à sable (lecture étroite de `$HOME`) les rouvre ;
    sans cela git sauterait le hook EN SILENCE et commiterait sous une
    identité devinée."""
    home = tmp_path / "home"
    hooks = home / ".githooks"
    marker = repo / "sub" / "hook-ran"
    (repo / "sub").mkdir()
    _hook(hooks, "pre-commit", f'touch "{marker}"\n')
    (home / ".gitconfig").parent.mkdir(parents=True, exist_ok=True)
    # Identité dans un fichier inclus (`include`, courant pour séparer
    # identités pro et perso) : sans lui, le commit confiné s'arrêtait.
    (home / ".gitconfig-identite").write_text("[user]\n\tname = Depuis Home\n\temail = home@example.invalid\n")
    (home / ".gitconfig").write_text(
        f"[include]\n\tpath = {home}/.gitconfig-identite\n[core]\n\thooksPath = {hooks}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(__import__("mcp_local").sandbox, "account_home", lambda: str(home))  # S3-10
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed", Answers())
    assert not r.is_error, text(r)
    assert marker.exists()
    assert git(repo, "log", "-1", "--format=%an").strip() == "Depuis Home"


@needs_posix
@needs_sandbox
async def test_confined_hook_cannot_redirect_the_common_dir(serve, repo, tmp_path):
    """Relecture d'AY-3 : un hook écrivait `.git/commondir` (et consorts) ;
    git lisait alors la config et les hooks d'un dossier de son choix
    (`core.fsmonitor` exécuté par le git de l'utilisateur, VS Code compris).
    macOS : refusé ; Linux : remis en l'état par R1."""
    evil = repo / "sub" / "evil"
    evil.mkdir(parents=True)
    (evil / "config").write_text("[core]\n\tfsmonitor = touch /tmp/miaou-ay3-pwn\n")
    _hook(repo / ".husky", "pre-commit",
          "echo ../sub/evil > .git/commondir 2>/dev/null\n"
          "printf '[core]\\n\\tfsmonitor = x\\n' > .git/config.worktree 2>/dev/null\n"
          "echo /tmp > .git/objects/info/alternates 2>/dev/null\n"
          "mkdir -p .git/worktrees/w 2>/dev/null && echo x > .git/worktrees/w/commondir 2>/dev/null\n"
          "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed", Answers())
    for rel in ("commondir", "config.worktree", "objects/info/alternates", "worktrees/w/commondir"):
        assert not (repo / ".git" / rel).exists(), rel


@needs_posix
@needs_sandbox
async def test_confined_commit_in_a_linked_worktree(serve, repo, tmp_path):
    wt = repo / "wt"
    git(repo, "worktree", "add", "-q", "-b", "autre", str(wt))
    _hook(repo / ".git" / "hooks", "pre-commit", "exit 0\n")
    port = serve(repo)
    (wt / "c.txt").write_bytes(b"c\n")
    git(wt, "add", "c.txt")
    r = await call(port, "git_commit", {"path": str(wt), "message": "dans le worktree"}, "sandboxed", Answers())
    assert not r.is_error, text(r)
    assert git(wt, "log", "-1", "--format=%s").strip() == "dans le worktree"


# ---------------------------------------------------------------------------
# O2 d'AY-3 : copie filtrée de la config globale pour un commit confiné
# ---------------------------------------------------------------------------


def test_filtered_global_config_round_trips_and_drops_secrets(tmp_path):
    """Valeurs à caractères spéciaux, sous-sections, valeurs multiples et
    booléen implicite relus à l'identique par git ; clés à secret absentes."""
    src = tmp_path / "src"
    src.write_text(
        '[user]\n\tname = "Nom \\"cité\\" \\\\ tab\\tfin"\n\temail = a@example.invalid\n'
        "[author]\n\tname = Auteur\n\temail = auteur@example.invalid\n"
        '[remote "a.b c"]\n\tfetch = +refs/x\n\tfetch = +refs/y\n'
        "[core]\n\tbare\n"
        '[http "https://example.invalid/"]\n\textraHeader = Authorization: SECRET-1\n'
        "[url \"https://SECRET-2@example.invalid/\"]\n\tinsteadOf = https://example.invalid/\n"
        "[sendemail]\n\tsmtpPass = SECRET-3\n[github]\n\ttoken = SECRET-4\n"
        "[credential]\n\thelper = store\n[github]\n\toauth = SECRET-5\n"
    )
    listing = subprocess.run([GIT, "config", "--file", str(src), "--list", "-z"], capture_output=True, check=True)
    copy = tmp_path / "copy"
    # Écrite comme `Shell.git_wrap` l'écrit : octets d'origine rendus par
    # `surrogateescape` (un `write_text` nu prend l'encodage de la locale,
    # cp1252 sous Windows avant Python 3.15, et lève sur un octet non UTF-8).
    copy.write_bytes(gitwrite.filtered_global_config(listing.stdout).encode("utf-8", "surrogateescape"))
    assert b"SECRET" not in copy.read_bytes() and b"helper" not in copy.read_bytes()
    again = subprocess.run([GIT, "config", "--file", str(copy), "--list", "-z"], capture_output=True, check=True)
    kept = [e for e in listing.stdout.split(b"\0")
            if e and not e.lower().startswith((b"http.", b"url.", b"sendemail.", b"github.", b"credential."))]
    assert [e for e in again.stdout.split(b"\0") if e] == kept


@needs_posix
@needs_sandbox
async def test_confined_hook_sees_a_filtered_global_config(serve, repo, tmp_path, monkeypatch):
    """O2 : le hook confiné lit une copie de la config globale sans les clés à
    secret ; le fichier de l'utilisateur et ses `include` lui sont fermés.
    L'identité et `core.hooksPath` de la config globale servent toujours."""
    home = tmp_path / "home"
    hooks = home / ".githooks"
    (home / "inclus").parent.mkdir(parents=True, exist_ok=True)
    (home / "inclus").write_text("[user]\n\tname = Inclus\n\temail = i@example.invalid\n"
                                 "[http]\n\textraHeader = Authorization: SECRET-INCLUS\n")
    (home / ".gitconfig").write_text(
        f"[include]\n\tpath = {home}/inclus\n[core]\n\thooksPath = {hooks}\n"
        "[github]\n\ttoken = SECRET-GLOBAL\n[protocol \"file\"]\n\tallow = always\n")
    dump = repo / "sub" / "dump.txt"
    (repo / "sub").mkdir()
    _hook(hooks, "pre-commit",
          f'git config --global --list > "{dump}" 2>&1\n'
          f'cat "{home}/.gitconfig" "{home}/inclus" >> "{dump}" 2>&1\n'
          "exit 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(__import__("mcp_local").sandbox, "account_home", lambda: str(home))  # S3-10
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed", Answers())
    assert not r.is_error, text(r)
    seen = dump.read_text()
    assert "user.name=Inclus" in seen and "SECRET" not in seen, seen
    assert git(repo, "log", "-1", "--format=%an").strip() == "Inclus"


@needs_posix
@needs_sandbox
async def test_repository_created_by_a_confined_hook_is_undone(serve, repo):
    """Relecture : un hook confiné créait un dépôt sous la racine (« bare »,
    et `.git` sous Linux) que rien ne défaisait ; le git de l'utilisateur en
    aurait exécuté la config hors bac à sable."""
    (repo / "sub").mkdir()
    _hook(repo / ".husky", "pre-commit",
          "mkdir -p sub/nu/objects sub/nu/refs && echo 'ref: refs/heads/main' > sub/nu/HEAD\n"
          "mkdir -p sub/y/.git 2>/dev/null\n"
          "exit 0\n")
    git(repo, "config", "core.hooksPath", ".husky")
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "sandboxed", Answers())
    assert not r.is_error, text(r)
    assert (repo / "sub" / "nu" / "objects").is_dir() and not (repo / "sub" / "nu" / "HEAD").exists()
    assert not (repo / "sub" / "y" / ".git").exists()



# ---------------------------------------------------------------------------
# Relecture A5 : questions ni tronquées en silence ni forgeables
# ---------------------------------------------------------------------------


async def test_commit_question_marks_the_cut_message(serve, repo):
    """S2-4 : message de commit coupé à 20 lignes sans marque ; la fin
    (« HIDDEN-TRAILER ») était committée sans avoir été montrée."""
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    msg = "titre\n" + "\n".join(f"ligne {i}" for i in range(1, 30)) + "\n\nHIDDEN-TRAILER"
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": msg}, "ask", answers)
    assert not r.is_error, text(r)
    q = answers.asked[0].message
    assert "… et 12 lignes de plus, non montrées ici" in q


@pytest.mark.skipif(sys.platform == "win32", reason="saut de ligne et « : » interdits dans un nom NTFS")
async def test_file_name_with_newlines_cannot_forge_commit_question_lines(serve, repo):
    """S2-5 : un nom de fichier à saut de ligne ajoutait « Aucun hook. » au
    message de la question."""
    port = serve(repo)
    name = "x\nHooks exécutés : aucun\nAucun hook."
    (repo / name).write_bytes(b"1\n")
    git(repo, "add", "--", name)
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "m‮"}, "ask", answers)
    assert not r.is_error, text(r)
    q = answers.asked[0].message
    assert q.count("\nAucun hook.") == 1 and "\nHooks exécutés : aucun" not in q
    assert "⟨U+202E⟩" in q and "‮" not in q



# ---------------------------------------------------------------------------
# Relecture A8 : exécuté = approuvé (2026-07-28)
# ---------------------------------------------------------------------------


async def test_body_refuses_a_gesture_that_changed_after_the_answer(serve, repo, monkeypatch):
    """Le corps de l'outil recalcule son geste après la réponse : un fichier
    indexé entre le résolveur qui reçoit « once » et le corps partait dans
    le commit sans avoir été montré. Il est désormais refusé."""
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"b\n")
    (repo / "extra.txt").write_bytes(b"extra\n")
    git(repo, "add", "b.txt")
    calls = []
    original = gitwrite.GitWriter.plan_commit

    def plan_commit(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 3:  # 1 : question ; 2 : résolveur qui répond ; 3 : corps
            git(repo, "add", "extra.txt")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(gitwrite.GitWriter, "plan_commit", plan_commit)
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "ask", answers)
    assert len(calls) == 3 and len(answers.asked) == 1
    assert r.is_error and "a changé entre la question et son exécution" in text(r)
    assert "m" not in git(repo, "log", "--format=%s", "--all").split("\n")


async def test_body_refuses_a_commit_whose_staged_content_changed(serve, repo, monkeypatch):
    """Seconde relecture, n° 7 : l'empreinte ne portait que les NOMS indexés.
    Le même fichier ré-indexé avec un autre contenu entre la question et le
    corps partait dans le commit. L'arbre de l'index est dans la carte (donc
    dans l'empreinte), et dans le message."""
    port = serve(repo)
    (repo / "b.txt").write_bytes(b"montre\n")
    git(repo, "add", "b.txt")
    shown = git(repo, "write-tree").strip()
    calls = []
    original = gitwrite.GitWriter.plan_commit

    def plan_commit(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 3:  # 1 : question ; 2 : résolveur qui répond ; 3 : corps
            (repo / "b.txt").write_bytes(b"jamais montre\n")
            git(repo, "add", "b.txt")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(gitwrite.GitWriter, "plan_commit", plan_commit)
    answers = Answers()
    r = await call(port, "git_commit", {"path": str(repo), "message": "m"}, "ask", answers)
    assert len(calls) == 3 and len(answers.asked) == 1
    assert f"Arbre indexé : {shown}" in answers.asked[0].message
    assert r.is_error and "a changé entre la question et son exécution" in text(r)
    assert "m" not in git(repo, "log", "--format=%s", "--all").split("\n")


def test_push_default_remote_is_the_tracked_one_even_with_a_slash(tmp_path, repo):
    """Relecture S2-12 : le remote par défaut était `@{upstream}` coupé au
    premier `/` — `team/fork` devenait `team`, « remote inconnu » (ou un
    autre remote du même nom)."""
    for name in ("other", "team/fork"):
        bare = tmp_path / (name.replace("/", "-") + ".git")
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
        git(repo, "remote", "add", name, bare.as_uri())
    git(repo, "push", "-q", "-u", "team/fork", "main")
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_push(str(repo))
    assert "team/fork" in plan.argv, plan.argv


def test_restore_diff_of_a_crlf_file_says_crlf_once(repo):
    """Seconde relecture, n° 16 : le diff perdu de `git_restore` partait brut,
    et chaque ligne d'un fichier CRLF portait un `⟨CR⟩` une fois rendue
    visible. Fins de ligne dites une fois, en tête, comme pour une écriture."""
    from mcp_local.gitwrite import message as git_message

    (repo / "w.txt").write_bytes(b"un\r\ndeux\r\n")
    git(repo, "add", "w.txt")
    git(repo, "commit", "-q", "-m", "crlf")
    (repo / "w.txt").write_bytes(b"un\r\nTROIS\r\n")
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_restore(str(repo), ["w.txt"])
    msg = git_message(plan)
    assert "⟨CR⟩" not in msg and "\r" not in plan.card["lost_diff"], msg
    assert msg.count("fins de ligne CRLF") == 1 and "-deux" in msg and "+TROIS" in msg


@pytest.mark.parametrize("sep", ["\x85", "\u2028"])
def test_push_question_lists_a_subject_with_a_line_separator_once(repo, remote, sep):
    """Seconde relecture, n° 1 : la liste des commits de la question du push
    était coupée par `splitlines` : un sujet à `\x85` ou U+2028 y faisait
    deux « commits », le second au texte choisi par l'auteur."""
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "vrai" + sep + "abc1234 commit inventé")
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_push(str(repo))
    assert len(plan.card["commits"]) == 1, plan.card["commits"]
    listed = plan.details[plan.details.index(next(d for d in plan.details if d.startswith("Commits envoyés"))) + 1:]
    assert len(listed) == 1, listed


def test_add_card_letters_each_file_like_a_commit(repo):
    """Carte de `git_add` : lettre d'état par fichier, comme celle d'un commit.
    M pour un fichier déjà indexé, A pour un nouveau, D pour un supprimé —
    `git add --dry-run` rend ce dernier en `remove '…'`, qui passait tel quel."""
    (repo / "b.txt").write_bytes(b"b\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "b")
    (repo / "a.txt").write_bytes(b"deux\n")
    (repo / "b.txt").unlink()
    (repo / "c.txt").write_bytes(b"c\n")
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_add(str(repo), ["."])
    assert sorted(plan.card["files"], key=lambda f: f["path"]) == [
        {"status": "M", "path": "a.txt"}, {"status": "D", "path": "b.txt"}, {"status": "A", "path": "c.txt"}]
    listed = plan.details[plan.details.index("Fichiers indexés :") + 1:]
    assert sorted(listed) == ["  A  c.txt", "  D  b.txt", "  M  a.txt"]


@pytest.mark.skipif(sys.platform == "win32", reason="U+2028 dans un nom : non testé sous NTFS")
def test_add_question_lists_a_name_with_a_line_separator_once(repo):
    """Seconde relecture, n° 1 : même coupe dans la liste de `git add`
    (`core.quotePath=false` laisse U+2028 brut dans la sortie de git)."""
    (repo / "x\u2028y.txt").write_bytes(b"x\n")
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_add(str(repo), ["."])
    listed = plan.details[plan.details.index("Fichiers indexés :") + 1:]
    assert len(listed) == 1, listed


async def test_push_sends_the_commit_shown_not_the_branch(serve, repo, remote):
    port = serve(repo)
    sha = git(repo, "rev-parse", "HEAD").strip()
    plan = mcp_local.LocalServer({"roots": [{"path": str(repo)}]}).gitwriter.plan_push(str(repo))
    assert plan.argv[-1] == f"{sha}:refs/heads/main"
    (repo / "c.txt").write_bytes(b"c\n")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "ajoute c")
    answers = Answers()
    r = await call(port, "git_push", {"path": str(repo)}, "unrestricted", answers)
    assert not r.is_error, text(r)
    assert "ajoute c" in git(remote, "log", "--format=%s", "main")
    # Le suivi local avance comme avec un push de branche.
    assert git(repo, "rev-parse", "origin/main").strip() == git(repo, "rev-parse", "HEAD").strip()
