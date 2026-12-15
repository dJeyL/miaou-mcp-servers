"""Bac à sable du shell (lot AY-3, spec § 3 à § 6, E5, E6, E8, E9, E10).

Ce module décrit ce qu'UNE commande a le droit de faire (`Policy`), sans
rien appliquer : `sandbox_macos` le traduit en profil Seatbelt, `sandbox_linux`
en règles Landlock + filtre seccomp. La forme est commune aux deux systèmes ;
ce qu'ils savent exprimer diffère, et chaque écart est dit ici.

Lecture (E5, lecture étroite — sous Linux ; macOS ne ferme que `$HOME`, S3-8) :
système, racines, dossier de travail, dossiers
d'outils (`read_paths`) ; le reste de `$HOME` est refusé. `unrestricted` sous
macOS : tout le disque, moins la liste.
Écriture : racines dont le plafond permet l'écriture au mode effectif, dossier
de travail (caches seulement en `read-only`, R4) ; jamais un `.git` (Q2/Q3),
sauf le fichier `.git` des buckets du cache uv (Q10).
Fermé dans tous les modes (étage 2 d'AY-f) : dossier du proxy, magasins
d'identifiants, `deny` de la config, en lecture ET en écriture.
Réseau : coupé, sauf `unrestricted` ou l'axe réseau (E9) ; les sockets unix
restent fermés (agent SSH, `docker.sock`, bus de session : identifiants ou
sortie du bac à sable).
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
from dataclasses import dataclass, field
from typing import Any

from . import sandbox_windows as _win
from .paths import CASE_INSENSITIVE, CREDENTIAL_STORES, IS_WINDOWS, bare_form, is_link, is_within, realpath, realpath_or_name

# Identifiants des outils de développement, en plus de ceux que refusent déjà
# les outils `fs` : ils vivent dans des dossiers d'outils que la lecture
# étroite ouvre (`~/.cargo`, `~/.local/share/uv`). [choix]
SANDBOX_EXTRA_CREDENTIALS = (
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".local/share/uv/credentials",
    ".config/uv/credentials",
)

# Dossiers d'outils ouverts en lecture par défaut, sous `$HOME` (E5, mesuré :
# `~/.local/bin` et `~/.local/share/uv` nécessaires à uv) ; ceux qui
# n'existent pas sont ignorés. S'y ajoutent les entrées du `PATH` du proxy
# situées sous `$HOME`, et la clé `read_paths` de la config. [choix]
DEFAULT_TOOL_DIRS = (
    ".local/share/uv",
    ".cargo",
    ".rustup",
    ".nvm",
    ".pyenv",
    ".volta",
    ".bun",
    ".deno",
    ".sdkman",
)

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600

# Entrées parcourues par racine écrivable pour y trouver les dépôts (E10, O1).
# Au-delà, la racine passe en lecture seule pour la commande. 1 000 000 plutôt
# que les 100 000 de `list` : un `node_modules` les dépasse (décision du
# 2026-12-12). [choix, échoue fermé]
SCAN_CAP = 1_000_000


@dataclass(frozen=True)
class Availability:
    """`status.sandbox` (E8, § 10)."""

    available: bool
    kind: str | None  # "seatbelt" | "landlock"
    reports_denials: bool
    reason: str | None
    # Pas de bac à sable, mais un filet qui permet quand même le shell sous
    # approbation (AY-4, F4) : "integrity-levels" sous Windows. Absent ailleurs.
    fallback: str | None = None

    def as_status(self) -> dict:
        out = {
            "available": self.available,
            "kind": self.kind,
            "reports_denials": self.reports_denials,
            "reason": self.reason,
        }
        if self.fallback is not None:
            out["fallback"] = self.fallback
        return out

    @property
    def shell_possible(self) -> bool:
        """Le shell peut-il tourner : bac à sable, ou filet (Windows)."""
        return self.available or self.fallback is not None


WINDOWS_FALLBACK = Availability(False, None, False, _win.REASON, _win.FALLBACK)


@dataclass
class WorkDir:
    """Dossier de travail d'une conversation (Q10, § 6)."""

    base: str

    @property
    def home(self) -> str:
        return os.path.join(self.base, "home")

    @property
    def tmp(self) -> str:
        return os.path.join(self.base, "tmp")

    @property
    def cache(self) -> str:
        return os.path.join(self.base, "cache")

    def ensure(self) -> None:
        for path in (self.base, self.home, self.tmp, self.cache):
            os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(self.base, 0o700)


