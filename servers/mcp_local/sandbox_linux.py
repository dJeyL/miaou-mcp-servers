"""Bac à sable Linux : ruleset Landlock construit par le serveur, appliqué
par le lanceur `confine.py` avec le filtre seccomp (lot AY-3, spec § 5 ; Q9 ;
sondes du banc Linux ; mesures de l'étape 1, E5, E6, E10).

Landlock n'a que des droits accordés, hérités par toute la descendance d'une
règle : rien ne s'interdit sous un dossier accordé. D'où la DÉCOMPOSITION :
un dossier qui contient un chemin à fermer ne reçoit pas sa règle entière ;
il reçoit un droit réduit, et chacun de ses enfants (hors chemin fermé) sa
règle à lui, récursivement jusqu'au chemin fermé.

- Chemin fermé (dossier du proxy, identifiants, `deny`) : aucun droit. Ses
  ancêtres décomposés reçoivent `READ_DIR` seul (un droit de lecture de
  fichier s'hériterait jusqu'à lui) : ils restent listables, et les NOMS
  sous le chemin fermé aussi (`READ_DIR` s'hérite), jamais son contenu.
  [choix]
- `.git` (voie 2 de Q9) : ses ancêtres décomposés dans une racine écrivable
  sont en lecture seule (git lit le dépôt), ses frères en tous droits ; le
  `.git` lui-même hérite la lecture. Prix accepté : à la racine d'un dépôt,
  créer ou supprimer un fichier est refusé ; la réécriture sur place passe.

Dépôts (`.git` et « bare ») trouvés par `sandbox.prepare_scans` avant la
commande ; une racine dont le parcours est coupé y est déjà retirée des
racines écrivables. Le même parcours, après la commande, trouve les dépôts
APPARUS (E10, O1 : `sandbox.appeared`).

Signaux : seccomp refuse ceux qui visent le proxy et ses ancêtres (O3,
`confine.program`) ; à l'ABI 6, Landlock les borne en plus au domaine
(`LANDLOCK_SCOPE_SIGNAL`, noyau 6.12 — NON mesuré : le banc de mesure est en 6.8).

`unrestricted` sous Linux = `sandboxed` + réseau ouvert (E6 (b)) : « tout sauf
la liste » ne fermerait que les `.git` connus (mesure de l'étape 1).
"""

from __future__ import annotations

import ctypes
import os
import platform
import stat
import sys
from dataclasses import dataclass, field
from typing import Callable

from . import confine
from .paths import is_within
from .sandbox import Availability, Policy, Scan

SYS_CREATE_RULESET, SYS_ADD_RULE = 444, 445
RULE_PATH_BENEATH = 1
LANDLOCK_CREATE_RULESET_VERSION = 1

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1, 2, 4, 8
TRUNCATE, IOCTL_DEV = 1 << 14, 1 << 15
FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
RO = EXECUTE | READ_FILE | READ_DIR
NET_BIND_TCP, NET_CONNECT_TCP = 1, 2
# Droits fs gérés selon l'ABI : 1 → 13 bits, 2 → REFER, 3 → TRUNCATE, 5 → IOCTL_DEV.
FS_ABI = {1: (1 << 13) - 1, 2: (1 << 14) - 1, 3: (1 << 15) - 1, 4: (1 << 15) - 1, 5: (1 << 16) - 1}
MIN_ABI = 4  # TCP (noyau 6.7) : sans lui, le réseau ne se ferme pas

SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/libx32", "/etc", "/opt", "/proc", "/sys",
          "/run/systemd/resolve", "/snap")
# Fichiers de `/dev` accordés un par un : `/dev` entier ouvrait les
# pseudo-terminaux des autres sessions de l'utilisateur (relecture d'AY-3).
# [choix]
DEV_FILES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty")

_libc = ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None


class _Attr(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64)]


class _AttrScoped(ctypes.Structure):
    # ABI 6 (noyau 6.12) : champ `scoped`. NON mesuré (noyau du banc de mesure : 6.8).
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]


