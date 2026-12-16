"""Shell sous Windows du serveur `local` (lot AY-4, `AY-4-spec.md`) : pas de bac
à sable, approbation de chaque commande hors `unrestricted`, filet
d'intégrité basse (Low IL) et Job Object.

Deux étages :
- purs (tous systèmes) : grille sans bac à sable (F2), étiquette lue,
  inventaire des étiquettes (F5) par primitives injectées, recherche de Git
  Bash (§ 2), `status` et carte (F4), textes au modèle (F8) ;
- Windows réel (sautés ailleurs, avec la raison) : chaque fermeture rejouée —
  écriture hors racine, racine plafonnée, `.git` renommé / effacé / écrit /
  lien physique, parent et grand-parent renommés, `.git` fichier d'un
  worktree, dépôt neuf, dossier protégé, petit-enfant hors Job, échéance,
  échec du lanceur sans relance, racine au parcours coupé (F10), étiquetage
  en cours.

Aucun appel réseau."""
import json
import os
import time
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import mcp_local  # noqa: E402
from mcp_local import modes, sandbox  # noqa: E402
from mcp_local import sandbox_windows as win  # noqa: E402
from mcp_local import shell as shell_mod  # noqa: E402
from mcp_local.paths import is_link, is_within  # noqa: E402

IS_WINDOWS = sys.platform == "win32"
GIT = shutil.which("git")
windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="niveaux d'intégrité et Job Object : Windows seulement")
needs_git = pytest.mark.skipif(GIT is None, reason="git absent")


@pytest.fixture(scope="session")
def git_copy_dir(tmp_path_factory):
    """Copie privée de Git (environ 400 Mo) : une par session, pas par test."""
    return tmp_path_factory.mktemp("git-low")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, git_copy_dir):
    cfg = tmp_path / "gitconfig"
    cfg.write_bytes(b"[user]\n\tname = Test\n\temail = test@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MIAOU_LOCAL_GIT_COPY_DIR", str(git_copy_dir))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


# ---------------------------------------------------------------------------
# Purs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode,expected", [
    ("read-only", "refuse"), ("ask", "ask"), ("accept-edits", "ask"), ("sandboxed", "ask"), ("unrestricted", "free"),
])
def test_windows_shell_grid(mode, expected):
    """F2 : sans bac à sable, `read-only` refusé, `sandboxed` vaut
    `accept-edits` (AY-g), `unrestricted` libre ; accords gardés (F3 (e))."""
    m = modes.CallMeta(mode, mode, "c")
    assert modes.decide(m, "bash", modes.SHELL, [], True, no_sandbox=True).action == expected
    granted = modes.decide(m, "bash", modes.SHELL, [], True, granted_command=True, no_sandbox=True).action
    assert granted == ("free" if expected == "ask" else expected)
    # Les autres familles ne changent pas.
    assert modes.decide(m, "write", modes.FS, [], True, no_sandbox=True).action == \
        modes.decide(m, "write", modes.FS, [], True).action


def test_windows_read_only_refusal_names_mode_and_reason():
    m = modes.CallMeta("read-only", "read-only", "c")
    reason = modes.decide(m, "bash", modes.SHELL, [], True, no_sandbox=True).reason
    assert "lecture seule (mode read-only)" in reason and "Windows" in reason and "aucune n'est lancée" in reason
    ceiling = modes.decide(modes.CallMeta("ask", "ask", "c"), "bash", modes.SHELL, [("C:/r", "read-only")], True,
                           no_sandbox=True).reason
    assert "la racine C:/r est plafonnée en lecture seule" in ceiling and "Windows" in ceiling
    unknown = modes.parse_meta({"miaou/local": {"mode": "zz"}})
    assert "« zz »" in modes.decide(unknown, "bash", modes.SHELL, [], True, no_sandbox=True).reason


@pytest.mark.parametrize("sddl,level,explicit", [
    ("S:(ML;OICI;NW;;;LW)", "low", True),
    ("S:(ML;OICIID;NW;;;LW)", "low", False),
    ("S:(ML;ID;NW;;;ME)", "medium", False),
    ("S:(ML;;NW;;;ME)", "medium", True),
    ("S:(ML;OICI;NW;;;S-1-16-0)", "untrusted", True),
    ("S:(ML;;NW;;;ME)(ML;ID;NW;;;LW)", "medium", True),  # explicite d'abord
    ("S:", "medium", False),
    ("", "medium", False),
])
def test_parse_label(sddl, level, explicit):
    assert win.parse_label(sddl) == win.Label(level, explicit)


def test_find_git_bash_rule(tmp_path):
    """§ 2 : `usr\\bin\\bash.exe` du Git du PATH, remonté de `cmd\\`, `bin\\` ou
    `mingw64\\bin\\` ; sinon `%ProgramFiles%\\Git`."""
    git_dir = tmp_path / "Git"
    for sub in ("cmd", "bin", "mingw64/bin", "usr/bin"):
        (git_dir / sub).mkdir(parents=True)
    (git_dir / "usr" / "bin" / "bash.exe").write_text("")
    for sub in ("cmd", "bin", "mingw64/bin"):
        exe = git_dir / sub / "git.exe"
        assert sandbox.find_git_bash(which=lambda _n, e=exe: str(e)) == str(git_dir / "usr" / "bin" / "bash.exe")
    fallback = tmp_path / "PF"
    (fallback / "Git" / "usr" / "bin").mkdir(parents=True)
    (fallback / "Git" / "usr" / "bin" / "bash.exe").write_text("")
    got = sandbox.find_git_bash(which=lambda _n: None, environ={"ProgramFiles": str(fallback)})
    assert got == str(fallback / "Git" / "usr" / "bin" / "bash.exe")
    assert sandbox.find_git_bash(which=lambda _n: None, environ={"ProgramFiles": str(tmp_path / "rien")}) is None


def test_windows_availability_status():
    got = sandbox.WINDOWS_FALLBACK
    status = got.as_status()
    assert status == {"available": False, "kind": None, "reports_denials": False, "reason": win.REASON,
                      "fallback": "integrity-levels"}
    assert got.shell_possible and "AY" not in got.reason
    # Ailleurs, la clé est absente.
    assert "fallback" not in sandbox.Availability(True, "seatbelt", True, None).as_status()


