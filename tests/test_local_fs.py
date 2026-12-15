"""Outils `fs` du serveur `local` (lot AY-1) : list, glob, grep, read, sur
des arbres jetables sous `tmp_path`, dépôt git compris."""
import hashlib
import re
import os
import shutil
import subprocess
import time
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
from mcp_local.fsops import Matcher  # noqa: E402
from tests.proxy_client import call_tool, list_tools  # noqa: E402

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git absent")
needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="liens symboliques")

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    empty = tmp_path / "gitconfig"
    empty.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.invalid")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "src" / "deep" / "deeper").mkdir(parents=True)
    (root / "src" / "a.py").write_bytes(("hello\nworld\n").encode())
    (root / "src" / "deep" / "b.py").write_bytes(("x = 1\n").encode())
    (root / "src" / "deep" / "deeper" / "c.txt").write_bytes(("needle\n").encode())
    (root / ".env.example").write_bytes(("KEY=\n").encode())
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "i.js").write_bytes(("needle\n").encode())
    (root / ".gitignore").write_bytes(("node_modules/\n*.log\n").encode())
    (root / "run.log").write_bytes(("needle\n").encode())
    return root


@pytest.fixture
def repo(proj):
    if GIT is None:
        pytest.skip("git absent")
    git(proj, "init", "-q")
    git(proj, "add", ".")
    git(proj, "commit", "-qm", "init")
    return proj


def server(*roots: Path, **extra):
    return mcp_local.LocalServer({"roots": [{"path": str(r)} for r in roots], **extra})


def _text(result) -> str:
    return result.content[0].text


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


@needs_git
async def test_list_in_repo_applies_gitignore(repo):
    s = server(repo)
    out = _text(await call_tool(s.mcp, "list", {"path": str(repo), "depth": 2}))
    real = os.path.realpath(repo)
    assert "liste : git" in out
    assert f"{fsops.show(real)}/src/" in out
    assert "node_modules" not in out and "run.log" not in out
    assert ".env.example" in out  # fichiers cachés visibles
    assert "/.git" not in out.replace(".gitignore", "")
    lines = out.splitlines()[1:]
    # Dossiers d'abord, au premier niveau.
    first_file = next(i for i, l in enumerate(lines) if l.startswith("f "))
    assert lines[0].startswith("d ")
    assert all(not l.startswith("d ") or "/src/" in l for l in lines[first_file:])


@needs_git
async def test_list_include_ignored_and_named_ignored_dir(repo):
    s = server(repo)
    out = _text(await call_tool(s.mcp, "list", {"path": str(repo), "include_ignored": True}))
    assert "node_modules/" in out and "run.log" in out and "/.git/" not in out
    out = _text(await call_tool(s.mcp, "list", {"path": str(repo / "node_modules"), "depth": 2}))
    assert "dossier ignoré par git" in out and "i.js" in out


async def test_list_outside_repo_and_depth_clamp(proj):
    s = server(proj)
    out = _text(await call_tool(s.mcp, "list", {"path": str(proj), "depth": 99}))
    assert "profondeur 5" in out and "c.txt" in out
    out = _text(await call_tool(s.mcp, "list", {"path": str(proj), "depth": 0}))
    assert "profondeur 1" in out and "a.py" not in out


async def test_list_cap_says_how_many_are_omitted(proj, monkeypatch):
    for i in range(12):
        (proj / f"f{i:02}").write_bytes(("").encode())
    monkeypatch.setattr(fsops, "LIST_CAP", 5)
    out = fsops.fs_list(server(proj).guard, None, str(proj))
    assert "entrées omises (plafond 5)" in out
    assert len([l for l in out.splitlines() if l[:2] in ("f ", "d ")]) == 5


@needs_symlinks
async def test_list_marks_outgoing_symlink_without_target(proj, tmp_path):
    secret = tmp_path / "elsewhere"
    secret.mkdir()
    (proj / "out").symlink_to(secret)
    out = fsops.fs_list(server(proj).guard, None, str(proj))
    line = next(l for l in out.splitlines() if "/out" in l)
    assert line.startswith("l ") and "→ hors des racines" in line and "elsewhere" not in line


