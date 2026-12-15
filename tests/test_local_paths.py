"""Garde de chemins du serveur `local` (lot AY-1) : normalisation d'entrée
(formes Windows testées en fonction pure, sous tout OS), appartenance aux
racines jugée après résolution, interdits, config."""
import itertools
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mcp_local import paths as lp  # noqa: E402
from mcp_local.config import LocalConfigError, PROXY_DIR, parse_config  # noqa: E402
from mcp_local.paths import PathRefused, normalize_input  # noqa: E402

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="liens symboliques : droit réservé sous Windows"
)


# ---------------------------------------------------------------------------
# Normalisation d'entrée (pure)
# ---------------------------------------------------------------------------

WIN = dict(windows=True, home="C:/Users/u")


@pytest.mark.parametrize("raw, expected", [
    ("/c/Users/u/p", "C:/Users/u/p"),
    ("/c", "C:/"),
    ("/D/data", "D:/data"),
    ("C:\\Users\\u\\p", "C:/Users/u/p"),
    ("C:/Users/u/p", "C:/Users/u/p"),
    ("\\\\?\\C:\\Users\\u\\p", "C:/Users/u/p"),
    ("//?/C:/x", "C:/x"),
    ("~", "C:/Users/u"),
    ("~/p", "C:/Users/u/p"),
    ("~\\p", "C:/Users/u/p"),
    ("rel\\x", "rel/x"),
])
def test_windows_forms_are_normalized(raw, expected):
    assert normalize_input(raw, **WIN) == expected


@pytest.mark.parametrize("raw", [
    "\\\\server\\share\\x",
    "//server/share/x",
    "\\\\?\\UNC\\server\\share",
    "C:\\x\\file.txt:stream",
    "C:/x:y",
    "/usr/bin",          # racine Git Bash : ambiguë
    "/cc/x",             # pas une lettre de lecteur
    "~other/x",
    "",
    "a\x00b",
])
def test_windows_forms_are_refused(raw):
    with pytest.raises(PathRefused):
        normalize_input(raw, **WIN)


@pytest.mark.parametrize("raw", ["/tmp", "/tmp/", "/tmp/x", "\\tmp\\x"])
def test_windows_tmp_is_refused(raw):
    """F11 (AY-4) : dans une commande, Git Bash monte `/tmp` sur le dossier
    temporaire de la COMMANDE (M-d), pas sur le `%TEMP%` du proxy : traduit,
    `/tmp/…` relu d'une sortie était jugé sur un autre dossier."""
    with pytest.raises(PathRefused, match="/tmp est le dossier temporaire des commandes, hors des racines"):
        normalize_input(raw, **WIN)


def test_8dot3_names_are_left_to_realpath():
    """Un nom court (UTILIS~1) ne se juge pas avant résolution : la
    normalisation le laisse passer, `realpath` le développe (S4w-a, P5)."""
    assert normalize_input("C:/Users/UTILIS~1/p", **WIN) == "C:/Users/UTILIS~1/p"


def test_posix_forms():
    assert normalize_input("~/p", windows=False, home="/home/u") == "/home/u/p"
    assert normalize_input("/c/x", windows=False) == "/c/x"
    assert normalize_input("a:b", windows=False) == "a:b"


def test_strip_verbatim():
    assert lp.strip_verbatim("\\\\?\\C:\\x") == "C:\\x"
    assert lp.strip_verbatim("\\\\?\\UNC\\s\\x") == "\\\\?\\UNC\\s\\x"


@pytest.mark.parametrize("path, base, ci, expected", [
    ("/a/b", "/a/b", False, True),
    ("/a/b/c", "/a/b", False, True),
    ("/a/bc", "/a/b", False, False),
    ("/a", "/a/b", False, False),
    ("/A/B/c", "/a/b", True, True),
    ("/A/B/c", "/a/b", False, False),
])
def test_is_within_by_components(path, base, ci, expected):
    if sys.platform == "win32":
        pytest.skip("chemins POSIX")
    assert lp.is_within(path, base, ci) is expected


# ---------------------------------------------------------------------------
# Garde, sur le disque
# ---------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text("secret")
    root = home / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("a")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "o.txt").write_text("o")
    return tmp_path, home, root, outside