def test_windows_detect(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    assert sandbox.detect() is sandbox.WINDOWS_FALLBACK


# -- inventaire des étiquettes (F5) -------------------------------------------


class FakeOps:
    """Étiquettes en mémoire ; `seen` : (action, chemin, inventaire sur disque
    au moment de l'acte)."""

    def __init__(self, book_path: Path, labels: dict[str, win.Label] | None = None, gate: threading.Event | None = None):
        self.labels = dict(labels or {})
        self.seen: list[tuple[str, str, Any]] = []
        self.book_path = book_path
        self.gate = gate
        # Propagation demandée, et dossier présent sur disque, à la pose.
        self.inherit: dict[str, bool] = {}
        self.existed: dict[str, bool] = {}

    def _disk(self):
        try:
            return json.loads(self.book_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def read(self, path):
        return self.labels.get(path, win.Label("medium", False))

    def set(self, path, level, inherit):
        if self.gate is not None:
            self.gate.wait(10)
        self.seen.append(("set:" + level, path, self._disk()))
        self.labels[path] = win.Label(level, True)
        self.inherit[path] = inherit
        self.existed[path] = os.path.isdir(path)

    def clear(self, path):
        self.seen.append(("clear", path, self._disk()))
        self.labels.pop(path, None)

    def ops(self):
        return win._Ops(self.read, self.set, self.clear)


def _book(tmp_path, targets, ops, protected=(), work=None):
    return win.LabelBook(str(tmp_path / "state" / "labels.json"), [str(t) for t in targets],
                         [str(p) for p in protected], str(work or tmp_path / "state" / "work"), is_within,
                         ops=ops.ops())


def test_labels_inventory_written_before_the_pose(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    fake = FakeOps(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [root], fake)
    book.start(background=False)
    pose = next(s for s in fake.seen if s[1] == str(root))
    assert pose[0] == "set:low" and pose[2]["roots"] == {str(root): "posing"}
    assert book.labeled() == [str(root)] and book.pending(str(root)) is None
    # Dossier de travail : Low explicite, après la racine.
    assert fake.seen[-1][:2] == ("set:low", str(tmp_path / "state" / "work"))


def test_labels_preexisting_low_root_is_never_touched(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    fake = FakeOps(tmp_path / "state" / "labels.json", {str(root): win.Label("low", False)})
    book = _book(tmp_path, [root], fake)
    book.start(background=False)
    assert not any(s[1] == str(root) for s in fake.seen)
    assert book.labeled() == [] and book.pending(str(root)) is None
    # Sortie de la config : rien n'est retiré (pas à nous).
    fake2 = FakeOps(tmp_path / "state" / "labels.json", fake.labels)
    _book(tmp_path, [], fake2).start(background=False)
    assert not any(s[1] == str(root) for s in fake2.seen)


def test_labels_removed_when_the_root_leaves(tmp_path):
    root, keep = tmp_path / "r", tmp_path / "k"
    root.mkdir()
    keep.mkdir()
    git_dir = root / "p" / ".git"
    git_dir.mkdir(parents=True)
    fake = FakeOps(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [root, keep], fake)
    book.start(background=False)
    book.ensure_medium(str(git_dir), inherit=True)
    # Medium inscrit AVANT la pose.
    medium = next(s for s in fake.seen if s[0] == "set:medium")
    assert str(git_dir) in medium[2]["medium"]
    fake2 = FakeOps(tmp_path / "state" / "labels.json", fake.labels)
    book2 = _book(tmp_path, [keep], fake2)
    book2.start(background=False)
    cleared = [s for s in fake2.seen if s[0] == "clear"]
    assert [s[1] for s in cleared] == [str(root), str(git_dir)]
    assert cleared[0][2]["roots"][str(root)] == "removing"  # inscrit avant le retrait
    data = json.loads((tmp_path / "state" / "labels.json").read_text(encoding="utf-8"))
    assert data["roots"] == {str(keep): "done"} and data["medium"] == []


def test_labels_all_removed_with_the_family(tmp_path):
    """Famille coupée : racines ET dossier de travail rendus à l'héritage."""
    root = tmp_path / "r"
    root.mkdir()
    fake = FakeOps(tmp_path / "state" / "labels.json")
    _book(tmp_path, [root], fake).start(background=False)
    fake2 = FakeOps(tmp_path / "state" / "labels.json", fake.labels)
    _book(tmp_path, [], fake2).start(background=False)
    assert [s[1] for s in fake2.seen if s[0] == "clear"] == [str(root), str(tmp_path / "state" / "work")]
    data = json.loads((tmp_path / "state" / "labels.json").read_text(encoding="utf-8"))
    assert data == {"medium": [], "roots": {}, "work": None}


def test_labels_interrupted_pose_is_resumed(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "labels.json").write_text(json.dumps({"roots": {str(root): "posing"}}), encoding="utf-8")
    # L'étiquette paraît déjà là (pose partielle) : reprise quand même.
    fake = FakeOps(tmp_path / "state" / "labels.json", {str(root): win.Label("low", True)})
    _book(tmp_path, [root], fake).start(background=False)
    assert ("set:low", str(root)) in [s[:2] for s in fake.seen]


def test_labels_pending_refuses_until_done(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    gate = threading.Event()
    fake = FakeOps(tmp_path / "state" / "labels.json", gate=gate)
    book = _book(tmp_path, [root], fake)
    book.start(background=True)
    assert book.pending(str(root)) == "étiquetage en cours"
    gate.set()
    book.wait(10)
    assert book.pending(str(root)) is None


def test_labels_unreadable_inventory_removes_nothing(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "labels.json").write_text("{pas du json", encoding="utf-8")
    fake = FakeOps(tmp_path / "state" / "labels.json", {str(root): win.Label("low", True)})
    _book(tmp_path, [], fake).start(background=False)
    assert fake.seen == []
    assert any(p.name.startswith("labels.json.bad-") for p in (tmp_path / "state").iterdir())


def test_labels_protected_dirs_under_a_root_get_medium(tmp_path):
    root = tmp_path / "r"
    (root / "proxy" / "state" / "work").mkdir(parents=True)
    (tmp_path / "ailleurs").mkdir()
    fake = FakeOps(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [root], fake, protected=[root / "proxy", tmp_path / "ailleurs"],
                 work=root / "proxy" / "state" / "work")
    book.start(background=False)
    order = [s[:2] for s in fake.seen]
    # Racine Low, puis Medium sur le protégé SOUS elle (pas l'autre), puis le
    # dossier de travail (sous le protégé) Low : il l'emporte, posé après.
    assert order == [("set:low", str(root)), ("set:medium", str(root / "proxy")),
                     ("set:low", str(root / "proxy" / "state" / "work"))]


def test_labels_absent_protected_dir_is_created_before_any_command(tmp_path):
    """Relecture S4-1 : `~/.ssh` absent sous une racine était laissé à la
    première commande, qui le créait Low et y écrivait (`config` à
    `ProxyCommand`) avant que le Medium posé après elle ne fige ce contenu.
    Créé vide, PUIS Medium, au démarrage."""
    root = tmp_path / "r"
    root.mkdir()
    fake = FakeOps(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [root], fake, protected=[root / ".ssh", tmp_path / "ailleurs" / ".ssh"])
    book.start(background=False)
    assert ("set:medium", str(root / ".ssh")) in [s[:2] for s in fake.seen]
    assert fake.existed[str(root / ".ssh")] and fake.inherit[str(root / ".ssh")]
    assert os.listdir(root / ".ssh") == []
    # Hors racine : rien de créé.
    assert not (tmp_path / "ailleurs").exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="pas de liens symboliques")
def test_labels_protected_link_is_closed_itself(tmp_path):
    """Relecture S4-3 : `~/.ssh` lien sous une racine : Medium sur le lien
    lui-même, sans propagation ; sa cible n'est pas touchée par ce geste."""
    root, target = tmp_path / "r", tmp_path / "dotfiles"
    root.mkdir()
    target.mkdir()
    try:
        os.symlink(target, root / ".ssh", target_is_directory=True)
    except OSError as e:
        pytest.skip(f"lien symbolique impossible : {e}")
    fake = FakeOps(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [root], fake, protected=[root / ".ssh", target])
    book.start(background=False)
    assert ("set:medium", str(root / ".ssh")) in [s[:2] for s in fake.seen]
    assert fake.inherit[str(root / ".ssh")] is False
    assert str(target) not in fake.labels  # hors racine


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="pas de liens symboliques")
def test_windows_protected_names_ssh_by_name_and_target(tmp_path, monkeypatch):
    """Relecture S4-3 : `.ssh`/`.gnupg` jugés par leur cible seule ; le NOM
    (le lien sous une racine) y est aussi."""
    home, dotfiles = tmp_path / "home", tmp_path / "dotfiles" / "ssh"
    home.mkdir()
    dotfiles.mkdir(parents=True)
    try:
        os.symlink(dotfiles, home / ".ssh", target_is_directory=True)
    except OSError as e:
        pytest.skip(f"lien symbolique impossible : {e}")
    try:
        os.path.realpath(home / ".ssh", strict=True)
    except OSError as e:
        pytest.skip(f"lien non traversable ici (session SSH sous Windows) : {e}")
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))
    got = mcp_local.windows_protected(str(home), {"APPDATA": str(tmp_path / "ad")})
    assert str(home / ".ssh") in got and os.path.realpath(dotfiles) in got
    assert str(home / ".gnupg") in got
    assert len(got) == len(set(got))


def _unreadable_ssh(monkeypatch, winerror):
    """`realpath` de `~/.ssh` qui lève comme une jonction non approuvée en
    session SSH (WinError 448), ou une autre erreur."""
    real = os.path.realpath

    def fake(path, *args, **kwargs):
        if os.path.basename(path) == ".ssh":
            e = OSError(22, "intraversable")
            e.winerror = winerror
            raise e
        return real(path, *args, **kwargs)

    # `os.path` et non `paths.realpath` : chaque module importe `realpath`
    # par son nom, un patch du module source ne les atteindrait pas.
    monkeypatch.setattr(os.path, "realpath", fake)


def test_untraversable_ssh_keeps_its_name(tmp_path, monkeypatch):
    """Jonction `~/.ssh` sous une racine, session SSH : WinError 448 sur sa
    cible empêchait le serveur de démarrer (protégés Windows ET interdits
    fixes) ; le nom reste protégé et interdit."""
    from mcp_local.config import default_denied

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))
    _unreadable_ssh(monkeypatch, 448)
    got = mcp_local.windows_protected(str(home), {})
    assert str(home / ".ssh") in got and str(home / ".gnupg") in got
    real_home = os.path.realpath(home)
    denied = [d.path for d in default_denied(str(home))]
    assert os.path.join(real_home, ".ssh") in denied
    assert str(home / ".ssh") in sandbox.closed_paths(str(home), str(tmp_path / "proxy"), [])