async def test_list_refuses_a_file_and_outside(proj, tmp_path):
    s = server(proj)
    with pytest.raises(Exception, match="pas un dossier"):
        await s.mcp.call_tool("list", {"path": str(proj / "src" / "a.py")})
    result = await call_tool(s.mcp, "list", {"path": str(tmp_path)})
    assert result.is_error and "hors des racines" in _text(result)


# ---------------------------------------------------------------------------
# glob
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pattern, rel, expected", [
    ("*.py", "a.py", True),
    ("*.py", "src/deep/b.py", True),          # sans / : le nom, à toute profondeur
    ("src/*.py", "src/a.py", True),
    ("src/*.py", "src/deep/b.py", False),
    ("src/**/*.py", "src/a.py", True),         # ** : zéro dossier
    ("src/**/*.py", "src/deep/b.py", True),
    ("**/c.txt", "src/deep/deeper/c.txt", True),
    ("?.py", "a.py", True),
    ("[ab].py", "b.py", True),
    ("[!ab].py", "b.py", False),
])
def test_matcher(pattern, rel, expected):
    assert Matcher(pattern, False).matches(rel) is expected


def test_matcher_refuses_absolute_patterns():
    for pattern in ("/x/*.py", "C:/x", "a\\b"):
        with pytest.raises(fsops.FsError):
            Matcher(pattern, False)


async def test_glob_sorted_by_mtime(proj):
    os.utime(proj / "src" / "a.py", (1_000_000, 1_000_000))
    out = fsops.fs_glob(server(proj).guard, None, "*.py", None)
    lines = out.splitlines()
    assert lines[0].startswith("2 fichiers")
    assert lines[1].endswith("b.py") and lines[2].endswith("a.py")


@needs_git
async def test_glob_follows_gitignore(repo):
    s = server(repo)
    assert "i.js" not in fsops.fs_glob(s.guard, s.git, "*.js", None)
    assert "i.js" in fsops.fs_glob(s.guard, s.git, "*.js", None, include_ignored=True)


async def test_glob_and_grep_without_path_search_every_root(proj, tmp_path):
    """Plusieurs racines, `path` absent : toutes les racines, chemins absolus
    rendus (un refus « path requis » faisait boucler un modèle). Avec `path`,
    une seule."""
    other = tmp_path / "other"
    other.mkdir()
    (other / "notes.md").write_bytes(b"needle ailleurs\n")
    (proj / "notes.md").write_bytes(b"needle ici\n")
    s = server(proj, other)
    real_proj, real_other = fsops.show(os.path.realpath(proj)), fsops.show(os.path.realpath(other))
    out = fsops.fs_glob(s.guard, None, "notes.md", None)
    assert out.startswith("2 fichiers") and f"{real_proj}/notes.md" in out and f"{real_other}/notes.md" in out
    assert f"sous {real_proj}/, {real_other}/" in out.splitlines()[0]
    out = fsops.fs_grep(s.guard, None, "needle ", None, fixed=True)
    assert out.startswith("2 correspondances dans 2 fichiers")
    assert f"{real_proj}/notes.md:1:needle ici" in out and f"{real_other}/notes.md:1:needle ailleurs" in out
    # Témoin : `path` borne toujours à une racine.
    only = fsops.fs_glob(s.guard, None, "notes.md", str(other))
    assert only.startswith("1 fichier") and real_proj not in only


# ---------------------------------------------------------------------------
# grep
# ---------------------------------------------------------------------------


@needs_git
async def test_grep_in_repo(repo):
    s = server(repo)
    out = fsops.fs_grep(s.guard, s.git, "needle", None)
    assert out.startswith("1 correspondance dans 1 fichier")
    assert "c.txt:1:needle" in out
    out = fsops.fs_grep(s.guard, s.git, "needle", None, include_ignored=True)
    assert out.startswith("3 correspondances")