def _guard(root: Path, home: Path, extra=None, deny=None):
    roots = [{"path": str(root)}] + [{"path": str(p)} for p in (extra or [])]
    return parse_config({"roots": roots, "deny": deny or []}, home=str(home)).guard


def test_inside_and_relative_with_one_root(tree):
    _, home, root, _ = tree
    guard = _guard(root, home)
    r, path = guard.resolve(str(root / "src" / "a.py"))
    assert path == os.path.realpath(root / "src" / "a.py")
    assert guard.resolve("src/a.py")[1] == path
    assert r.ceiling == "ask"


def test_relative_refused_with_two_roots(tree):
    tmp, home, root, outside = tree
    guard = _guard(root, home, extra=[outside])
    with pytest.raises(PathRefused, match="plusieurs racines"):
        guard.resolve("src/a.py")


def test_dotdot_escape_refused(tree):
    _, home, root, _ = tree
    guard = _guard(root, home)
    with pytest.raises(PathRefused, match="hors des racines"):
        guard.resolve("src/../../outside/o.txt")
    with pytest.raises(PathRefused, match="hors des racines"):
        guard.resolve(str(root) + "/../outside/o.txt")


def test_refusal_never_tells_the_resolved_target(tree):
    _, home, root, outside = tree
    guard = _guard(root, home)
    if sys.platform != "win32":
        (root / "link").symlink_to(outside / "o.txt")
    with pytest.raises(PathRefused) as info:
        guard.resolve(str(root / "src" / ".." / ".." / "outside" / "o.txt"))
    assert "outside" in str(info.value)  # le chemin REÇU
    if sys.platform != "win32":
        with pytest.raises(PathRefused) as info:
            guard.resolve("link")
        assert str(outside) not in str(info.value)
        assert "o.txt" not in str(info.value)


@needs_symlinks
def test_outgoing_symlink_refused_incoming_accepted(tree):
    tmp, home, root, outside = tree
    guard = _guard(root, home)
    (root / "out").symlink_to(outside)
    with pytest.raises(PathRefused, match="hors des racines"):
        guard.resolve(str(root / "out" / "o.txt"))
    # Un lien HORS des racines qui pointe DEDANS : jugé sur sa cible.
    (outside / "in").symlink_to(root / "src")
    assert guard.resolve(str(outside / "in" / "a.py"))[1] == os.path.realpath(root / "src" / "a.py")


@pytest.mark.skipif(sys.platform != "win32", reason="jonctions NTFS")
def test_outgoing_junction_refused(tree):
    """Jonction (pas de droit requis, contrairement aux liens symboliques) vers
    un dossier hors racine : « hors des racines » en session interactive ;
    en session SSH, `realpath` lève WinError 448 (point de montage non
    approuvé) et la garde refuse aussi, sans suivre."""
    import subprocess

    _, home, root, outside = tree
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "j"), str(outside)], check=True, capture_output=True)
    guard = _guard(root, home)
    with pytest.raises(PathRefused, match="hors des racines|impossible à résoudre"):
        guard.resolve(str(root / "j" / "o.txt"))


@needs_symlinks
def test_denied_judged_after_resolution(tree):
    """Racine = le dossier personnel, qui CONTIENT le magasin : un lien vers
    lui, ou une casse différente, ne le rend pas lisible."""
    _, home, root, _ = tree
    guard = _guard(home, home)
    (root / "keys").symlink_to(home / ".ssh")
    with pytest.raises(PathRefused, match="magasin d'identifiants"):
        guard.resolve(str(root / "keys" / "id"))
    with pytest.raises(PathRefused, match="magasin d'identifiants"):
        guard.resolve(str(home / ".ssh" / "id"))
    if lp.CASE_INSENSITIVE:
        with pytest.raises(PathRefused, match="magasin d'identifiants"):
            guard.resolve(str(home / ".SSH" / "id"))


def test_git_dir_refused_for_fs(tree):
    _, home, root, _ = tree
    guard = _guard(root, home)
    with pytest.raises(PathRefused, match=r"\.git"):
        guard.resolve(".git/config")
    with pytest.raises(PathRefused, match=r"\.git"):
        guard.resolve("src/../.git")


@pytest.mark.skipif(not lp.CASE_INSENSITIVE, reason="système de fichiers sensible à la casse")
def test_case_insensitive_membership_and_denials(tree):
    _, home, root, _ = tree
    guard = _guard(root, home)
    upper = str(root).upper() if sys.platform == "win32" else str(root.parent) + "/PROJ"
    assert guard.resolve(upper + "/src/a.py")
    with pytest.raises(PathRefused, match=r"\.git"):
        guard.resolve(".GIT/config")