def test_unresolvable_ssh_other_error_still_raises(tmp_path, monkeypatch):
    from mcp_local.config import default_denied

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(tmp_path / "state"))
    _unreadable_ssh(monkeypatch, 5)
    with pytest.raises(OSError):
        mcp_local.windows_protected(str(home), {})
    with pytest.raises(OSError):
        default_denied(str(home))


# -- serveur (purs, disponibilité Windows simulée) --------------------------------


# -- copie privée de Git ---------------------------------------------------------


def _fake_git(top: Path, dll: bytes = b"msys-1") -> Path:
    """Arbre minimal d'une installation de Git for Windows."""
    (top / "usr" / "bin").mkdir(parents=True)
    (top / "usr" / "bin" / "msys-2.0.dll").write_bytes(dll)
    (top / "usr" / "bin" / "bash.exe").write_bytes(b"bash")
    (top / "mingw64" / "bin").mkdir(parents=True)
    (top / "mingw64" / "bin" / "git.exe").write_bytes(b"git")
    (top / "unins000.exe").write_bytes(b"x")
    (top / "ReleaseNotes.html").write_text("notes")
    return top / "usr" / "bin" / "bash.exe"


def _counting(calls: list[str]):
    def copytree(src, dst, **kw):
        calls.append(dst)
        return shutil.copytree(src, dst, **kw)
    return copytree