async def test_grep_options(proj):
    s = server(proj)
    g = s.guard
    assert "a.py:2:world" in fsops.fs_grep(g, None, "WOR", None, ignore_case=True)
    assert fsops.fs_grep(g, None, "WOR", None).startswith("0 correspondance")
    assert fsops.fs_grep(g, None, "x = 1", None, fixed=True).startswith("1 correspondance")
    assert fsops.fs_grep(g, None, "x.=", None, fixed=True).startswith("0 correspondance")
    out = fsops.fs_grep(g, None, "world", str(proj / "src"), context=9)
    assert "a.py-1-hello" in out and "a.py:2:world" in out
    out = fsops.fs_grep(g, None, ".", None, glob="*.py")
    assert "c.txt" not in out and "b.py" in out
    out = fsops.fs_grep(g, None, "hello", str(proj / "src" / "a.py"))
    assert out.startswith("1 correspondance")


async def test_grep_numbers_lines_like_read(proj):
    r"""Relecture S1-3 : `splitlines()` coupait sur `\f`, `\x85`, `\u2028` et
    `\r` seul ; le numéro de `grep` ne désignait plus la ligne de `read`."""
    (proj / "ctl.txt").write_bytes("a\fb\u2028c\rd\x85e\nneedle\n".encode())
    (proj / "dos.txt").write_bytes(b"x\r\nneedle\r\n")
    g = server(proj).guard
    out = fsops.fs_grep(g, None, "needle", None, include_ignored=True)
    assert "/ctl.txt:2:needle\n" in out and "/dos.txt:2:needle\n" in out, out
    read = fsops.fs_read(g, str(proj / "ctl.txt"), line_start=2, line_end=2)
    assert "needle" in read.text


async def test_grep_skips_binary_and_big_files_and_counts_them(proj, monkeypatch):
    (proj / "bin.dat").write_bytes(b"needle\x00\x01")
    (proj / "big.txt").write_bytes(("needle\n" * 10).encode())
    monkeypatch.setattr(fsops, "GREP_MAX_FILE_BYTES", 40)
    out = fsops.fs_grep(server(proj).guard, None, "needle", None, include_ignored=True)
    assert "1 fichier(s) binaire(s) ignoré(s)" in out
    assert "1 fichier(s) de plus de" in out


async def test_grep_cap(proj, monkeypatch):
    (proj / "many.txt").write_bytes(("hit\n" * 50).encode())
    monkeypatch.setattr(fsops, "GREP_CAP", 7)
    out = fsops.fs_grep(server(proj).guard, None, "hit", None)
    assert out.startswith("7 correspondances")
    assert "arrêt à 7 correspondances" in out


async def test_grep_bad_regex_is_a_tool_error(proj):
    result = await call_tool(server(proj).mcp, "grep", {"pattern": "("})
    assert result.is_error and "expression régulière invalide" in _text(result)


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


async def test_read_numbers_lines_and_hashes_the_whole_file(proj):
    path = proj / "src" / "a.py"
    out = _text(await call_tool(server(proj).mcp, "read", {"path": str(path)}))
    head, *body = out.splitlines()
    assert hashlib.sha256(path.read_bytes()).hexdigest() in head
    assert "2 lignes" in head and "12 octets" in head
    assert body == ["1\thello", "2\tworld"]


async def test_read_window_moves_but_never_lifts_the_cap(proj, monkeypatch):
    path = proj / "long.txt"
    path.write_bytes("".join(f"line {i:04}\n" for i in range(1, 501)).encode())
    monkeypatch.setattr(fsops, "READ_CAP", 200)
    out = fsops.fs_read(server(proj).guard, str(path), 10, 500).text
    lines = out.splitlines()
    assert lines[1] == "10\tline 0010"
    assert sum(len(l) + 1 for l in lines[1:-1]) <= 200
    resume = lines[-1]
    assert "reprendre à line_start=" in resume
    n = int(resume.split("line_start=")[1].rstrip("]"))
    nxt = fsops.fs_read(server(proj).guard, str(path), n, None).text.splitlines()[1]
    assert nxt == f"{n}\tline {n:04}"
    # Le hash reste celui du fichier ENTIER.
    assert hashlib.sha256(path.read_bytes()).hexdigest() in lines[0]


async def test_read_single_line_longer_than_cap(proj, monkeypatch):
    path = proj / "min.js"
    path.write_bytes(("x" * 500 + "\nend\n").encode())
    monkeypatch.setattr(fsops, "READ_CAP", 100)
    out = fsops.fs_read(server(proj).guard, str(path)).text
    assert "ligne 1 coupée à 100 caractères" in out and "line_start=2" in out