@dataclass
class Policy:
    """Droits d'UNE commande. Chemins résolus (`realpath`)."""

    roots: list[str]  # toutes les racines : lisibles
    writable: list[str]  # racines écrivables à ce mode
    work: WorkDir
    work_writable: bool  # False en read-only : caches seuls
    read_paths: list[str]  # dossiers d'outils (lecture)
    closed: list[str]  # fermés en lecture et en écriture
    home: str
    wide: bool = False  # unrestricted (macOS) : lecture et écriture partout moins la liste
    network: bool = False
    # Ports TCP fermés même réseau ouvert : celui du proxy (ou du serveur
    # lancé seul), que la commande joindrait sinon comme un client (relecture
    # A1). macOS seulement : Landlock ne sait pas exclure un port.
    closed_ports: list[int] = field(default_factory=list)
    # Fichiers lisibles en plus (config git globale de l'utilisateur pour un
    # commit confiné, § 9).
    read_files: list[str] = field(default_factory=list)
    # Commit confiné (§ 9, R1) : racines de travail des dépôts concernés (leur
    # `.git` sort de la voie 2 sous Linux : les hooks y écrivent l'arbre), et
    # dossiers git écrivables pour CE processus (dossier git et dossier
    # commun : un worktree lié ou un sous-module ont les leurs ailleurs).
    # macOS : liste des seuls noms qu'un commit écrit ; Linux : tout le
    # dossier, les empreintes de R1 rattrapent.
    git_writable: list[str] = field(default_factory=list)
    git_dirs: list[str] = field(default_factory=list)
    # Dépôts trouvés sous chaque racine écrivable avant la commande
    # (`prepare_scans`), et racines retirées de `writable` faute d'un
    # parcours complet.
    scans: dict[str, "Scan"] = field(default_factory=dict)
    read_only_roots: list[str] = field(default_factory=list)
    # Dépôts venus d'un dossier de travail, défaits avant la commande (S3-3) :
    # (chemin, genre, fait).
    moved: list[tuple[str, str, bool]] = field(default_factory=list)
    # macOS : marque de la commande (`sandbox_macos.Mark`) ; désigne ses
    # processus, survivants `setsid` compris (seconde relecture, n° 4,
    # `sandbox_macos.kill_marked`).
    mark: Any = None

    @property
    def writable_dirs(self) -> list[str]:
        """Dossiers écrivables (racines, puis dossier de travail ou ses caches)."""
        work = [self.work.base] if self.work_writable else [self.work.cache]
        return [*self.writable, *work]


# -- dépôts sous les racines (E10, O1) -------------------------------------------


@dataclass
class Scan:
    # Chemin → identité (périphérique, inode) : un dépôt DÉPLACÉ par la
    # commande (dossier parent renommé, permis sous macOS) n'est pas un dépôt
    # apparu ; le juger au chemin supprimait le dépôt de l'utilisateur.
    gits: dict[str, tuple] = field(default_factory=dict)  # `.git` (dossier ou fichier)
    bares: dict[str, tuple] = field(default_factory=dict)  # forme « bare » (`paths.bare_form`)
    links: list[str] = field(default_factory=list)  # liens symboliques rencontrés
    cut: bool = False
    unreadable: bool = False  # coupé par un dossier illisible, pas par le plafond


def _identity(path: str) -> tuple:
    """(périphérique, inode) ; un `lstat` en échec rend une identité propre
    au chemin, qui ne se confond avec aucune autre (relecture : `(-1, -1)`
    partagé faisait passer un dépôt apparu pour connu)."""
    try:
        st = os.lstat(path)
    except OSError:
        return ("?", path)
    # Date de naissance (macOS, Windows) : un inode libéré puis réutilisé ne
    # passe pas pour le même dépôt (relevé du dossier de travail, S3-3).
    return (st.st_dev, st.st_ino, getattr(st, "st_birthtime", None))