def test_config_deny_entry(tree):
    _, home, root, _ = tree
    guard = _guard(root, home, deny=[str(root / "src")])
    with pytest.raises(PathRefused, match="interdit par la config"):
        guard.resolve("src/a.py")


@needs_symlinks
def test_guard_property_over_generated_paths(tree):
    """Propriété : tout chemin accepté se résout dans la racine, hors des
    interdits ; tout chemin refusé se résout hors de la racine, ou dans un
    interdit. Chemins générés à partir de segments qui mêlent `..`, `.`, liens
    sortants et entrants."""
    tmp, home, root, outside = tree
    (root / "out").symlink_to(outside)
    (root / "loop").symlink_to(root)
    (root / "keys").symlink_to(home / ".ssh")
    guard = _guard(root, home)
    real_root = os.path.realpath(root)
    denied = [os.path.realpath(home / ".ssh"), os.path.realpath(root / ".git")]
    segments = ["src", "..", ".", "out", "loop", "keys", ".git", "a.py", "o.txt", "id"]
    checked = 0
    for n in range(1, 5):
        for combo in itertools.product(segments, repeat=n):
            raw = str(root / Path(*combo))
            real = os.path.realpath(raw)
            inside = (
                lp.is_within(real, real_root)
                and not any(lp.is_within(real, d) for d in denied)
                and ".git" not in Path(real).parts
            )
            try:
                guard.resolve(raw)
                accepted = True
            except PathRefused:
                accepted = False
            assert accepted == inside, raw
            checked += 1
    assert checked > 10_000


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("config, match", [
    ({}, "roots"),
    ({"roots": []}, "roots"),
    ({"roots": ["/x"]}, "objet"),
    ({"roots": [{"path": "relatif"}]}, "absolu"),
    ({"roots": [{"path": os.path.join(os.path.abspath(os.sep), "nonexistent-ay-root")}]}, "introuvable"),
    ({"roots": [{"path": "~", "ceiling": "yolo"}]}, "ceiling"),
    ({"roots": [{"path": "~"}], "families": {"shell": "oui"}}, "booléen"),
    ({"roots": [{"path": "~"}], "read_paths": ["relatif"]}, "absolu"),
    ({"roots": [{"path": "~"}], "families": {"fs": False, "git": False}}, "aucune famille"),
    ({"roots": [{"path": "~"}], "families": {"web": True}}, "inconnue"),
    ({"roots": [{"path": "~"}], "dangerous_modes": "yes"}, "booléen"),
    ({"roots": [{"path": "~"}], "typo": 1}, "inconnue"),
    ({"roots": [{"path": "~", "plafond": "ask"}]}, "inconnue"),
])
def test_invalid_configs(config, match):
    with pytest.raises(LocalConfigError, match=match):
        parse_config(config)


def test_nested_roots_refused(tree):
    _, home, root, _ = tree
    with pytest.raises(LocalConfigError, match="imbriquées"):
        parse_config({"roots": [{"path": str(root)}, {"path": str(root / "src")}]}, home=str(home))
    with pytest.raises(LocalConfigError, match="imbriquées"):
        parse_config({"roots": [{"path": str(root / "src")}, {"path": str(root)}]}, home=str(home))


def test_git_path_is_absolute_resolved_and_outside_the_roots(tree, tmp_path):
    """Relecture S1-2 : `git_path` relatif refusé (il était exécuté depuis le
    dépôt, dans une racine), `~` développé, et un git situé sous une racine
    refusé (le modèle pourrait le réécrire)."""
    _, home, root, _ = tree
    roots = [{"path": str(root)}]
    with pytest.raises(LocalConfigError, match="git_path : chemin absolu"):
        parse_config({"roots": roots, "git_path": "bin/git"}, home=str(home))
    with pytest.raises(LocalConfigError, match="git_path : situé dans la racine"):
        parse_config({"roots": roots, "git_path": str(root / "bin" / "git")}, home=str(home))
    outside = tmp_path / "tools" / "git"
    assert parse_config({"roots": roots, "git_path": str(outside)}, home=str(home)).git_path == os.path.realpath(outside)
    assert parse_config({"roots": roots, "git_path": "~/x/git"}, home=str(home)).git_path == os.path.realpath(
        os.path.join(os.path.expanduser("~"), "x", "git"))