async def test_read_encodings(proj):
    g = server(proj).guard
    (proj / "bom.txt").write_bytes(b"\xef\xbb\xbfhi\r\nthere\r\n")
    out = fsops.fs_read(g, str(proj / "bom.txt")).text
    assert "BOM UTF-8 retiré" in out and "CRLF" in out
    assert out.splitlines()[1:] == ["1\thi", "2\tthere"]
    (proj / "latin.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    out = fsops.fs_read(g, str(proj / "latin.txt")).text
    assert "latin-1" in out and "1\tcafé" in out
    (proj / "empty.txt").write_bytes(b"")
    assert "(fichier vide)" in fsops.fs_read(g, str(proj / "empty.txt")).text


async def test_read_image_is_an_image_block(proj):
    (proj / "pic.png").write_bytes(PNG_1PX)
    result = await call_tool(server(proj).mcp, "read", {"path": str(proj / "pic.png")})
    assert not result.is_error
    kinds = [c.type for c in result.content]
    assert kinds == ["text", "image"]
    assert result.content[1].mime_type == "image/png"
    assert "image png" in result.content[0].text


async def test_read_refuses_other_binaries_and_big_images(proj, monkeypatch):
    s = server(proj)
    (proj / "blob.bin").write_bytes(b"\x00\x01\x02")
    result = await call_tool(s.mcp, "read", {"path": str(proj / "blob.bin")})
    assert result.is_error and "fichier binaire" in _text(result)
    monkeypatch.setattr(fsops, "IMAGE_MAX_BYTES", 10)
    (proj / "pic.png").write_bytes(PNG_1PX)
    result = await call_tool(s.mcp, "read", {"path": str(proj / "pic.png")})
    assert result.is_error and "non rendue" in _text(result)


async def test_read_refusals(proj, tmp_path):
    s = server(proj)
    for path, message in (
        (proj / "src", "est un dossier"),
        (proj / "missing.txt", "introuvable"),
        (tmp_path / "gitconfig", "hors des racines"),
    ):
        result = await call_tool(s.mcp, "read", {"path": str(path)})
        assert result.is_error and message in _text(result), path


async def test_unknown_argument_is_refused(proj):
    result = await call_tool(server(proj).mcp, "read", {"path": "src/a.py", "page": 2})
    assert result.is_error


# ---------------------------------------------------------------------------
# Serveur
# ---------------------------------------------------------------------------


async def test_tools_and_instructions(proj):
    s = server(proj)
    names = [t.name for t in (await list_tools(s.mcp)).tools]
    assert names[:4] == ["list", "glob", "grep", "read"]
    real = fsops.show(os.path.realpath(proj))
    assert f"- {real} (plafond : ask)" in s.mcp.instructions
    # Ligne blanche après la liste, sinon la suite est rendue dans la dernière puce.
    assert "(plafond : ask)\n\nLes chemins rendus" in s.mcp.instructions
    assert "skill MCP « local »" in s.mcp.instructions
    assert "skill://" not in s.mcp.instructions
    # Phrase mesurée le 2026-12-11 (gpt-oss-120b cherchait « notes.md de mon
    # projet » dans la bibliothèque de l'Espace de MIAOU sans elle).
    assert "la bibliothèque de fichiers de l'Espace n'en contient pas une copie" in s.mcp.instructions


async def test_every_local_tool_requires_the_local_skill(proj):
    from mcp_base import REQUIRES_SKILL_META_KEY

    s = server(proj)
    tools = await s.mcp.list_tools()
    assert len(tools) == 20
    assert {t.name: t.meta for t in tools} == {
        t.name: {REQUIRES_SKILL_META_KEY: "skill://local/SKILL.md"} for t in tools
    }


async def test_every_local_tool_says_where_it_reads(proj):
    s = server(proj)
    tools = await s.mcp.list_tools()
    assert len(tools) == 20
    for t in tools:
        assert t.description.startswith(mcp_local.TOOL_PREFIX), t.name
        assert t.description.count(mcp_local.TOOL_PREFIX) == 1, t.name
    assert "serveur local" not in mcp_local.TOOL_PREFIX


async def test_git_family_off_leaves_fs(proj):
    s = server(proj, families={"git": False})
    names = [t.name for t in (await list_tools(s.mcp)).tools]
    assert names == ["list", "glob", "grep", "read", "write", "edit", "move", "delete"]
    assert mcp_local.miaou_local_status(s.mcp)["families"]["git"] is False


async def test_status_hook(proj):
    s = server(proj)
    state = mcp_local.miaou_local_status(s.mcp)
    assert state["modes"] == list(mcp_local.config.MODES)
    assert state["roots"][0]["ceiling"] == "ask"
    # Forme de `status.sandbox` (AY-3 § 10) ; valeurs propres au système,
    # vérifiées dans test_local_shell.py.
    # Sous Windows, le filet d'intégrité (AY-4) ajoute `fallback` et `labeled`.
    windows = {"fallback", "labeled"} if sys.platform == "win32" else set()
    assert set(state["sandbox"]) == {"available", "kind", "reports_denials", "reason", "unrestricted_wide"} | windows
    assert mcp_local.miaou_local_status(object()) is None


async def test_build_refuses_without_roots():
    with pytest.raises(mcp_local.LocalConfigError):
        mcp_local.build({})


# ---------------------------------------------------------------------------
# Liens et jonctions : ni nom ni contenu de ce qui est au-delà
# ---------------------------------------------------------------------------


@needs_symlinks
def test_names_under_an_escaping_directory_are_dropped(proj, tmp_path):
    """Ce qu'une liste aurait trouvé SOUS un dossier qui sort des racines
    (git ou un parcours qui aurait traversé un lien) est retiré."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "o.txt").write_bytes(b"needle\n")
    (proj / "out").symlink_to(outside)
    listing = fsops.FileList(os.path.realpath(proj), ["out/o.txt", "src/a.py"], {"out/sub"})
    kept = fsops._drop_escaping(server(proj).guard, listing)
    assert kept.files == ["src/a.py"] and kept.dirs == set()


@pytest.mark.skipif(sys.platform != "win32", reason="jonctions NTFS")
async def test_junction_contents_never_leak(proj, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"needle\n")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(proj / "j"), str(outside)], check=True, capture_output=True)
    s = server(proj)
    for git_bin in (None, s.git):
        out = fsops.fs_list(s.guard, git_bin, str(proj), depth=3, include_ignored=True)
        assert "secret.txt" not in out
        assert "hors des racines" in next(l for l in out.splitlines() if l.rstrip("/").endswith("/j") or "/j " in l)
        assert "secret" not in fsops.fs_glob(s.guard, git_bin, "**/*.txt", None, include_ignored=True)
        assert "secret.txt" not in fsops.fs_grep(s.guard, git_bin, "needle", None, include_ignored=True)


# ---------------------------------------------------------------------------
# Relecture d'AY-1 : défauts vérifiés, et leurs gardes
# ---------------------------------------------------------------------------


def test_catastrophic_regex_is_killed_not_frozen(proj, monkeypatch):
    """`(a+)+$` garde le GIL : sous un thread, il figeait la boucle du proxy
    entier. Le sous-processus est tué à l'échéance (injectée courte)."""
    (proj / "evil.txt").write_bytes(b"a" * 40 + b"!\n")
    monkeypatch.setattr(fsops, "GREP_TIMEOUT_S", 0.5)
    started = time.monotonic()
    with pytest.raises(fsops.FsError, match="interrompu"):
        fsops.fs_grep(server(proj).guard, None, "(a+)+$", None)
    assert time.monotonic() - started < 10


def test_bad_glob_class_is_a_refusal_not_a_crash(proj):
    with pytest.raises(fsops.FsError, match="motif invalide"):
        fsops.fs_glob(server(proj).guard, None, "[z-a]", None)


def test_denied_names_are_not_listed(proj):
    (proj / ".netrc").write_bytes(b"machine x password y\n")
    s = server(proj, deny=[str(proj / ".netrc")])
    assert ".netrc" not in fsops.fs_list(s.guard, None, str(proj))
    assert ".netrc" not in fsops.fs_glob(s.guard, None, ".*", None)
    assert "password" not in fsops.fs_grep(s.guard, None, "password", None)


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS : NFC et NFD désignent le même fichier")
def test_denial_holds_in_both_unicode_forms(proj):
    import unicodedata

    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    (proj / nfc).mkdir()
    (proj / nfc / "s.txt").write_bytes(b"secret\n")
    s = server(proj, deny=[str(proj / nfc)])
    for form in (nfc, nfd):
        with pytest.raises(fsops.PathRefused, match="interdit"):
            s.guard.resolve(str(proj / form / "s.txt"))



# ---------------------------------------------------------------------------
# Relecture A7 : glob en temps linéaire (le motif vient du modèle)
# ---------------------------------------------------------------------------


def test_matcher_agrees_with_the_regex_reference():
    """Propriété : l'automate juge comme `glob_to_regex` sur des motifs et des
    chemins tirés au hasard (alphabet court, pour que les collisions soient
    fréquentes), sensible ou non à la casse."""
    import random
    import warnings

    # `[[…]` tiré au hasard : « Possible nested set » de `re`, sans objet ici.
    warnings.simplefilter("ignore", FutureWarning)
    rng = random.Random(20261214)
    pieces = ["a", "b", "A", ".", "-", "/", "*", "**", "**/", "?", "[ab]", "[!a]", "[a-c]", "[]a]", "["]
    checked = 0
    for _ in range(4000):
        pattern = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 7)))
        if pattern.startswith("/"):
            continue
        rel = "".join(rng.choice("abA.-/") for _ in range(rng.randint(0, 9))).strip("/") or "a"
        for ci in (False, True):
            try:
                ref = fsops.glob_to_regex(pattern, ci)
            except re.error:
                continue
            m = Matcher(pattern, ci)
            target = rel.rsplit("/", 1)[-1] if "/" not in pattern else rel
            assert m.matches(rel) is (ref.match(target) is not None), (pattern, rel, ci)
            checked += 1
    assert checked > 3000