def _scandir(path: str, unlock: bool) -> list[os.DirEntry]:
    """Entrées de `path`. Illisible : `unlock` (parcours d'APRÈS) rend le
    dossier lisible à son propriétaire, le serveur, et relit — un `chmod 000`
    posé par la commande cachait sinon le dépôt créé dessous (relecture,
    Linux) ; sinon `PermissionError` remonte (parcours d'avant : échoue
    fermé). Le dossier a été vu dossier, pas lien, par le parcours ; la
    commande est finie (groupe tué) quand le parcours d'après tourne."""
    try:
        return list(os.scandir(path))
    except PermissionError:
        if not unlock:
            raise
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise
        if hasattr(os, "chflags") and getattr(st, "st_flags", 0):
            os.chflags(path, 0, follow_symlinks=False)
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
        return list(os.scandir(path))


def _reparse(entry: os.DirEntry) -> bool:
    """Point d'analyse NTFS (jonction, lien) : jamais traversé."""
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def scan_repos(root: str, cap: int | None = None, unlock: bool = False, skip: str | None = None) -> Scan:
    """`.git` et dépôts « bare » sous `root` (la racine elle-même comprise :
    `git init --bare .` en fait un dépôt), sans descendre dedans ni suivre de
    lien ; coupé au-delà de `cap` entrées. Un dossier illisible coupe le
    parcours (un dépôt pourrait s'y cacher), sauf avec `unlock` (voir
    `_scandir`). `skip` : dossier (résolu) jamais parcouru — celui des
    dossiers de travail, quand l'état du proxy est sous une racine : un dépôt
    y est permis à la commande, et uv pose un `.git` vide dans son cache de
    sdists (« dépôt défait » à chaque `uv run`, mesuré)."""
    cap = SCAN_CAP if cap is None else cap
    out = Scan()
    count = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = _scandir(current, unlock)
        except PermissionError:
            out.cut = True
            out.unreadable = True
            return out
        except OSError:
            continue
        if bare_form([e.name for e in entries]):
            out.bares[current] = _identity(current)
            continue
        for entry in entries:
            count += 1
            if count > cap:
                out.cut = True
                return out
            if _git_name(entry.name):
                out.gits[entry.path] = _identity(entry.path)
                continue
            try:
                if entry.is_symlink() or (IS_WINDOWS and _reparse(entry)):
                    # Sous Windows, une jonction n'est pas un lien pour
                    # `is_symlink` : jamais suivie non plus.
                    out.links.append(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    if skip is not None and is_within(entry.path, skip):
                        continue
                    stack.append(entry.path)
            except OSError:
                continue
    return out


def prepare_scans(policy: Policy, work_base: str | None = None) -> None:
    """Parcourt les racines écrivables AVANT la commande : les dépôts trouvés
    sont fermés en écriture (Linux : voie 2 ; macOS : les « bare », le nom
    `.git` l'étant par la regex). Une racine au parcours coupé (plafond, ou
    dossier illisible : la commande pourrait le rouvrir) sort de `writable` :
    un dépôt non trouvé y serait écrivable. [choix, échoue fermé]
    `work_base` (dossiers de travail) n'est pas parcouru, ni avant ni après
    (`appeared`)."""
    scans: dict[str, Scan] = {}
    cut: list[str] = []
    for root in policy.writable:
        scan = scan_repos(root, skip=work_base)
        if scan.cut:
            cut.append(root)
        else:
            scans[root] = scan
    policy.writable = [r for r in policy.writable if r not in cut]
    policy.scans = scans
    policy.read_only_roots = cut


def repo_identities(path: str) -> set[tuple]:
    """Identités des dépôts (`.git`, « bare ») sous `path` — un dossier de
    travail : relevé de ce qui pourrait être DÉPLACÉ ensuite sous une racine
    (relecture S3-3). Au mieux : un parcours coupé rend ce qu'il a vu."""
    if not os.path.isdir(path):
        return set()
    scan = scan_repos(path)
    return set(scan.gits.values()) | set(scan.bares.values())


def moved_in(scans: dict[str, Scan], known: set[tuple]) -> list[tuple[str, str, str]]:
    """Dépôts des racines dont l'identité figure dans `known` (relevés des
    dossiers de travail) : (racine, chemin, "git" | "bare"), retirés de
    `scans` — ils ne sont pas à fermer comme des dépôts de l'utilisateur,
    mais à défaire. Jamais un dépôt de l'utilisateur : il n'est pas passé par
    un dossier de travail."""
    out: list[tuple[str, str, str]] = []
    for root, scan in scans.items():
        for kind, found in (("git", scan.gits), ("bare", scan.bares)):
            for path, ident in sorted(found.items()):
                if ident in known:
                    out.append((root, path, kind))
                    del found[path]
    return out


def undo(items: list[tuple[str, str, str]]) -> list[tuple[str, str, bool]]:
    """Défait chaque (racine, chemin, genre) : (chemin, genre, fait)."""
    out: list[tuple[str, str, bool]] = []
    for owner, path, kind in items:
        if kind == "git":
            done = remove_git(path, owner)
        elif kind == "bare":
            done = neutralize_bare(path, owner)
        else:
            done = remove_link(path, owner)
        out.append((path, kind, done))
    return out


def appeared(scans: dict[str, Scan], work_base: str) -> list[tuple[str, str, str]]:
    """Ce qu'une commande a laissé de dangereux sous les racines : (racine,
    chemin, "git" | "bare" | "link"). Dépôts apparus depuis le parcours
    d'avant, jugés à l'identité ; liens qui mènent dans les dossiers de
    travail (`work_base` : un dépôt y est permis à la commande, Linux pour un
    `.git`, les deux systèmes pour un « bare », et un `cd` de l'utilisateur
    par le lien le découvrirait). Un parcours d'après coupé (la commande a
    fait déborder le plafond) est refait sans plafond. [choix, échoue
    fermé]"""
    out: list[tuple[str, str, str]] = []
    for root, before in scans.items():
        after = scan_repos(root, unlock=True, skip=work_base)
        if after.cut:
            after = scan_repos(root, cap=1 << 62, unlock=True, skip=work_base)
        known = set(before.gits.values()) | set(before.bares.values())
        out += [(root, path, "git") for path, ident in sorted(after.gits.items()) if ident not in known]
        out += [(root, path, "bare") for path, ident in sorted(after.bares.items()) if ident not in known]
        for link in after.links:
            try:
                target = realpath(link)
            except OSError:
                continue
            if is_within(target, work_base):
                out.append((root, link, "link"))
    return out


def _unlock(name: str, dir_fd: int) -> None:
    """Rend `name` (sous `dir_fd`) supprimable par son propriétaire, le
    serveur : droits `u+rwx` et, sous macOS, drapeaux utilisateur retirés
    (`chmod 555`, `chflags uchg` empêchaient de défaire un dépôt : relecture).
    Jamais à travers un lien. Silencieux en cas d'échec : la suppression qui
    suit dira l'échec."""
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    if hasattr(os, "chflags") and getattr(st, "st_flags", 0):
        try:
            os.chflags(_fd_path(dir_fd, name), 0, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
    try:
        os.chmod(name, stat.S_IMODE(st.st_mode) | 0o700, dir_fd=dir_fd)
    except (OSError, NotImplementedError):
        pass


def _fd_path(dir_fd: int, name: str) -> str:
    """Chemin d'une entrée d'un dossier ouvert (macOS : `F_GETPATH`), pour
    les appels sans variante `dir_fd` (`lchflags`)."""
    import fcntl

    raw = fcntl.fcntl(dir_fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
    return os.path.join(raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape"), name)


def _open_parent(path: str, root: str) -> tuple[int, str] | None:
    """Descripteur du dossier parent de `path`, ouvert depuis `root` en
    `O_NOFOLLOW` à chaque étage : un dossier remplacé entre-temps par un lien
    (vers un dépôt hors racine) arrête la descente au lieu de la suivre
    (relecture d'AY-3). Chaque étage est d'abord rendu traversable
    (`_unlock`). `path` == `root` : (fd du parent de la racine, nom). None
    si impossible."""
    rel = os.path.relpath(path, root)
    if rel.startswith(".."):
        return None
    if rel == ".":
        fd = os.open(os.path.dirname(root), os.O_RDONLY | os.O_DIRECTORY)
        return fd, os.path.basename(root)
    parts = rel.split(os.sep)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            _unlock(part, fd)
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except OSError:
        os.close(fd)
        raise
    return fd, parts[-1]


def _rmtree_at(name: str, dir_fd: int) -> None:
    """`shutil.rmtree` sous `dir_fd`, après avoir rendu chaque dossier
    traversable et chaque entrée supprimable (`_unlock`)."""
    _unlock(name, dir_fd)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        for child in os.listdir(fd):
            st = os.lstat(child, dir_fd=fd)
            if stat.S_ISDIR(st.st_mode):
                _rmtree_at(child, fd)
            else:
                _unlock(child, fd)
                os.unlink(child, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)


def _git_name(name: str) -> bool:
    """`name` désigne-t-il `.git` pour git ? Sur un système de fichiers
    insensible à la casse (Windows, macOS), `.GIT` ouvre le même nom : un
    fichier `.GIT` à `gitdir:` créé par la commande serait sinon invisible au
    parcours, et le git de l'utilisateur le suivrait."""
    return name.casefold() == ".git" if CASE_INSENSITIVE else name == ".git"


def remove_git(path: str, root: str) -> bool:
    """Supprime un `.git` apparu (dossier ou fichier) sous `root`, sans suivre
    de lien. Vrai si supprimé."""
    if not _git_name(os.path.basename(path)):
        return False
    if IS_WINDOWS:
        return _win_remove(path, root)
    return _remove_entry(path, root)


# -- Windows : sans `dir_fd` ni `O_NOFOLLOW` (AY-4, E10) ---------------------------
# La commande est finie (Job tué) quand ces fonctions tournent ; chaque étage
# entre la racine et l'entrée est vérifié sans point d'analyse (jonction,
# lien) juste avant d'agir, et rien n'est jamais traversé par l'un d'eux. Reste
# la course d'un AUTRE processus Low du poste entre la vérification et l'acte
# (navigateur en mode protégé) : hors de portée du filet, comme dit en F5.
# [choix]


def _win_chain_ok(path: str, root: str) -> bool:
    """Aucun point d'analyse entre `root` (exclue) et `path` (compris) ;
    `path` sous `root`."""
    rel = os.path.relpath(path, root)
    if rel == "." or rel.startswith(".."):
        return False
    current = root
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        if current != path and is_link(current):
            return False
    return True


def _win_writable(path: str) -> None:
    """Attribut lecture seule retiré (git pose ses objets en lecture seule)."""
    try:
        st = os.lstat(path)
        if not st.st_mode & stat.S_IWRITE:
            os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IWRITE)
    except OSError:
        pass


def _win_unlink_entry(path: str) -> None:
    """Supprime `path` : un point d'analyse l'est lui-même (jamais sa cible),
    un dossier l'est récursivement, un fichier directement."""
    if is_link(path):
        _win_writable(path)
        if os.path.isdir(path):
            os.rmdir(path)  # jonction ou lien de dossier : le lien seul
        else:
            os.unlink(path)
        return
    if stat.S_ISDIR(os.lstat(path).st_mode):
        for name in os.listdir(path):
            _win_unlink_entry(os.path.join(path, name))
        _win_writable(path)
        os.rmdir(path)
        return
    _win_writable(path)
    os.unlink(path)


def _win_remove(path: str, root: str) -> bool:
    try:
        if not _win_chain_ok(path, root):
            return False
        if stat.S_ISDIR(os.lstat(path).st_mode) and not is_link(path):
            # D'abord ce qui fait du dossier un dépôt pour git (et ce qu'il
            # exécuterait) : si la suite échoue (arbre trop profond, chemin
            # trop long), il n'en reste pas un.
            for name in ("HEAD", "commondir", "config", "hooks"):
                entry = os.path.join(path, name)
                if os.path.lexists(entry):
                    _win_unlink_entry(entry)
        _win_unlink_entry(path)
        return True
    except (OSError, RecursionError):
        return False


def remove_link(path: str, root: str) -> bool:
    """Supprime un lien symbolique sous `root` (jamais sa cible)."""
    if IS_WINDOWS:
        if not is_link(path):
            return False
        return _win_remove(path, root)
    try:
        opened = _open_parent(path, root)
    except OSError:
        return False
    if opened is None:
        return False
    fd, name = opened
    try:
        if not stat.S_ISLNK(os.lstat(name, dir_fd=fd).st_mode):
            return False
        _unlock_dir(fd)
        os.unlink(name, dir_fd=fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _unlock_dir(fd: int) -> None:
    """Le dossier ouvert `fd` lui-même rendu écrivable (sa dernière entrée y
    est supprimée)."""
    try:
        st = os.fstat(fd)
        os.chmod(fd, stat.S_IMODE(st.st_mode) | 0o700)
        if hasattr(os, "chflags") and getattr(st, "st_flags", 0):
            os.chflags(_fd_path(fd, ""), 0)
    except (OSError, NotImplementedError):
        pass


def _remove_entry(path: str, root: str) -> bool:
    try:
        opened = _open_parent(path, root)
    except OSError:
        return False
    if opened is None:
        return False
    fd, name = opened
    try:
        _unlock_dir(fd)
        st = os.lstat(name, dir_fd=fd)
        if stat.S_ISDIR(st.st_mode):
            _rmtree_at(name, fd)
        else:
            _unlock(name, fd)
            os.unlink(name, dir_fd=fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def neutralize_bare(path: str, root: str) -> bool:
    """Retire `HEAD` et `commondir` d'un dossier devenu dépôt « bare » : git
    ne le reconnaît plus. Le reste du dossier est gardé (il peut porter des
    fichiers de l'utilisateur nommés `objects` ou `refs`). Sans suivre de
    lien ; droits et drapeaux levés d'abord (`_unlock`). Vrai si le dossier
    n'a plus la forme."""
    if IS_WINDOWS:
        try:
            if not _win_chain_ok(os.path.join(path, "HEAD"), root) or is_link(path):
                return False
            for name in os.listdir(path):
                if name.casefold() in ("head", "commondir"):
                    _win_unlink_entry(os.path.join(path, name))
            return not bare_form(os.listdir(path))
        except OSError:
            return False
    try:
        opened = _open_parent(os.path.join(path, "HEAD"), root)
    except OSError:
        return False
    if opened is None:
        return False
    fd, _ = opened
    try:
        _unlock_dir(fd)
        for name in os.listdir(fd):
            if name.casefold() in ("head", "commondir"):
                st = os.lstat(name, dir_fd=fd)
                if stat.S_ISDIR(st.st_mode):
                    _rmtree_at(name, fd)
                else:
                    _unlock(name, fd)
                    os.unlink(name, dir_fd=fd)
        return not bare_form(os.listdir(fd))
    except OSError:
        return False
    finally:
        os.close(fd)


def undo_appeared(scans: dict[str, Scan], work_base: str) -> list[tuple[str, str, bool]]:
    """`appeared` puis défaire chaque élément : (chemin, genre, fait)."""
    return undo(appeared(scans, work_base))


def closed_paths(home: str, proxy_dir: str, deny: list[str]) -> list[str]:
    """Liste fermée en lecture et en écriture (étage 2 d'AY-f)."""
    out = [realpath(proxy_dir)]
    for rel in CREDENTIAL_STORES + SANDBOX_EXTRA_CREDENTIALS:
        path = os.path.join(home, *rel.split("/"))
        # Le chemin ET sa cible : `~/.ssh` lien vers un dossier de dotfiles
        # se lisait par la cible (relecture d'AY-3).
        # Cible illisible (WinError 448, session SSH) : le nom seul.
        out += [path, realpath_or_name(path) or path]
    out += deny
    seen: dict[str, None] = {}
    for path in out:
        seen.setdefault(path)
    return list(seen)


def tool_dirs(home: str, path_env: str, proxy_dir: str, extra: list[str]) -> list[str]:
    """Dossiers d'outils lisibles (E5) : entrées du PATH sous `$HOME`, hors
    dossier du proxy, défauts existants, `read_paths` de la config."""
    found: dict[str, None] = {}
    for entry in path_env.split(os.pathsep):
        if not entry or not os.path.isabs(entry) or '"' in entry or "\n" in entry:
            continue  # inexprimable dans un profil Seatbelt [choix]
        resolved = realpath(entry)
        if is_within(resolved, home) and not is_within(resolved, proxy_dir) and os.path.isdir(resolved):
            found.setdefault(resolved)
    for rel in DEFAULT_TOOL_DIRS:
        path = os.path.join(home, *rel.split("/"))
        if os.path.isdir(path):
            found.setdefault(realpath(path))
    for path in extra:
        if os.path.exists(path):
            found.setdefault(realpath(path))
    return list(found)


def shell_path_env(path_env: str, proxy_dir: str) -> str:
    """PATH du proxy moins ses entrées situées dans le dossier du proxy (son
    `.venv`, illisible dans le bac à sable). [choix]"""
    kept: dict[str, None] = {}
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        if os.path.isabs(entry) and is_within(realpath(entry), realpath(proxy_dir)):
            continue
        kept.setdefault(entry)
    return os.pathsep.join(kept)


def find_bash(configured: str | None) -> str | None:
    """`shell_path`, sinon le bash de Homebrew, puis `/usr/local/bin/bash`,
    puis `/bin/bash` (macOS, bash 3.2 en dernier) ; `/bin/bash` sous Linux ;
    sous Windows, `find_git_bash`. [choix]"""
    if configured:
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    if IS_WINDOWS:
        return find_git_bash()
    candidates = (
        ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash")
        if sys.platform == "darwin"
        else ("/bin/bash", "/usr/bin/bash")
    )
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("bash")


def git_top(git_exe: str) -> str:
    """Dossier d'installation de Git for Windows depuis son `git.exe` :
    `<Git>\\cmd\\git.exe`, `<Git>\\bin\\git.exe` ou
    `<Git>\\mingw64\\bin\\git.exe`. Pur."""
    parent = os.path.dirname(git_exe)
    name = os.path.basename(parent).casefold()
    up = os.path.dirname(parent)
    if name == "bin" and os.path.basename(up).casefold() in ("mingw64", "mingw32", "clangarm64"):
        return os.path.dirname(up)
    return up


def find_git_bash(which: Any = shutil.which, isfile: Any = os.path.isfile, environ: Any = None) -> str | None:
    """Git Bash sous Windows (AY-4, § 2) : `<Git>\\usr\\bin\\bash.exe`, pas
    `<Git>\\bin\\bash.exe`, qui relance le premier (S4w-b, K2). `<Git>` : le
    dossier du `git.exe` du PATH, sinon `%ProgramFiles%\\Git`. [choix]"""
    environ = os.environ if environ is None else environ
    git = which("git")
    if git:
        candidate = os.path.join(git_top(realpath(git)), "usr", "bin", "bash.exe")
        if isfile(candidate):
            return candidate
    program_files = environ.get("ProgramFiles") or "C:\\Program Files"
    candidate = os.path.join(program_files, "Git", "usr", "bin", "bash.exe")
    return candidate if isfile(candidate) else None


def account_home() -> str | None:
    """Dossier personnel du compte (`pw_dir`), indépendant de `$HOME` ; None
    si le compte n'a pas d'entrée (uid arbitraire d'un conteneur)."""
    import pwd

    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return None


def home_mismatch() -> str | None:
    """S3-10 : le dossier personnel fermé aux commandes est pris de `$HOME`
    (`Shell.home`) ; un `$HOME` qui ne désigne pas celui du compte laisserait
    le vrai ouvert (`~/.ssh`, profils de navigateur). Plutôt que de fermer
    deux dossiers (l'ordre du profil Seatbelt, les ancêtres et les outils
    sont calculés sur un seul), le bac à sable est tenu pour indisponible :
    la famille `shell` tombe (E8) et un commit à hooks devient une question.
    [décidé, 2026-12-14]"""
    account = account_home()
    if account is None:
        return "compte sans dossier personnel connu (pas d'entrée pour cet uid) : dossier à fermer inconnu"
    current = os.path.expanduser("~")
    if realpath(current) != realpath(account):
        return (f"$HOME ({current}) n'est pas le dossier personnel du compte ({account}) : "
                f"relancer le proxy avec HOME={account}")
    return None


def detect(log_available: bool = True) -> Availability:
    """Bac à sable de ce système (E8) : macOS, `sandbox-exec` lancé sur un
    profil trivial ; Linux, ABI Landlock et architecture. Un conteneur n'est
    pas détecté comme tel : il l'est par ce qui y manque. macOS et Linux :
    indisponible aussi si `$HOME` n'est pas le dossier du compte (S3-10)."""
    if sys.platform == "win32":
        return WINDOWS_FALLBACK
    if sys.platform == "darwin":
        from . import sandbox_macos

        found = sandbox_macos.availability()
    elif sys.platform.startswith("linux"):
        from . import sandbox_linux

        found = sandbox_linux.availability()
    else:
        return Availability(False, None, False, f"système non pris en charge : {sys.platform} ({platform.machine()})")
    if found.available:
        reason = home_mismatch()
        if reason is not None:
            return Availability(False, None, False, reason)
    return found
