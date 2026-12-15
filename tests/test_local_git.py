"""Outils `git` du serveur `local` (lot AY-1), sur des dépôts jetables, config
git de l'utilisateur neutralisée. Preuves de sécurité : rien de la config du
dépôt ne s'exécute (fsmonitor, pager, diff externe, textconv), `git_status`
ne réécrit pas l'index, une révision n'est jamais prise pour une option."""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import mcp_local  # noqa: E402
from mcp_local import fsops  # noqa: E402
from mcp_local.gitops import GitError  # noqa: E402
from tests.proxy_client import call_tool  # noqa: E402

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="git absent")


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.invalid")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "src" / "a.txt").write_text("one\ntwo\n")
    (root / "notes.md").write_text("# notes\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first")
    (root / "src" / "a.txt").write_text("one\ntwo\nthree\n")
    git(root, "commit", "-qam", "second")
    git(root, "tag", "v1")
    return root


def tools(*roots: Path):
    s = mcp_local.LocalServer({"roots": [{"path": str(r)} for r in roots]})
    return s, s.gittools


def _text(result) -> str:
    return result.content[0].text


# ---------------------------------------------------------------------------
# Rien de la config du dépôt ne s'exécute
# ---------------------------------------------------------------------------


def _witness(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """Script qui, s'il s'exécute, crée `<name>.ran` ; rend (script, témoin)."""
    mark = tmp_path / f"{name}.ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\ntouch '{mark.as_posix()}'\ncat\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, mark


def test_repo_config_never_runs(repo, tmp_path):
    marks = []
    for key in ("core.fsmonitor", "core.pager", "diff.external", "diff.witness.textconv",
                "pager.log", "pager.diff", "pager.show"):
        script, mark = _witness(tmp_path, key.replace(".", "_"))
        git(repo, "config", key, script.as_posix())
        marks.append(mark)
    (repo / ".gitattributes").write_text("*.txt diff=witness\n")
    (repo / "src" / "a.txt").write_text("changed\n")
    s, t = tools(repo)
    t.status(str(repo))
    t.diff(str(repo))
    t.diff(str(repo), base="HEAD~1", target="HEAD")
    t.log(str(repo), patch=True)
    t.show_rev(str(repo), "HEAD")
    t.show_rev(str(repo), "HEAD", file="src/a.txt")
    t.blame(str(repo / "src" / "a.txt"))
    ran = [m.name for m in marks if m.exists()]
    assert ran == []


def test_repo_config_would_run_without_the_neutralization(repo, tmp_path):
    """Témoin du témoin : le même dépôt, interrogé par un git ordinaire, lance
    bien le diff externe — sans quoi le test précédent ne prouverait rien."""
    script, mark = _witness(tmp_path, "plain_external")
    git(repo, "config", "diff.external", script.as_posix())
    (repo / "src" / "a.txt").write_text("changed\n")
    subprocess.run([GIT, "-C", str(repo), "diff"], capture_output=True)
    assert mark.exists()


def test_status_does_not_rewrite_the_index(repo):
    index = repo / ".git" / "index"
    # Fichier touché sans changement de contenu : l'entrée d'index est périmée,
    # un `git status` ordinaire la rafraîchirait en réécrivant l'index.
    st = (repo / "notes.md").stat()
    os.utime(repo / "notes.md", (st.st_atime + 100, st.st_mtime + 100))
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    s, t = tools(repo)
    t.status(str(repo))
    mcp_local.miaou_local_status(s.mcp)
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    subprocess.run([GIT, "-C", str(repo), "status"], capture_output=True, check=True)
    assert index.read_bytes() != before[0], "témoin : un status ordinaire réécrit l'index"


# ---------------------------------------------------------------------------
# Révisions et chemins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rev", ["--output=/tmp/x", "-p", "", "nope", "HEAD:src"])
def test_bad_revisions_are_refused(repo, rev):
    _, t = tools(repo)
    with pytest.raises(GitError):
        t.show_rev(str(repo), rev)


def test_revision_option_through_mcp_is_a_tool_error(repo, tmp_path):
    s, _ = tools(repo)
    target = tmp_path / "written"
    result = await_call(s, "git_log", {"path": str(repo), "rev": f"--output={target}"})
    assert result.is_error and not target.exists()


def await_call(s, name, args):
    import asyncio

    return asyncio.run(call_tool(s.mcp, name, args))


def test_range(repo):
    _, t = tools(repo)
    out = t.log(str(repo), rev="HEAD~1..HEAD")
    assert "second" in out and "first" not in out
    with pytest.raises(GitError):
        t.log(str(repo), rev="HEAD~1..-x")


def test_repo_above_the_root_is_refused(repo):
    _, t = tools(repo / "src")
    with pytest.raises(GitError, match="au-dessus des racines"):
        t.status(str(repo / "src"))


def test_not_a_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    _, t = tools(plain)
    with pytest.raises(GitError, match="pas dans un dépôt"):
        t.status(str(plain))


def test_pathspec_outside_repo_refused(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _, t = tools(repo, other)
    with pytest.raises(GitError, match="hors du dépôt"):
        t.diff(str(repo), paths=[str(other)])


def test_git_dir_is_refused_as_path(repo):
    _, t = tools(repo)
    with pytest.raises(Exception, match=r"\.git"):
        t.status(str(repo / ".git"))


# ---------------------------------------------------------------------------
# Sorties
# ---------------------------------------------------------------------------


def test_status_sections(repo):
    (repo / "src" / "a.txt").write_text("x\n")
    (repo / "new.txt").write_text("n\n")
    (repo / "notes.md").write_text("staged\n")
    git(repo, "add", "notes.md")
    _, t = tools(repo)
    out = t.status(str(repo / "src"))
    real = fsops.show(os.path.realpath(repo))
    assert f"Dépôt : {real}" in out
    assert "Branche : main, sans amont" in out
    assert f"modifié  {real}/notes.md" in out.split("Modifiés")[0]
    assert f"{real}/src/a.txt" in out.split("Modifiés")[1]
    assert f"{real}/new.txt" in out.split("Non suivis")[1]


def test_status_upstream_and_operation(repo, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    (clone / "c.txt").write_text("c\n")
    git(clone, "add", ".")
    git(clone, "commit", "-qm", "local")
    _, t = tools(clone)
    out = t.status(str(clone))
    assert "amont origin/main (en avance de 1, en retard de 0)" in out
    git(clone, "checkout", "-qb", "side", "HEAD~1")
    (clone / "c.txt").write_text("other\n")
    git(clone, "add", ".")
    git(clone, "commit", "-qm", "side")
    subprocess.run([GIT, "-C", str(clone), "merge", "main"], capture_output=True)
    out = t.status(str(clone))
    assert "Opération en cours : merge" in out
    assert "En conflit (1)" in out


def test_diff_variants(repo):
    _, t = tools(repo)
    (repo / "src" / "a.txt").write_text("one\nTWO\nthree\n")
    out = t.diff(str(repo))
    assert "-two" in out and "+TWO" in out and "index → arbre de travail" in out
    assert t.diff(str(repo), staged=True).endswith("(sortie vide)")
    git(repo, "add", ".")
    assert "+TWO" in t.diff(str(repo), staged=True)
    out = t.diff(str(repo), base="v1~1", target="v1")
    assert "+three" in out
    with pytest.raises(GitError, match="target exige base"):
        t.diff(str(repo), target="HEAD")
    assert t.diff(str(repo), paths=[str(repo / "notes.md")]).endswith("(sortie vide)")


def test_diff_pagination(repo, monkeypatch):
    (repo / "big.txt").write_text("".join(f"l{i}\n" for i in range(400)))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "big")
    monkeypatch.setattr(fsops, "READ_CAP", 300)
    _, t = tools(repo)
    out = t.show_rev(str(repo), "HEAD")
    assert "reprendre à line_start=" in out
    n = int(out.rsplit("line_start=", 1)[1].rstrip("]"))
    nxt = t.show_rev(str(repo), "HEAD", line_start=n)
    assert f"à partir de la ligne {n}" in nxt


def test_log(repo):
    _, t = tools(repo)
    out = t.log(str(repo))
    lines = out.splitlines()
    assert lines[1].endswith("Test — second") and lines[2].endswith("Test — first")
    assert len(t.log(str(repo), max_count=0).splitlines()) == 2  # borné à 1
    assert "+three" in t.log(str(repo), patch=True, max_count=1)
    assert "second" not in t.log(str(repo), paths=[str(repo / "notes.md")])


def test_show_file_at_revision(repo):
    _, t = tools(repo)
    out = t.show_rev(str(repo), "HEAD~1", file="src/a.txt")
    assert out.splitlines()[1:] == ["1\tone", "2\ttwo"]
    out = t.show_rev(str(repo), "HEAD~1", file=str(repo / "src" / "a.txt"))
    assert "2 lignes" in out
    with pytest.raises(GitError, match="absent"):
        t.show_rev(str(repo), "HEAD", file="nope.txt")
    with pytest.raises(Exception, match=r"\.git"):
        t.show_rev(str(repo), "HEAD", file=".git/config")


def test_blame(repo):
    _, t = tools(repo)
    out = t.blame(str(repo / "src" / "a.txt"), 2, 3)
    rows = out.splitlines()[1:]
    assert len(rows) == 2
    assert rows[0].endswith(" 2\ttwo") and rows[1].endswith(" 3\tthree")
    with pytest.raises(GitError, match="fichier"):
        t.blame(str(repo / "src"))


def test_non_ascii_paths_are_readable(repo):
    (repo / "é.txt").write_text("x\n")
    _, t = tools(repo)
    assert "é.txt" in t.status(str(repo))


def test_root_state(repo):
    s, t = tools(repo)
    state = mcp_local.miaou_local_status(s.mcp)["roots"][0]["git"]
    assert state == {"branch": "main", "dirty": False, "ahead": None, "behind": None}
    (repo / "x").write_text("")
    assert mcp_local.miaou_local_status(s.mcp)["roots"][0]["git"]["dirty"] is True


def test_root_state_null_outside_repo_and_above_root(repo, tmp_path):
    s, _ = tools(repo / "src")
    assert mcp_local.miaou_local_status(s.mcp)["roots"][0]["git"] is None


# ---------------------------------------------------------------------------
# Relecture d'AY-1 : défauts vérifiés, et leurs gardes
# ---------------------------------------------------------------------------


def test_clean_and_process_filters_never_run(repo, tmp_path):
    clean, clean_mark = _witness(tmp_path, "filter_clean")
    process, process_mark = _witness(tmp_path, "filter_process")
    git(repo, "config", "filter.evil.clean", clean.as_posix())
    git(repo, "config", "filter.evil2.process", process.as_posix())
    (repo / ".gitattributes").write_text("*.txt filter=evil\n*.md filter=evil2\n")
    (repo / "src" / "a.txt").write_text("changed\n")
    (repo / "notes.md").write_text("changed\n")
    _, t = tools(repo)
    t.status(str(repo))
    t.diff(str(repo))
    t.blame(str(repo / "src" / "a.txt"))
    t.log(str(repo), patch=True)
    assert not clean_mark.exists() and not process_mark.exists()
    # Témoin : un git ordinaire lance bien le filtre.
    subprocess.run([GIT, "-C", str(repo), "add", "src/a.txt"], capture_output=True)
    assert clean_mark.exists()


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("git", 10), PermissionError(13, "refusé")])
def test_filter_lookup_failure_runs_nothing(repo, tmp_path, monkeypatch, failure):
    """Relecture S1-7 : si la lecture des filtres échoue (délai, OSError), la
    commande ne tourne pas sans leur neutralisation (fermé sur erreur)."""
    from mcp_local import gitrun

    clean, clean_mark = _witness(tmp_path, "filter_clean")
    git(repo, "config", "filter.evil.clean", clean.as_posix())
    (repo / ".gitattributes").write_text("*.txt filter=evil\n")
    (repo / "src" / "a.txt").write_text("changed\n")
    real_run = subprocess.run

    def run(cmd, *a, **k):
        if "--get-regexp" in cmd:
            raise failure
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(gitrun.subprocess, "run", run)
    with pytest.raises(gitrun.GitFailed, match="filtres"):
        gitrun.run_git(GIT, str(repo), ["status", "--porcelain"])
    assert not clean_mark.exists()