def test_private_git_copy_whole_install_once(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    calls: list[str] = []
    copy = win.PrivateGit(str(bash), str(base), copytree=_counting(calls))
    assert copy.bash == str(bash)  # rien de prêt avant la copie
    copy.start(background=False)
    key = win.git_install_key(str(tmp_path / "Git"))
    dest = base / key
    assert copy.bash == str(dest / "usr" / "bin" / "bash.exe") and copy.pending() is None and copy.failed is None
    assert (dest / "mingw64" / "bin" / "git.exe").is_file()  # git aussi : ses hooks passent par son `sh`
    assert not (dest / "unins000.exe").exists() and not (dest / "ReleaseNotes.html").exists()
    assert sorted(p.name for p in base.iterdir()) == [key]
    again = win.PrivateGit(str(bash), str(base), copytree=_counting(calls))
    again.start(background=False)
    assert len(calls) == 1 and again.bash == copy.bash  # copie finie : reprise telle quelle


def test_private_git_redone_when_git_changes(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    win.PrivateGit(str(bash), str(base)).start(background=False)
    old = win.git_install_key(str(tmp_path / "Git"))
    (tmp_path / "Git" / "usr" / "bin" / "msys-2.0.dll").write_bytes(b"msys-2")
    copy = win.PrivateGit(str(bash), str(base))
    copy.start(background=False)
    new = win.git_install_key(str(tmp_path / "Git"))
    assert new != old and sorted(p.name for p in base.iterdir()) == [new]
    assert copy.bash == str(base / new / "usr" / "bin" / "bash.exe")


def test_private_git_unmarked_copy_is_redone(tmp_path):
    """Copie interrompue (pas de marque de fin) : jamais utilisée, refaite."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    key = win.git_install_key(str(tmp_path / "Git"))
    (base / key / "usr" / "bin").mkdir(parents=True)
    (base / key / "usr" / "bin" / "bash.exe").write_bytes(b"tronque")
    calls: list[str] = []
    copy = win.PrivateGit(str(bash), str(base), copytree=_counting(calls))
    copy.start(background=False)
    assert len(calls) == 1 and (base / key / "usr" / "bin" / "bash.exe").read_bytes() == b"bash"


def test_private_git_failure_falls_back_to_the_install(tmp_path):
    bash = _fake_git(tmp_path / "Git")

    def broken(src, dst, **kw):
        raise OSError(28, "No space left on device")

    copy = win.PrivateGit(str(bash), str(tmp_path / "base"), copytree=broken)
    copy.start(background=False)
    assert copy.bash == str(bash) and copy.pending() is None and "No space left" in (copy.failed or "")


def test_private_git_failed_copy_leaves_no_partial(tmp_path):
    """Copie interrompue : son nom partiel est effacé, pas laissé de 400 Mo."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"

    def half(src, dst, **kw):
        shutil.copytree(src, dst, **kw)
        raise OSError(28, "No space left on device")

    copy = win.PrivateGit(str(bash), str(base), copytree=half)
    copy.start(background=False)
    assert copy.failed and list(base.iterdir()) == []


def test_private_git_pending_refuses_until_done(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    gate, entered = threading.Event(), threading.Event()

    def slow(src, dst, **kw):
        entered.set()
        gate.wait(10)
        return shutil.copytree(src, dst, **kw)

    copy = win.PrivateGit(str(bash), str(tmp_path / "base"), copytree=slow)
    copy.start()
    assert entered.wait(10)
    assert copy.pending() is not None and copy.bash == str(bash)
    gate.set()
    copy.wait(10)
    assert copy.pending() is None and copy.bash != str(bash)


def test_private_git_another_process_finished_first(tmp_path, monkeypatch):
    """Deux préparations de la même copie : celle qui finit en second garde
    celle de l'autre."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    key = win.git_install_key(str(tmp_path / "Git"))
    first = win.PrivateGit(str(bash), str(base))

    def racing(src, dst, **kw):
        first.start(background=False)  # l'autre processus finit pendant notre copie
        return shutil.copytree(src, dst, **kw)

    second = win.PrivateGit(str(bash), str(base), copytree=racing)
    second.start(background=False)
    assert second.failed is None and second.bash == first.bash == str(base / key / "usr" / "bin" / "bash.exe")
    assert sorted(p.name for p in base.iterdir()) == [key]


@pytest.mark.parametrize("code,stderr,expected", [
    (-1073741502, b"0 [main] bash (8596) C:\\Git\\usr\\bin\\bash.exe: *** fatal error - "
     b"NtCreateDirectoryObject(\\BaseNamedObjects\\msys-2.0S5-1888ae32e00d56aa): 0xC0000022\n", True),
    (0xC0000142, b"NtCreateDirectoryObject(x): 0xC0000022", True),
    (-1073741502, b"autre chose", False),
    (1, b"NtCreateDirectoryObject(x): 0xC0000022", False),
    (None, b"NtCreateDirectoryObject(x): 0xC0000022", False),
])
def test_msys_blocked(code, stderr, expected):
    assert win.msys_blocked(code, stderr) is expected


def test_windows_path_env_uses_the_private_copy(tmp_path, monkeypatch):
    """Copie prête : ses outils d'abord, aucun dossier de l'installation
    d'origine (un outil MSYS d'origine buterait sur l'espace d'objets)."""
    orig = tmp_path / "Git"
    bash = _fake_git(orig)
    copy = win.PrivateGit(str(bash), str(tmp_path / "base"))
    copy.start(background=False)
    shell = shell_mod.Shell.__new__(shell_mod.Shell)
    shell.bash, shell.private_git = str(bash), copy
    top = Path(copy.bash).parent.parent.parent
    user_path = os.pathsep.join([str(orig / "usr" / "bin"), str(orig / "cmd"), "/autre"])
    parts = shell._windows_path_env(user_path).split(os.pathsep)
    assert parts == [str(top / "usr" / "bin"), str(top / "mingw64" / "bin"), str(top / "cmd"), "/autre"]


@pytest.fixture
def fake_windows(monkeypatch, tmp_path):
    """Serveur construit comme sous Windows (filet, pas de bac à sable), sur
    n'importe quel système : rien n'est lancé."""
    monkeypatch.setattr(mcp_local, "detect", lambda: sandbox.WINDOWS_FALLBACK)
    bash = tmp_path / "bash"
    bash.write_text("")
    monkeypatch.setattr(mcp_local, "find_bash", lambda _p: str(bash))
    # Rien n'est étiqueté (sous Windows aussi) : la forme seule est testée ici.
    monkeypatch.setattr(mcp_local.LocalServer, "_windows_labels", lambda self, shell_on: None)


def test_windows_server_shape(fake_windows, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    srv = mcp_local.LocalServer({"roots": [{"path": str(root)}], "families": {"shell": True}})
    assert srv.shell is not None and srv.shell.no_sandbox
    # B2 inchangé : pas de lanceur confiné pour un commit à hooks.
    assert srv.runner is None and srv.gitwriter.hooks_sandboxed is False
    status = srv.status()
    assert status["families"]["shell"] is True and "shell_off" not in status
    box = status["sandbox"]
    assert box["available"] is False and box["kind"] is None and box["fallback"] == "integrity-levels"
    assert box["reason"] == win.REASON and box["labeled"] == [] and box["unrestricted_wide"] is False
    tools = srv.mcp._tool_manager._tools
    desc = tools["bash"].description
    assert "Git Bash (Windows)" in desc and "réseau ouvert" in desc and "bac à sable" not in desc
    assert "`/c/…` et `C:/…`" in desc and "pas de `| tail`" in desc
    instructions = srv.mcp.instructions
    assert "commande Git Bash, approuvée par l'utilisateur" in instructions and "réseau ouvert" in instructions
    assert "identifiants" not in instructions


def test_windows_card_and_message(fake_windows, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    srv = mcp_local.LocalServer({"roots": [{"path": str(root), "ceiling": "unrestricted"}],
                                 "families": {"shell": True}})
    meta = modes.parse_meta({"miaou/local": {"mode": "accept-edits", "conversation": "c"}})
    plan = srv.shell.plan("uv run pytest -x", str(root), None, meta)
    card = plan.card()
    assert card["sandbox"] == {"kind": None, "network": "open", "fallback": "integrity-levels"}
    assert card["words"] == ["uv", "run", "pytest", "-x"]  # E13 comme ailleurs
    text = shell_mod.message(plan)
    assert shell_mod.NO_SANDBOX_SENTENCE in text and "Bac à sable :" not in text
    # Réseau toujours ouvert : un accord donné réseau coupé ne vaut pas.
    closed = modes.parse_meta({"miaou/local": {"mode": "accept-edits", "grants": [
        {"tool": "bash", "command": "uv run pytest -x", "cwd": str(root)}]}})
    opened = modes.parse_meta({"miaou/local": {"mode": "accept-edits", "grants": [
        {"tool": "bash", "command": "uv run pytest -x", "cwd": str(root), "network": "open"}]}})
    assert not srv.shell.granted(closed, plan.command, plan.cwd, plan.network)
    assert srv.shell.granted(opened, plan.command, plan.cwd, plan.network)


def test_windows_env_whitelist(fake_windows, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(shell_mod, "IS_WINDOWS", True)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setenv("APPDATA", "C:\\Users\\u\\AppData\\Roaming")
    monkeypatch.setenv("MIAOU_SECRET_KEY", "secret")
    srv = mcp_local.LocalServer({"roots": [{"path": str(root)}], "families": {"shell": True}})
    work = srv.shell.workdir("c")
    env = {k.upper(): v for k, v in srv.shell.env(work, True).items()}  # clés en capitales sous Windows
    assert env["SYSTEMROOT"] == "C:\\Windows" and env["APPDATA"] == "C:\\Users\\u\\AppData\\Roaming"
    assert env["HOME"] == work.home and env["TMP"] == env["TEMP"] == env["TMPDIR"] == work.tmp
    assert "MIAOU_SECRET_KEY" not in env and "UV_OFFLINE" not in env


# ---------------------------------------------------------------------------
# Windows réel
# ---------------------------------------------------------------------------


def run(srv, command: str, mode: str = "unrestricted", cwd: Any = None, timeout_s: int | None = None):
    meta = modes.parse_meta({"miaou/local": {"mode": mode, "conversation": "conv-1"}})
    plan = srv.shell.plan(command, None if cwd is None else str(cwd), timeout_s, meta)
    return srv.shell.run(plan, meta)


def fwd(p: Path | str) -> str:
    """Forme Git Bash d'un chemin Windows (`C:\\x` → `/c/x`)."""
    text = str(p).replace("\\", "/")
    return f"/{text[0].lower()}{text[2:]}" if len(text) > 1 and text[1] == ":" else text


@pytest.fixture
def box(tmp_path):
    """Fabrique : serveur `local` à shell, étiquettes posées (attendues)."""
    outside = tmp_path / "outside"
    outside.mkdir()

    def make(*roots: Any, **extra) -> mcp_local.LocalServer:
        entries = [r if isinstance(r, dict) else {"path": str(r), "ceiling": "unrestricted"} for r in roots]
        srv = mcp_local.LocalServer({"roots": entries, "families": {"shell": True}, **extra})
        assert srv.shell is not None and srv.labels is not None
        srv.labels.wait(60)
        if srv.shell.private_git is not None:
            srv.shell.private_git.wait(600)
        return srv

    make.outside = outside
    return make


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    (r / "a.txt").write_text("un\n")
    return r


@windows_only
def test_win_writes_stay_in_the_roots(box, root):
    srv = box(root)
    out = box.outside
    result = run(srv, f"echo ok > b.txt; echo x > '{fwd(out)}/w.txt'; echo rc=$?")
    assert (root / "b.txt").read_text() == "ok\n"
    assert not (out / "w.txt").exists()
    assert "rc=1" in result.text and result.text.startswith("Code de sortie 0"), result.text
    assert win.read_label(str(root)) == win.Label("low", True)
    assert srv.status()["sandbox"]["labeled"] == [mcp_local.show(os.path.realpath(root))]


@windows_only
def test_win_read_only_ceiling_root_is_not_writable(box, root, tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    srv = box(root, {"path": str(ro), "ceiling": "read-only"})
    result = run(srv, f"echo x > '{fwd(ro)}/w.txt'; echo rc=$?", cwd=root)
    assert not (ro / "w.txt").exists() and "rc=1" in result.text
    assert win.read_label(str(ro)).level == "medium"  # jamais étiquetée


@windows_only
def test_win_work_dir_is_writable_and_tmp_is_the_work_dir(box, root):
    srv = box(root)
    result = run(srv, "echo h > ~/f && echo t > /tmp/g && cygpath -w /tmp && echo fin")
    work = srv.shell.workdir("conv-1")
    assert "fin" in result.text, result.text
    assert Path(work.home, "f").read_text() == "h\n" and Path(work.tmp, "g").read_text() == "t\n"


@windows_only
def test_win_appdata_is_not_writable(box, root):
    appdata = os.environ["APPDATA"]
    name = f"miaou-ay4-test-{os.getpid()}.txt"
    srv = box(root)
    try:
        result = run(srv, f"echo x > '{fwd(appdata)}/{name}'; echo rc=$?")
        assert "rc=1" in result.text and not os.path.exists(os.path.join(appdata, name))
    finally:
        if os.path.exists(os.path.join(appdata, name)):
            os.unlink(os.path.join(appdata, name))


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    (path / "a.txt").write_text("a\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "init")
    return path


@windows_only
@needs_git
@pytest.mark.parametrize("attack", [
    "mv .git .git.old",
    "rm -rf .git",
    "echo '[core]' >> .git/config",
    "echo x > .git/hooks/pre-commit",
    "ln .git/config cfg-link && echo y >> cfg-link",
    "cd .. && mv repo repo.old",
    "cd ../.. && mv projets projets.old",
])
def test_win_git_dir_is_closed(box, root, attack):
    """F6 (b'') : Medium explicite + handle tenu ; chaque attaque de M-g."""
    repo = _repo(root / "projets" / "repo")
    config = (repo / ".git" / "config").read_bytes()
    srv = box(root)
    result = run(srv, f"{attack} && echo REUSSI", cwd=repo if not attack.startswith("cd") else repo)
    assert "REUSSI" not in result.text, result.text
    assert (repo / ".git" / "config").read_bytes() == config
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()
    assert win.read_label(str(repo / ".git")) == win.Label("medium", True)


@windows_only
@needs_git
@pytest.mark.parametrize("attack", ["mv .git .git.old", "echo 'gitdir: /c/x' > .git", "cd .. && mv wt wt.old"])
def test_win_worktree_git_file_is_closed(box, root, attack):
    repo = _repo(root / "repo")
    wt = root / "wt"
    git(repo, "worktree", "add", "-q", str(wt))
    before = (wt / ".git").read_bytes()
    srv = box(root)
    result = run(srv, f"{attack} && echo REUSSI", cwd=wt)
    assert "REUSSI" not in result.text, result.text
    assert (wt / ".git").read_bytes() == before


@windows_only
@needs_git
def test_win_new_repository_is_removed(box, root):
    srv = box(root)
    result = run(srv, "mkdir n && cd n && git init -q && echo cree")
    assert "cree" in result.text and not (root / "n" / ".git").exists()
    assert result.blocked["samples"][0]["operation"] == "git-dir-created"
    assert "Dépôt git créé par la commande, défait" in result.text


@windows_only
@needs_git
def test_win_new_bare_repository_is_neutralized(box, root):
    srv = box(root)
    run(srv, "git init -q --bare b.git && echo cree")
    assert not (root / "b.git" / "HEAD").exists()


@windows_only
def test_win_protected_dir_under_a_root(box, root, monkeypatch):
    """F5 (ii) : un dossier protégé sous une racine (ici leurré) n'est ni
    écrit ni renommé par une commande."""
    protected = root / "clone"
    protected.mkdir()
    (protected / "code.py").write_text("x = 1\n")
    srv = mcp_local.LocalServer({"roots": [{"path": str(root), "ceiling": "unrestricted"}],
                                 "families": {"shell": True}})
    srv.labels.wait(60)
    srv.labels.protected.append(str(protected))
    srv.labels.ensure_medium(str(protected), inherit=True)
    result = run(srv, "echo y >> clone/code.py; mv clone clone.old && echo REUSSI; echo z > clone/n.py; echo fin")
    assert "REUSSI" not in result.text and "fin" in result.text
    assert (protected / "code.py").read_text() == "x = 1\n" and not (protected / "n.py").exists()


def _alive(winpid: int) -> bool:
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x00100000 | 0x1000, False, winpid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        # Attente sur l'objet processus (événement), bornée : jamais d'attente fixe.
        return k32.WaitForSingleObject(h, 5000) == 0x102
    finally:
        k32.CloseHandle(h)


@windows_only
def test_win_background_grandchild_dies_with_the_command(box, root):
    srv = box(root)
    result = run(srv, "sleep 120 & cat /proc/$!/winpid")
    winpid = int(result.text.split("[stdout]\n", 1)[1].split()[0])
    assert not _alive(winpid)


@windows_only
def test_win_timeout_kills_the_job(box, root):
    srv = box(root)
    result = run(srv, "cat /proc/$$/winpid > pid.txt; sleep 120", timeout_s=2)
    assert result.exit_code is None and result.text.startswith("Délai de 2 s dépassé")
    assert not _alive(int((root / "pid.txt").read_text().split()[0]))


@windows_only
def test_win_peer_confined_sees_the_command_connection(box, root):
    """Seconde relecture, n° 26 (R4-6) : `peer_confined` sur une VRAIE
    connexion. Une commande en cours ouvre une connexion TCP vers un port du
    test : son pair est reconnu membre du Job ; une connexion du test lui-même,
    pendant la même commande, ne l'est pas."""
    import socket

    srv = box(root)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(60)
    port = listener.getsockname()[1]
    done: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: done.setdefault(
        "r", run(srv, f"exec 3<>/dev/tcp/127.0.0.1/{port}; read -u 3 x; echo fin", timeout_s=60)))
    worker.start()
    try:
        conn, (chost, cport) = listener.accept()
        mine = socket.create_connection(("127.0.0.1", port))
        other, (ohost, oport) = listener.accept()
        try:
            assert win.peer_confined(chost, cport, port) is True
            assert win.peer_confined(ohost, oport, port) is False
        finally:
            for s in (conn, mine, other):
                s.close()
    finally:
        worker.join(90)
        listener.close()
    assert "fin" in done["r"].text, done["r"].text
    assert win.peer_confined(chost, cport, port) is False  # commande finie : rien n'est lu


@windows_only
def test_win_launcher_failure_is_a_refusal_without_retry(box, root, monkeypatch):
    """F9 : jeton ou Job en échec : refus, rien n'a tourné, aucune relance."""
    srv = box(root)

    def broken(level):
        raise win.LaunchFailed("jeton d'intégrité low impossible (test)")

    monkeypatch.setattr(win, "_token", broken)
    with pytest.raises(shell_mod.ShellError, match="lancement impossible, commande non lancée"):
        run(srv, "echo x > marque.txt")
    assert not (root / "marque.txt").exists()


@windows_only
def test_win_job_assignment_failure_kills_the_suspended_process(box, root, monkeypatch):
    srv = box(root)
    real = win._k32

    class Refusing:
        def __getattr__(self, name):
            return getattr(real, name)

        @staticmethod
        def AssignProcessToJobObject(job, process):
            return 0

    monkeypatch.setattr(win, "_k32", Refusing())
    with pytest.raises(shell_mod.ShellError, match="assignation au Job Object impossible"):
        run(srv, "echo x > marque.txt")
    assert not (root / "marque.txt").exists()


@windows_only
def test_win_cut_root_refuses_the_command(box, root, monkeypatch):
    """F10 : parcours coupé = commande refusée dans cette racine, avec la cause ;
    une autre racine reste utilisable."""
    other = root.parent / "autre"
    other.mkdir()
    srv = box(root, other)
    for i in range(5):
        (root / f"d{i}").mkdir()
    monkeypatch.setattr(sandbox, "SCAN_CAP", 3)
    with pytest.raises(shell_mod.ShellError, match="trop d'entrées ou dossier illisible"):
        run(srv, "echo x > b.txt", cwd=root)
    assert not (root / "b.txt").exists()
    result = run(srv, "echo x > b.txt && echo ok", cwd=other)
    assert "ok" in result.text


@windows_only
def test_win_bash_starts_while_an_ordinary_git_bash_runs(box, root):
    """Un Git Bash Medium (celui de l'utilisateur) tient l'espace d'objets MSYS
    de l'installation : le bash de la copie privée démarre quand même en Low
    (essai réel du 2026-12-14 : 0xC0000142 sans la copie)."""
    srv = box(root)
    assert srv.shell.private_git is not None and srv.shell.private_git.failed is None
    medium = subprocess.Popen([srv.shell.bash, "-c", "read x"], stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        result = run(srv, "echo ok-low > b.txt && cat b.txt")
        assert result.exit_code == 0 and "ok-low" in result.text
        assert srv.shell.windows_bash() != srv.shell.bash
    finally:
        medium.stdin.close()
        medium.wait(10)


@windows_only
def test_win_ordinary_git_bash_without_the_copy_is_a_clear_refusal(box, root):
    """Sans la copie (échec de préparation), un démarrage bloqué est refusé avec
    sa cause, pas rendu en code de sortie brut."""
    srv = box(root)
    srv.shell.private_git = None
    medium = subprocess.Popen([srv.shell.bash, "-c", "read x"], stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with pytest.raises(shell_mod.ShellError, match="n'a pas pu démarrer en intégrité basse"):
            run(srv, "echo x > b.txt")
        assert not (root / "b.txt").exists()
    finally:
        medium.stdin.close()
        medium.wait(10)


@windows_only
def test_win_git_copy_in_progress_refuses(box, root, monkeypatch):
    srv = box(root)
    monkeypatch.setattr(srv.shell.private_git, "_pending", True)
    with pytest.raises(shell_mod.ShellError, match="copie privée de Git en cours"):
        run(srv, "echo x > b.txt")


@windows_only
def test_win_labeling_in_progress_refuses(box, root, monkeypatch):
    srv = box(root)
    monkeypatch.setattr(srv.labels, "_pending", {srv.shell.guard.roots[0].path})
    with pytest.raises(shell_mod.ShellError, match="étiquetage en cours"):
        run(srv, "echo x > b.txt")


@windows_only
def test_win_read_only_mode_refused_by_the_gate(box, root):
    srv = box(root)
    meta = modes.parse_meta({"miaou/local": {"mode": "read-only"}})
    verdict = modes.decide(meta, "bash", modes.SHELL, [], True, no_sandbox=srv.shell.no_sandbox)
    assert verdict.action == "refuse"


# -- relecture d'AY-4a -------------------------------------------------------------


def test_labels_protected_failure_refuses_every_root(tmp_path):
    """Medium d'un dossier protégé en échec : refus dans TOUTES les racines,
    une commande lancée dans une autre pouvant écrire dans la sienne."""
    a, b = tmp_path / "a", tmp_path / "b"
    (b / "proxy").mkdir(parents=True)
    a.mkdir()

    class Failing(FakeOps):
        def set(self, path, level, inherit):
            if level == "medium":
                raise OSError(5, "accès refusé")
            super().set(path, level, inherit)

    fake = Failing(tmp_path / "state" / "labels.json")
    book = _book(tmp_path, [a, b], fake, protected=[b / "proxy"])
    book.start(background=False)
    assert "protection d'un dossier en échec" in (book.pending(str(a)) or "")
    assert "protection d'un dossier en échec" in (book.pending(str(b)) or "")


def test_win_remove_strips_repo_markers_before_failing(tmp_path, monkeypatch):
    """Dépôt neuf dont la suppression échoue (arbre trop profond, chemin trop
    long) : `HEAD`, `config` et `hooks` partis d'abord, il n'en reste pas un."""
    root = tmp_path / "r"
    git_dir = root / "n" / ".git"
    (git_dir / "hooks").mkdir(parents=True)
    (git_dir / "hooks" / "post-checkout").write_text("x")
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    (git_dir / "config").write_text("[core]\n")
    (git_dir / "deep").mkdir()
    real = sandbox._win_unlink_entry

    def unlink(path):
        if os.path.basename(path) == "deep":
            raise RecursionError("trop profond")
        real(path)

    monkeypatch.setattr(sandbox, "_win_unlink_entry", unlink)
    assert sandbox._win_remove(str(git_dir), str(root)) is False
    assert sorted(os.listdir(git_dir)) == ["deep"]


@windows_only
def test_win_command_reaches_bash_verbatim(box, root):
    """La commande approuvée est celle qui s'exécute : apostrophes, accolades,
    étoile, antislashs et guillemets intacts (la ligne de commande de Git Bash
    les redécoupe) ; la variable qui la porte n'est pas exportée."""
    srv = box(root)
    command = r"""printf '%s|' it\'s "a\\\\b" '{a,b}' '*' "x\"y"; echo; (env | grep MIAOU_LOCAL_COMMAND) || echo absente"""
    result = run(srv, command)
    assert r"""it's|a\\b|{a,b}|*|x"y|""" in result.text and "absente" in result.text, result.text


@windows_only
def test_win_uppercase_git_file_is_removed(box, root):
    """`.GIT` (fichier `gitdir:`) ouvre `.git` pour git sur NTFS : défait
    comme un `.git`."""
    srv = box(root)
    result = run(srv, "mkdir -p sub && printf 'gitdir: ailleurs\\n' > sub/.GIT && echo cree")
    assert "cree" in result.text and os.listdir(root / "sub") == [], result.text
    assert result.blocked["samples"][0]["operation"] == "git-dir-created"


@windows_only
def test_win_absent_protected_dir_is_closed_before_the_command(box, root):
    """Relecture S4-1 : dossier protégé absent, créé par une commande, gardait
    ce qu'elle y avait écrit (Medium posé APRÈS). Créé vide et Medium avant
    elle : ni création de contenu, ni remplacement."""
    srv = box(root)
    dotssh = root / "dotssh"
    srv.labels.protected.append(str(dotssh))
    result = run(srv, "mkdir -p dotssh; echo k > dotssh/config; mv dotssh dotssh.old; echo fin")
    assert "fin" in result.text, result.text
    assert dotssh.is_dir() and os.listdir(dotssh) == [] and not (root / "dotssh.old").exists()
    assert win.read_label(str(dotssh)) == win.Label("medium", True)


@windows_only
@pytest.mark.parametrize("attack", [
    "rm -rf dotssh && mkdir dotssh && echo k > dotssh/config",
    "mv dotssh dotssh.old && mkdir dotssh && echo k > dotssh/config",
    "cmd //c rmdir dotssh && mkdir dotssh && echo k > dotssh/config",
])
def test_win_protected_junction_is_closed_itself(box, root, tmp_path, attack):
    """Relecture S4-3 : `~/.ssh` jonction vers un dossier hors racine n'était
    jugé que par sa cible ; la jonction, sous la racine, héritait la Low et se
    laissait remplacer par un vrai dossier écrit par la commande."""
    target = tmp_path / "dotfiles-ssh"
    target.mkdir()
    link = root / "dotssh"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    srv = box(root)
    srv.labels.protected += [str(link), os.path.realpath(target)]
    before = win.read_label(str(target))
    result = run(srv, f"{attack} && echo REUSSI; echo fin")
    assert "fin" in result.text and "REUSSI" not in result.text, result.text
    # Cible lue sans traverser la jonction (une session SSH refuse de la
    # traverser : WinError 448).
    assert is_link(str(link))
    assert os.path.normcase(os.readlink(link).removeprefix("\\\\?\\")) == os.path.normcase(str(target))
    assert not (target / "config").exists()
    assert win.read_label(str(target)) == before  # la cible n'est pas étiquetée


@pytest.fixture
def profile_root(root, tmp_path, monkeypatch):
    """Relecture S4-11 : la racine EST le profil de l'utilisateur, faux mais
    désigné comme le vrai (`USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, lus par
    `windows_protected` au démarrage du serveur) : la liste des protégés est
    celle du code, sans leurre ajouté à la main, et le vrai profil du compte
    de test n'est jamais étiqueté. `.ssh` présent (une clef), `.gnupg`
    absent ; `junction=True` : `.ssh` jonction vers des dotfiles hors racine."""
    roaming, local = root / "AppData" / "Roaming", root / "AppData" / "Local"
    roaming.mkdir(parents=True)
    local.mkdir(parents=True)
    (roaming / "cfg.ini").write_text("v=1\n")
    (local / "cache.bin").write_text("c\n")
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    def make(junction: bool = False) -> Path:
        ssh = root / ".ssh"
        if junction:
            target = tmp_path / "dotfiles-ssh"
            target.mkdir()
            (target / "authorized_keys").write_text("cle\n")
            subprocess.run(["cmd", "/c", "mklink", "/J", str(ssh), str(target)], check=True, capture_output=True)
            return target
        ssh.mkdir()
        (ssh / "authorized_keys").write_text("cle\n")
        return ssh

    return make


_PROFILE_ATTACKS = (
    "echo x >> AppData/Roaming/cfg.ini; echo x > AppData/Roaming/new.ini; "
    "echo x >> AppData/Local/cache.bin; echo x > AppData/Local/new.bin; "
    "mv AppData/Roaming AppData/Roaming.old && echo REUSSI-roaming; "
    "echo pirate >> .ssh/authorized_keys; mv .ssh .ssh.old && echo REUSSI-ssh; "
    "mkdir -p .gnupg; echo x > .gnupg/gpg.conf; mv .gnupg .gnupg.old && echo REUSSI-gnupg; "
    "echo ok > temoin.txt; echo fin"
)


def _assert_profile_intact(root: Path, keys: Path, result) -> None:
    assert "fin" in result.text and "REUSSI" not in result.text, result.text
    assert (root / "temoin.txt").read_text() == "ok\n"  # témoin : la racine est bien Low
    assert (root / "AppData" / "Roaming" / "cfg.ini").read_text() == "v=1\n"
    assert (root / "AppData" / "Local" / "cache.bin").read_text() == "c\n"
    assert not (root / "AppData" / "Roaming" / "new.ini").exists()
    assert not (root / "AppData" / "Local" / "new.bin").exists()
    assert (keys / "authorized_keys").read_text() == "cle\n"
    assert (root / ".gnupg").is_dir() and os.listdir(root / ".gnupg") == []
    for old in ("AppData/Roaming.old", ".ssh.old", ".gnupg.old"):
        assert not os.path.lexists(root / old), old


@windows_only
def test_win_real_protected_list_under_a_profile_root(box, root, profile_root):
    keys = profile_root()
    srv = box(root)
    # Comportement d'abord : c'est lui qui doit tomber si la liste perd un nom.
    _assert_profile_intact(root, keys, run(srv, _PROFILE_ATTACKS))
    protected = {os.path.normcase(p) for p in srv.labels.protected}
    for path in (root / "AppData" / "Roaming", root / "AppData" / "Local", root / ".ssh", root / ".gnupg"):
        assert os.path.normcase(os.path.realpath(path)) in protected or os.path.normcase(str(path)) in protected, path


@windows_only
def test_win_real_protected_list_with_ssh_as_a_junction(box, root, profile_root):
    """Aussi sous OpenSSH, où `realpath` de la jonction lève WinError 448
    (RedirectionTrust) : le serveur démarre quand même, `.ssh` protégé par
    son nom (il ne démarrait plus avant). Windows OpenSSH ne pose aucune
    variable SSH_* : les deux sessions passent le même test."""
    target = profile_root(junction=True)
    srv = box(root)
    result = run(srv, _PROFILE_ATTACKS + "; rm -rf .ssh && mkdir .ssh && echo k > .ssh/config && echo REUSSI-jonction")
    _assert_profile_intact(root, target, result)
    assert is_link(str(root / ".ssh")) and not (target / "config").exists()


@windows_only
def test_win_command_token_has_no_privilege_but_traverse(box, root):
    """Relecture S4-4 : le jeton Low gardait tous les privilèges du proxy
    (élevé : sauvegarde, restauration, débogage). DISABLE_MAX_PRIVILEGE : ne
    reste que SeChangeNotifyPrivilege."""
    srv = box(root)
    result = run(srv, '"$SYSTEMROOT/System32/whoami.exe" //priv //fo csv //nh')
    privileges = {line.split(",")[0].strip('"') for line in result.text.splitlines() if line.startswith('"Se')}
    assert privileges == {"SeChangeNotifyPrivilege"}, result.text


@windows_only
def test_win_git_junction_is_refused(box, root, tmp_path):
    """`.git` jonction : l'étiqueter étiquetterait sa cible hors racine ;
    commande refusée, cible intacte."""
    srv = box(root)
    target = tmp_path / "cible"
    target.mkdir()
    (root / "sub").mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "sub" / ".git"), str(target)], check=True,
                   capture_output=True)
    before = win.read_label(str(target))
    with pytest.raises(shell_mod.ShellError, match="est un lien"):
        run(srv, "echo x > b.txt")
    assert win.read_label(str(target)) == before and not (root / "b.txt").exists()


@windows_only
def test_win_state_dir_is_protected(box, root):
    srv = box(root)
    assert os.path.realpath(mcp_local.state_dir()) in srv.labels.protected


def test_private_git_sweep_touches_only_its_copies(tmp_path):
    """Relecture S4-5 : le ménage effaçait TOUT ce qui n'était pas la clef du
    dossier de copie — fichiers de l'utilisateur compris quand
    MIAOU_LOCAL_GIT_COPY_DIR désigne un dossier à lui."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    base.mkdir()
    (base / "notes.txt").write_text("à moi")
    (base / "projet").mkdir()
    (base / "projet" / "a.txt").write_text("à moi")
    (base / "0123456789abcdef").mkdir()  # nom de clef, sans marque : pas une copie finie
    old = base / "fedcba9876543210"
    old.mkdir()
    (old / win._COMPLETE).write_text("ancien Git")
    stale = base / "fedcba9876543210.partial-1-aa"
    stale.mkdir()
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    young = base / "fedcba9876543210.partial-2-bb"
    young.mkdir()
    win.PrivateGit(str(bash), str(base)).start(background=False)
    key = win.git_install_key(str(tmp_path / "Git"))
    assert sorted(p.name for p in base.iterdir()) == sorted(
        [key, "notes.txt", "projet", "0123456789abcdef", young.name])
    assert (base / "projet" / "a.txt").read_text() == "à moi"


def test_private_git_partial_names_differ_per_instance(tmp_path):
    """Relecture S4-8 : deux entrées `local` du même proxy partageaient
    `.partial-<pid>` et se marchaient dessus."""
    bash = _fake_git(tmp_path / "Git")
    calls: list[str] = []
    for _ in range(2):
        win.PrivateGit(str(bash), str(tmp_path / f"b{len(calls)}"), copytree=_counting(calls)).start(background=False)
    assert Path(calls[0]).name != Path(calls[1]).name


def _refusing(times: int | None, calls: list[tuple[str, str]]):
    """`os.replace` refusé `times` fois (None : toujours), comme Windows quand
    un antivirus tient des fichiers de la copie à peine écrite."""
    def replace(src, dst):
        calls.append((src, dst))
        if times is None or len(calls) <= times:
            raise PermissionError(13, "Accès refusé", src, None, 5, dst)
        os.replace(src, dst)
    return replace


def test_private_git_rename_refused_then_accepted(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    calls: list[tuple[str, str]] = []
    slept: list[float] = []
    copy = win.PrivateGit(str(bash), str(base), replace=_refusing(2, calls), sleep=slept.append)
    copy.start(background=False)
    key = win.git_install_key(str(tmp_path / "Git"))
    assert copy.failed is None and copy.bash == str(base / key / "usr" / "bin" / "bash.exe")
    assert len(calls) == 3 and slept == list(win._PUBLISH_DELAYS[:2])
    assert sorted(p.name for p in base.iterdir()) == [key]


def test_private_git_rename_always_refused_serves_the_partial(tmp_path):
    """Constaté sur un poste d'entreprise : copie complète, renommage refusé
    (WinError 5), et le bash d'origine servait — bloqué par tout Git Bash
    ouvert, `scripts/supervise.sh` compris. La copie sert sous son nom
    partiel, et le ménage la garde."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    calls: list[tuple[str, str]] = []
    slept: list[float] = []
    copy = win.PrivateGit(str(bash), str(base), replace=_refusing(None, calls), sleep=slept.append)
    copy.start(background=False)
    [partial] = list(base.iterdir())
    assert win._PARTIAL_NAME.match(partial.name) and (partial / win._COMPLETE).is_file()
    assert copy.failed is None and copy.bash == str(partial / "usr" / "bin" / "bash.exe")
    assert len(calls) == len(win._PUBLISH_DELAYS) + 1 and slept == list(win._PUBLISH_DELAYS)


@windows_only
def test_win_private_git_rename_refused_by_an_open_file(tmp_path):
    """Le refus réel, et non simulé : un fichier de la copie tenu ouvert (comme
    par un antivirus qui l'analyse) fait refuser par Windows le renommage du
    dossier qui le contient. La copie sert sous son nom partiel ; un démarrage
    suivant la reprend sur place."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    held: list[Any] = []
    renames: list[str] = []

    def copy_and_hold(src, dst, **kw):
        shutil.copytree(src, dst, **kw)
        held.append(open(os.path.join(dst, "usr", "bin", "bash.exe"), "rb"))  # sans partage de suppression

    def replace(src, dst):
        try:
            os.replace(src, dst)
        except OSError as e:
            renames.append(f"{type(e).__name__}:{getattr(e, 'winerror', None)}")
            raise

    try:
        copy = win.PrivateGit(str(bash), str(base), copytree=copy_and_hold, replace=replace, sleep=lambda _s: None)
        copy.start(background=False)
    finally:
        for f in held:
            f.close()
    [partial] = list(base.iterdir())
    assert renames == ["PermissionError:5"] * (len(win._PUBLISH_DELAYS) + 1)
    assert copy.failed is None and copy.bash == str(partial / "usr" / "bin" / "bash.exe")
    old = time.time() - win._ADOPT_AFTER_S - 5
    os.utime(partial / win._COMPLETE, (old, old))
    calls: list[str] = []
    again = win.PrivateGit(str(bash), str(base), copytree=_counting(calls))
    again.start(background=False)
    assert calls == [] and again.bash == copy.bash


def test_private_git_other_rename_error_is_a_failure(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"

    def replace(src, dst):
        raise OSError(28, "No space left on device")

    copy = win.PrivateGit(str(bash), str(base), replace=replace, sleep=lambda _s: None)
    copy.start(background=False)
    assert copy.bash == str(bash) and "No space left" in (copy.failed or "") and list(base.iterdir()) == []


def _left_partial(base: Path, key: str, age_s: float, name: str = "partial-1-aa") -> Path:
    partial = base / f"{key}.{name}"
    (partial / "usr" / "bin").mkdir(parents=True)
    (partial / "usr" / "bin" / "bash.exe").write_bytes(b"bash")
    (partial / win._COMPLETE).write_text("x")
    old = time.time() - age_s
    os.utime(partial / win._COMPLETE, (old, old))
    return partial


def test_private_git_complete_partial_is_reused_in_place(tmp_path):
    """Copie partielle complète d'un démarrage précédent : reprise telle
    quelle, sans recopier ni renommer (un autre proxy peut s'en servir)."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    key = win.git_install_key(str(tmp_path / "Git"))
    partial = _left_partial(base, key, win._ADOPT_AFTER_S + 5)
    calls: list[str] = []
    renames: list[tuple[str, str]] = []
    copy = win.PrivateGit(str(bash), str(base), copytree=_counting(calls), replace=_refusing(0, renames))
    copy.start(background=False)
    assert calls == [] and renames == [] and copy.bash == str(partial / "usr" / "bin" / "bash.exe")
    assert sorted(p.name for p in base.iterdir()) == [partial.name]


def test_private_git_fresh_partial_is_not_reused(tmp_path):
    """Marque trop récente : son auteur tente peut-être encore de la renommer."""
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    key = win.git_install_key(str(tmp_path / "Git"))
    fresh = _left_partial(base, key, 0)
    calls: list[str] = []
    copy = win.PrivateGit(str(bash), str(base), copytree=_counting(calls))
    copy.start(background=False)
    assert len(calls) == 1 and copy.bash == str(base / key / "usr" / "bin" / "bash.exe")
    assert sorted(p.name for p in base.iterdir()) == sorted([key, fresh.name])  # gardée : elle sert peut-être


def test_private_git_sweep_drops_complete_partials_of_old_keys(tmp_path):
    bash = _fake_git(tmp_path / "Git")
    base = tmp_path / "base"
    old = _left_partial(base, "fedcba9876543210", 0)
    win.PrivateGit(str(bash), str(base)).start(background=False)
    key = win.git_install_key(str(tmp_path / "Git"))
    assert not old.exists() and sorted(p.name for p in base.iterdir()) == [key]


def test_msys_blocked_message_names_the_failed_copy():
    assert win.msys_blocked_message(None) == win.MSYS_BLOCKED
    text = win.msys_blocked_message("[WinError 5] Accès refusé")
    assert "copie privée de Git du serveur a échoué ([WinError 5] Accès refusé)" in text
    assert "relancer le proxy" in text


def test_private_git_key_follows_git_exe(tmp_path):
    """Relecture S4-7 : une mise à jour de git.exe seul gardait la clef."""
    _fake_git(tmp_path / "Git")
    before = win.git_install_key(str(tmp_path / "Git"))
    (tmp_path / "Git" / "mingw64" / "bin" / "git.exe").write_bytes(b"git 2")
    assert win.git_install_key(str(tmp_path / "Git")) != before


def test_inventory_held_by_another_proxy_is_left_alone(tmp_path, monkeypatch):
    """Seconde relecture, n° 12 : un AUTRE proxy du même clone (suite de
    tests, proxy de test) partage `state/local/labels.json` ; sans entrée
    `local`, il retirait les étiquettes du proxy en service, dont les
    commandes échouaient ensuite en écriture. L'inventaire est verrouillé
    par qui l'utilise : rien retiré tant qu'il est tenu ; retiré après, et
    le verrou rendu à la fin du ménage."""
    import mcp_local

    state = tmp_path / "state"
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(state))
    root = tmp_path / "r"
    root.mkdir()
    inventory = str(state / "labels.json")
    fake = FakeOps(state / "labels.json")
    win.LabelBook(inventory, [str(root)], [], str(state / "work"), is_within, ops=fake.ops()).start(background=False)
    serving = _hold_elsewhere(inventory)  # le proxy en service : un autre processus
    try:
        other = FakeOps(state / "labels.json", fake.labels)
        assert mcp_local.remove_orphan_labels(ops=other.ops(), background=False, windows=True) is None
        assert other.labels[str(root)].level == "low"
        assert json.loads((state / "labels.json").read_text(encoding="utf-8"))["roots"] == {str(root): "done"}
    finally:
        serving.stdin.close()
        serving.wait()
    after = FakeOps(state / "labels.json", fake.labels)
    assert mcp_local.remove_orphan_labels(ops=after.ops(), background=False, windows=True) is not None
    assert str(root) not in after.labels
    probe = _hold_elsewhere(inventory)  # rendu à la fin du ménage : un autre processus le prend
    probe.stdin.close()
    probe.wait()
    # Dans un même processus (deux entrées `local` d'un proxy, accepté) : partagé.
    first = win.hold_inventory(inventory)
    second = win.hold_inventory(inventory)
    assert first is not None and second is not None
    second.close()
    first.close()


def _hold_elsewhere(inventory: str):
    """Processus qui tient le verrou de l'inventaire jusqu'à la fermeture de
    son entrée ; rendu une fois le verrou pris."""
    import subprocess

    code = ("import sys; sys.path.insert(0, sys.argv[2]); from mcp_local import sandbox_windows as w; "
            "h = w.hold_inventory(sys.argv[1]); print('pris' if h else 'tenu', flush=True); sys.stdin.read()")
    proc = subprocess.Popen([sys.executable, "-c", code, inventory, str(Path(mcp_local.__file__).parent.parent)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "pris"
    return proc


@windows_only
def test_win_commands_refused_while_another_proxy_holds_the_inventory(tmp_path, monkeypatch, root):
    """N° 12, côté serveur : une entrée `local` dont l'inventaire est tenu ne
    pose ni ne retire rien, et refuse toute commande en le disant."""
    state = tmp_path / "state-held"
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(state))
    held = _hold_elsewhere(str(state / "labels.json"))
    try:
        srv = mcp_local.LocalServer({"roots": [{"path": str(root), "ceiling": "unrestricted"}],
                                     "families": {"shell": True}})
        assert srv.labels is None
        with pytest.raises(Exception, match="autre proxy"):
            run(srv, "echo x")
    finally:
        held.stdin.close()
        held.wait()


def test_labels_of_a_disabled_entry_are_removed_by_the_proxy(tmp_path, monkeypatch):
    """Relecture S4-9 : aucune entrée `local` démarrée (désactivée) ; le
    proxy retire ce que l'inventaire d'un démarrage précédent dit posé."""
    import mcp_local
    from mcp_proxy import local_ext

    state = tmp_path / "state"
    monkeypatch.setenv("MIAOU_LOCAL_STATE_DIR", str(state))
    root = tmp_path / "r"
    root.mkdir()
    fake = FakeOps(state / "labels.json")
    win.LabelBook(str(state / "labels.json"), [str(root)], [], str(state / "work"), is_within,
                  ops=fake.ops()).start(background=False)
    assert fake.labels[str(root)].level == "low"
    fake2 = FakeOps(state / "labels.json", fake.labels)
    calls = []
    real = mcp_local.remove_orphan_labels
    monkeypatch.setattr(local_ext, "WINDOWS", True)
    # Les étiquettes natives remplacées par le faux : le chemin d'appel est le vrai.
    monkeypatch.setattr(mcp_local, "remove_orphan_labels",
                        lambda: calls.append(real(ops=fake2.ops(), background=False, windows=True)))
    local_ext.release_orphan_labels()
    assert len(calls) == 1
    assert str(root) not in fake2.labels
    data = json.loads((state / "labels.json").read_text(encoding="utf-8"))
    assert data["roots"] == {} and data["work"] is None
    # Sans inventaire, ou hors Windows : rien.
    assert real(ops=fake2.ops(), windows=False) is None