def _which(monkeypatch, found):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: found if name == "git" else None)


def test_git_of_the_path_under_a_root_is_refused(tree, tmp_path, monkeypatch):
    """Seconde relecture, n° 3 : sans `git_path`, le `git` du PATH était pris
    tel quel — sous une racine (shim de scoop dans un profil servi), le
    modèle le réécrit et le `git_status` suivant l'exécute hors bac à sable.
    Résolu, et refusé comme `git_path` ; relatif rendu absolu."""
    import mcp_local
    from mcp_local.config import find_git

    _, home, root, _ = tree
    _which(monkeypatch, str(root / "shims" / "git"))
    with pytest.raises(LocalConfigError, match="git du PATH situé dans la racine"):
        mcp_local.LocalServer({"roots": [{"path": str(root)}]})
    roots = parse_config({"roots": [{"path": str(root)}]}, home=str(home)).roots
    refused = ["root/shims/git"]
    if lp.CASE_INSENSITIVE:
        refused.append("ROOT/shims/git")
    for found in [str(root / "shims" / "git"), str(Path(str(root).upper()) / "shims" / "git")][:len(refused)]:
        _which(monkeypatch, found)
        with pytest.raises(LocalConfigError, match="git du PATH situé dans la racine"):
            find_git(None, roots)
    outside = tmp_path / "tools" / "git"
    _which(monkeypatch, str(outside))
    assert find_git(None, roots) == os.path.realpath(outside)
    monkeypatch.chdir(root)
    _which(monkeypatch, os.path.join("shims", "git"))
    with pytest.raises(LocalConfigError, match="git du PATH situé dans la racine"):
        find_git(None, roots)
    _which(monkeypatch, None)
    assert find_git(None, roots) is None


def test_root_inside_the_proxy_dir_refused():
    with pytest.raises(LocalConfigError, match="dossier du serveur"):
        parse_config({"roots": [{"path": str(Path(PROXY_DIR) / "servers")}]})
    with pytest.raises(LocalConfigError, match="dossier du serveur"):
        parse_config({"roots": [{"path": PROXY_DIR}]})


def test_root_inside_a_credential_store_refused(tree):
    _, home, _, _ = tree
    with pytest.raises(LocalConfigError, match="identifiants"):
        parse_config({"roots": [{"path": str(home / ".ssh")}]}, home=str(home))


def test_proxy_dir_denied_inside_a_wider_root():
    """Une racine qui CONTIENT le clone du proxy : acceptée, le clone refusé."""
    parent = str(Path(PROXY_DIR).parent)
    guard = parse_config({"roots": [{"path": parent}]}).guard
    with pytest.raises(PathRefused, match="dossier du serveur"):
        guard.resolve(str(Path(PROXY_DIR) / "config.defaults.jsonc"))


def test_tilde_root_and_ceiling():
    config = parse_config({"roots": [{"path": "~", "ceiling": "read-only"}]})
    assert config.roots[0].path == os.path.realpath(os.path.expanduser("~"))
    assert config.roots[0].ceiling == "read-only"
    assert config.families == {"fs": True, "git": True, "shell": False}
    assert config.dangerous_modes is True


def test_bare_repo_around_refuses_completing_the_form(tmp_path):
    """O1 d'AY-3 : une écriture `fs` dans un dépôt « bare », ou qui en
    complète la forme à n'importe quel étage, est repérée."""
    from mcp_local.paths import bare_repo_around

    root = tmp_path / "r"
    evil = root / "a" / "evil"
    (evil / "objects").mkdir(parents=True)
    (evil / "HEAD").write_text("ref: refs/heads/main\n")
    r, e = os.path.realpath(root), os.path.realpath(evil)
    assert bare_repo_around(os.path.join(e, "notes.txt"), r) is None
    assert bare_repo_around(os.path.join(e, "refs"), r) == e
    assert bare_repo_around(os.path.join(e, "refs", "heads", "main"), r) == e
    (evil / "refs").mkdir()
    assert bare_repo_around(os.path.join(e, "objects", "x"), r) == e
    assert bare_repo_around(os.path.join(r, "a", "autre.txt"), r) is None