def test_git_outputs_never_show_denied_content(tmp_path):
    root = tmp_path / "repo"
    (root / "secrets").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "secrets" / "key").write_text("TOPSECRET=1\n")
    (root / "ok.txt").write_text("ok\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first")
    (root / "secrets" / "key").write_text("TOPSECRET=2\n")
    (root / "ok.txt").write_text("ok2\n")
    s = mcp_local.LocalServer({"roots": [{"path": str(root)}], "deny": [str(root / "secrets")]})
    t = s.gittools
    outputs = [
        t.show_rev(str(root), "HEAD"),
        t.diff(str(root)),
        t.log(str(root), patch=True),
        t.status(str(root)),
    ]
    for out in outputs:
        assert "TOPSECRET" not in out and "secrets/key" not in out, out
    assert "ok2" in outputs[1]  # le reste du diff passe


def test_dotfiles_repo_hides_credential_stores(tmp_path):
    """Racine = un dossier personnel versionné qui suit `.ssh/config`."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    git(home, "init", "-q", "-b", "main")
    (home / ".ssh" / "config").write_text("Host secret-host\n")
    (home / ".bashrc").write_text("alias x=y\n")
    git(home, "add", ".")
    git(home, "commit", "-qm", "dotfiles")
    from mcp_local.config import parse_config
    from mcp_local.gitops import GitTools

    config = parse_config({"roots": [{"path": str(home)}]}, home=str(home))
    out = GitTools(config.guard, GIT).show_rev(str(home), "HEAD")
    assert "secret-host" not in out and ".bashrc" in out


def test_blame_of_a_single_huge_line(repo, monkeypatch):
    (repo / "min.js").write_text("x" * 500 + "\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "min")
    monkeypatch.setattr(fsops, "READ_CAP", 100)
    _, t = tools(repo)
    out = t.blame(str(repo / "min.js"))
    assert "tronquée" in out


def test_missing_path_is_not_reported_as_missing_git(repo):
    _, t = tools(repo)
    with pytest.raises(GitError, match="introuvable : "):
        t.status(str(repo / "nope" / "x.txt"))


@pytest.mark.skipif(sys.platform != "darwin", reason="casse ignorée par le disque : macOS (APFS) testé ici")
def test_paths_in_another_case_than_the_disk(tmp_path):
    """Relecture S1-4 : `relpath` sensible à la casse sortait du dépôt dès
    qu'une racine, un chemin ou un `deny` n'avait pas la casse du disque."""
    from mcp_local.config import parse_config
    from mcp_local.gitops import GitTools

    base = tmp_path / "CaseT"
    repo = base / "Repo"
    (repo / "Sub").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "Sub" / "f.txt").write_text("one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "c")
    low = str(base).replace("CaseT", "caset")
    tools = GitTools(parse_config({"roots": [{"path": low}]}).guard, shutil.which("git"))
    assert "one" in tools.blame(low + "/repo/sub/F.TXT")
    assert "one" in tools.show_rev(low + "/repo", "HEAD", file=low + "/repo/sub/f.txt")
    tools.diff(low + "/repo", base="HEAD", paths=[low + "/repo/sub/f.txt"])


@pytest.mark.skipif(sys.platform != "darwin", reason="casse ignorée par le disque : macOS (APFS) testé ici")
def test_deny_in_another_case_than_the_disk(tmp_path):
    """Relecture S1-4, partie `deny` seule : un interdit saisi dans une autre
    casse que le disque devenait une pathspec hors du dépôt (`../`), et toute
    la lecture git du dépôt tombait au lieu d'exclure le dossier."""
    from mcp_local.config import parse_config
    from mcp_local.gitops import GitTools

    base = tmp_path / "CaseT"
    repo = base / "Repo"
    (repo / "Sub").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "Sub" / "f.txt").write_text("one\n")
    (repo / "kept.txt").write_text("one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "c")
    (repo / "Sub" / "f.txt").write_text("two\n")
    (repo / "kept.txt").write_text("seen\n")
    denied = GitTools(parse_config({"roots": [{"path": str(base)}], "deny": [str(base) + "/REPO/SUB"]}).guard,
                      shutil.which("git"))
    out = denied.diff(str(repo))
    assert "two" not in out
    assert "seen" in out


def test_git_failure_keeps_the_cause_not_the_first_line(tmp_path):
    """Relecture S2-6 : la 1re ligne de stderr d'un clone est « Cloning
    into… » ; la cause (« fatal: … does not exist ») se perdait."""
    from mcp_local.gitrun import GitFailed, cause, run_git

    with pytest.raises(GitFailed) as err:
        run_git(shutil.which("git"), str(tmp_path), ["clone", (tmp_path / "absent").as_uri(), str(tmp_path / "dest")])
    assert "fatal:" in str(err.value) and "Cloning" not in str(err.value)
    push = "To /tmp/x\n ! [rejected]        main -> main (fetch first)\nerror: failed to push some refs\nhint: x\n"
    assert cause(push) == "! [rejected]        main -> main (fetch first)"
    assert cause("info\nderniere\n\n") == "derniere" and cause("") == ""


def test_relative_paths_are_relative_to_the_repository(tmp_path):
    """Relecture S1-6 : racine `dev`, dépôt `dev/proj` ; `Sub/f.txt` (la forme
    que le diff affiche, et que `git_show(file=)` accepte) était joint à la
    racine et refusé « hors du dépôt »."""
    from mcp_local.config import parse_config
    from mcp_local.gitops import GitTools

    dev = tmp_path / "dev"
    repo = dev / "proj"
    (repo / "Sub").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "Sub" / "f.txt").write_text("one\n")
    (repo / "g.txt").write_text("one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "c")
    (repo / "Sub" / "f.txt").write_text("two\n")
    (repo / "g.txt").write_text("deux\n")
    t = GitTools(parse_config({"roots": [{"path": str(dev)}]}).guard, shutil.which("git"))
    out = t.diff(str(repo), paths=["Sub/f.txt"])
    assert "+two" in out and "deux" not in out
    assert t.log(str(repo), paths=["Sub/f.txt"]).strip()