SCOPE_SIGNAL = 1 << 1


class _PathBeneath(ctypes.Structure):
    # Structure `__packed` du noyau (12 octets) : mêmes décalages sans `_pack_`
    # (0 et 8) ; le noyau n'en lit que 12, la queue de bourrage est ignorée.
    _fields_ = [("allowed", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def abi() -> int:
    if _libc is None:
        return -1
    return _libc.syscall(SYS_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION)


def availability() -> Availability:
    machine = platform.machine()
    if machine != "x86_64":
        # aarch64 : aucun banc (filtre seccomp écrit pour x86_64). [E8]
        return Availability(False, "landlock", False, f"architecture {machine} sans bac à sable mesuré (x86_64 seulement)")
    version = abi()
    if version < 0:
        return Availability(False, "landlock", False, "Landlock indisponible (noyau trop ancien ou désactivé)")
    if version < MIN_ABI:
        return Availability(False, "landlock", False,
                            f"Landlock ABI {version} : le réseau n'y est pas filtrable (ABI 4, noyau 6.7, requis)")
    return Availability(True, "landlock", False, None)


# -- ruleset --------------------------------------------------------------------


class Ruleset:
    """Ruleset Landlock en cours de construction (fd), et ses règles (pour
    les tests et le journal)."""

    def __init__(self, network: bool) -> None:
        version = abi()
        if version < MIN_ABI:
            raise OSError(0, f"Landlock ABI {version} < {MIN_ABI}")
        self.all = FS_ABI[min(version, 5)]
        net = 0 if network else (NET_BIND_TCP | NET_CONNECT_TCP)
        # Signaux bornés au domaine quand le noyau le sait (O3 (b)). [non mesuré]
        self.signals_scoped = version >= 6
        attr = _AttrScoped(self.all, net, SCOPE_SIGNAL) if self.signals_scoped else _Attr(self.all, net)
        self.fd = _libc.syscall(SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.sizeof(attr), 0)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
        self.rules: list[tuple[str, int]] = []

    def allow(self, path: str, rights: int) -> None:
        try:
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
        except OSError:
            return  # absent : rien à accorder
        try:
            if not stat.S_ISDIR(os.fstat(pfd).st_mode):
                rights &= FILE_RIGHTS
            rights &= self.all
            if not rights:
                return
            beneath = _PathBeneath(rights, pfd)
            if _libc.syscall(SYS_ADD_RULE, self.fd, RULE_PATH_BENEATH, ctypes.byref(beneath), 0) < 0:
                raise OSError(ctypes.get_errno(), f"landlock_add_rule {path}")
            self.rules.append((path, rights))
        finally:
            os.close(pfd)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def _grant(rs: Ruleset, path: str, rights: int, closed: list[str], gits: set[str]) -> None:
    """`rights` sur `path`, sauf ce qui est fermé dessous : `closed` sans
    aucun droit, `gits` en lecture seule (seulement si `rights` écrit)."""
    if any(is_within(path, c, False) for c in closed):
        return
    inner_closed = [c for c in closed if is_within(c, path, False) and c != path]
    inner_gits = [g for g in gits if is_within(g, path, False) and g != path] if rights & WRITE_FILE else []
    if path in gits and rights & WRITE_FILE:
        rs.allow(path, rights & RO)
        return
    if not inner_closed and not inner_gits:
        rs.allow(path, rights)
        return
    if inner_closed:
        rs.allow(path, READ_DIR)
    else:
        rs.allow(path, rights & RO)
    try:
        names = os.listdir(path)
    except OSError:
        return
    for name in names:
        child = os.path.join(path, name)
        try:
            if os.path.islink(child):
                # Un lien n'est jamais suivi par une règle (O_NOFOLLOW) ; sa
                # cible garde ses propres droits.
                continue
        except OSError:
            continue
        _grant(rs, child, rights, closed, gits)


@dataclass
class Plan:
    """Ce que le serveur a décidé pour une commande Linux."""

    ruleset: Ruleset
    scans: dict[str, Scan]  # racine écrivable → dépôts vus avant
    read_only_roots: list[str]  # racines montées en lecture seule (parcours coupé)


def build(policy: Policy) -> Plan:
    rs = Ruleset(policy.network)
    try:
        closed = list(policy.closed)
        for path in SYSTEM:
            if os.path.exists(path):
                _grant(rs, path, RO, closed, set())
        for path in DEV_FILES:
            rs.allow(path, READ_FILE | WRITE_FILE | IOCTL_DEV)
        scans = policy.scans
        gits: set[str] = set()
        for scan in scans.values():
            # Un dépôt « bare » se ferme comme un `.git` (O1).
            gits |= set(scan.gits) | set(scan.bares)
        for top in policy.git_writable:
            gits.discard(os.path.join(top, ".git"))
        for root in policy.roots:
            rights = rs.all if root in scans else RO
            _grant(rs, root, rights, closed, gits)
        for path in policy.read_paths:
            _grant(rs, path, RO, closed, set())
        for path in policy.read_files:
            rs.allow(path, READ_FILE)
        rs.allow(policy.work.base, RO)
        for path in policy.writable_dirs[len(policy.writable):]:
            rs.allow(path, rs.all)
        for git_dir in policy.git_dirs:
            # Commit confiné (R1) : dossier git écrivable pour CE processus ;
            # les empreintes de `gitwrite` remettent après coup ce que
            # Landlock ne sait pas refuser dessous (config, hooks, info,
            # commondir, worktrees, modules, alternates, `refs/miaou/`).
            rs.allow(git_dir, rs.all)
        return Plan(rs, scans, list(policy.read_only_roots))
    except BaseException:
        rs.close()
        raise


def _parent(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as f:
        raw = f.read()
    # Le nom (champ 2) est entre parenthèses et peut en contenir.
    return int(raw[raw.rindex(b")") + 2:].split()[1])


def _threads(pid: int) -> list[int]:
    try:
        return [int(name) for name in os.listdir(f"/proc/{pid}/task")]
    except (OSError, ValueError):
        return []


def protected_pids(start: int | None = None, parent: Callable[[int], int] = _parent) -> list[int]:
    """Processus qu'une commande ne doit jamais signaler (O3) : le serveur
    (le proxy, en inprocess) et TOUS ses ancêtres, `1` compris (sous Docker,
    uv est le PID 1 ; ailleurs `init`, qu'un utilisateur ne peut de toute
    façon pas signaler)."""
    out: list[int] = []
    pid = os.getpid() if start is None else start
    while pid >= 1 and pid not in out:
        out.append(pid)
        if pid == 1:
            break
        try:
            pid = parent(pid)
        except (OSError, ValueError, IndexError):
            break
    return out


def protected_targets(threads: Callable[[int], list[int]] = _threads) -> list[int]:
    """Cibles de `kill` refusées : les PID protégés, les fils de chacun
    (`kill` vers le TID d'un fil secondaire signale tout le processus :
    relecture), leurs groupes (en négatif) et `-1` (tous les processus de
    l'utilisateur). Limite : un fil créé APRÈS le lancement de la commande
    n'est pas dans la liste, et rien ne le ferme avant `LANDLOCK_SCOPE_SIGNAL`
    (ABI 6)."""
    pids = protected_pids()
    targets = list(pids)
    for pid in pids:
        for tid in threads(pid):
            if tid not in targets:
                targets.append(tid)
    for pid in pids:
        try:
            group = os.getpgid(pid)
        except OSError:
            continue
        if -group not in targets:
            targets.append(-group)
    targets.append(-1)
    return targets


def launcher_argv(plan: Plan, network: bool, command: list[str]) -> list[str]:
    targets = ",".join(str(t) for t in protected_targets())
    return [sys.executable, "-I", "-S", confine.__file__, str(plan.ruleset.fd), "1" if network else "0", targets,
            "--", *command]