def test_matcher_is_linear_on_a_backtracking_pattern():
    """S1-1 : `"*a"*10 + "b"` sur 40 caractères prenait 12 s dans le
    processus du proxy (le double à chaque `*`)."""
    import time

    m = Matcher("*a" * 10 + "b", False)
    started = time.monotonic()
    assert not m.matches("a" * 40)
    assert time.monotonic() - started < 1.0


def test_matcher_cost_is_bounded_not_only_linear(tmp_path, monkeypatch):
    """Seconde relecture, n° 5 : `"**/"*340 + "x"` gardait 340 états actifs
    à chaque caractère (6,3 ms par chemin, des minutes sur 100 000 fichiers,
    GIL tenu). Jokers voisins fusionnés (un seul `**/` ici), plafond de
    jokers après fusion, et budget de temps du filtrage par `glob`/`grep`."""
    from mcp_local.paths import PathGuard, Root

    assert len(Matcher("**/" * 340 + "x", False).tokens) == 2
    assert len(Matcher("*" * 1024, False).tokens) == 1
    assert len(Matcher("**/**/**/a", False).tokens) == 2
    assert len(Matcher("a*/**b", False).tokens) == 5  # `*` puis `/` : rien à fusionner
    Matcher("*a" * fsops.GLOB_WILDCARD_CAP, False)
    with pytest.raises(fsops.FsError, match="trop de jokers"):
        Matcher("*a" * (fsops.GLOB_WILDCARD_CAP + 1), False)
    for i in range(600):
        (tmp_path / f"f{i}.txt").write_text("x\n")
    guard = PathGuard([Root(os.path.realpath(tmp_path), "ask")], [])
    monkeypatch.setattr(fsops, "GLOB_FILTER_BUDGET_S", -1.0)
    with pytest.raises(fsops.FsError, match="filtrage par le motif arrêté"):
        fsops.fs_glob(guard, None, "*.txt", None)
    with pytest.raises(fsops.FsError, match="filtrage par le motif arrêté"):
        fsops.fs_grep(guard, None, "x", None, glob="*.txt")


def test_matcher_pattern_cap():
    Matcher("a" * fsops.GLOB_PATTERN_CAP, False)
    with pytest.raises(fsops.FsError, match="trop long"):
        Matcher("a" * (fsops.GLOB_PATTERN_CAP + 1), False)
