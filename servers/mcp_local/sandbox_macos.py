"""Bac à sable macOS : profil Seatbelt (`sandbox-exec -p`) et refus observés
(lot AY-3, spec § 4 ; sondes S2a-S2j, Q4, Q5, Q10 ; mesures de l'étape 1).

Le profil part de `(allow default)` ; les règles plus tardives l'emportent.
Ordre : lecture étroite (`$HOME` refusé, puis racines, dossier de travail,
outils ; `file-read-metadata` sur chaque ancêtre sous `$HOME` d'un chemin
accordé, sans quoi `realpath` échoue — mesuré avec uv), écriture limitée,
liste fermée (proxy, identifiants, `deny`), dossier de travail rouvert (il vit
sous `state/` du proxy), `.git` fermé partout en écriture (regex, casse
d'APFS comprise : mesuré), dépôts « bare » des racines fermés (O1), exception
du cache uv, réseau, services Mach en
liste blanche (`open x.app` fermé, trousseau fermé).

`sandbox-exec` est déprécié : son absence ou un profil refusé rendent le bac à
sable indisponible (E8).
"""

from __future__ import annotations

import collections
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .paths import is_within, realpath
from .sandbox import Availability, Policy

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
LOG = "/usr/bin/log"

# Services Mach permis (Q4 ; S2i/S2j, `s2j_whitelist.sb`). Jamais
# CoreServices.coreservicesd, launchservicesd, lsd.*, quarantine-resolver,
# AppleEvents, SecurityServer.
MACH_WHITELIST = (
    "com.apple.AirPlayXPCHelper",
    "com.apple.FSEvents",
    "com.apple.SystemConfiguration.DNSConfiguration",
    "com.apple.SystemConfiguration.configd",
    "com.apple.analyticsd",
    # Pas cfprefsd : il lit et écrit les préférences de TOUTE application
    # pour le compte du client, hors du bac à sable (relecture d'AY-3 :
    # `defaults write` créait un plist, `defaults read com.apple.dock`
    # lisait) ; `(deny user-preference-write)` n'y fait rien (mesuré).
    # Batterie de S2i/S2j inchangée sans lui (mesuré).
    "com.apple.commcenter.coretelephony.xpc",
    "com.apple.diagnosticd",
    "com.apple.distributed_notifications@Uv3",
    "com.apple.logd",
    "com.apple.spotlight.SearchAgent",
    "com.apple.system.notification_center",
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership",
)

# Fichiers de `/dev` écrivables (et `/dev/fd`). [choix]
DEV_WRITABLE = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/dtracehelper", "/dev/tty",
                "/dev/stdout", "/dev/stderr")

# Noms écrits par un commit au premier niveau d'un dossier git (et leurs
# `.lock`). [choix]
GIT_FILES = "index|HEAD|ORIG_HEAD|COMMIT_EDITMSG|AUTO_MERGE|packed-refs|MERGE_MSG|SQUASH_MSG|FETCH_HEAD"

# Socket du résolveur : seul socket unix permis quand le réseau est ouvert.
MDNS_SOCKET = "/private/var/run/mDNSResponder"


# Noms qui font un dépôt « bare » (`paths.bare_form`), casse ignorée par classes :
# la regex de Seatbelt n'a pas de drapeau de casse.
BARE_NAMES = "(" + "|".join("".join(f"[{c.upper()}{c.lower()}]" for c in n) for n in ("HEAD", "commondir")) + ")"

def _str(path: str) -> str:
    if '"' in path or "\n" in path:
        raise ValueError(f"chemin inexprimable dans un profil : {path!r}")
    return '"' + path.replace("\\", "\\\\") + '"'


_ERE_SPECIAL = re.compile(r'([.\[\]()*+?{}|^$\\])')


def _ere(path: str) -> str:
    if '"' in path or "\n" in path:
        raise ValueError(f"chemin inexprimable dans un profil : {path!r}")
    return _ERE_SPECIAL.sub(r"\\\1", path)


def _ancestors_under(path: str, home: str) -> list[str]:
    out = []
    current = path
    while True:
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
        if not is_within(current, home):
            break
        out.append(current)
    return out


def profile(policy: Policy) -> str:
    """Profil Seatbelt de la politique (texte)."""
    lines = ["(version 1)", "(allow default)"]
    home = policy.home
    readable = [*policy.roots, policy.work.base, *policy.read_paths]
    if not policy.wide:
        lines.append(f'(deny file-read* (subpath {_str(home)}))')
        ancestors: dict[str, None] = {}
        for path in readable + policy.read_files:
            for anc in _ancestors_under(path, home):
                ancestors.setdefault(anc)
        for anc in ancestors:
            lines.append(f"(allow file-read-metadata (literal {_str(anc)}))")
        # Lu par tout processus CoreFoundation (bash compris) : sans effet,
        # mais un refus à chaque commande. [choix]
        lines.append(f'(allow file-read* (literal {_str(os.path.join(home, ".CFUserTextEncoding"))}))')
        for path in readable:
            lines.append(f"(allow file-read* (subpath {_str(path)}))")
        for path in policy.read_files:
            lines.append(f"(allow file-read* (literal {_str(path)}))")
        lines.append("(deny file-write*)")
        for path in policy.writable_dirs:
            lines.append(f"(allow file-write* (subpath {_str(path)}))")
        lines.append("(allow file-write* " + " ".join(f"(literal {_str(d)})" for d in DEV_WRITABLE)
                     + ' (subpath "/dev/fd"))')
    else:
        # Grand ouvert, sauf les racines plafonnées en lecture seule (§ 3).
        for root in policy.roots:
            if root not in policy.writable:
                lines.append(f"(deny file-write* (subpath {_str(root)}))")
    # Terminaux des autres sessions de l'utilisateur : lus et écrits sinon
    # (relecture d'AY-3 : frappe d'un autre terminal captée, texte injecté).
    lines.append(r'(deny file-read* file-write* (regex #"^/dev/(ttys|pty|tty[p-wP-W]|cu\.|tty\.)"))')
    # Signaux : seulement au bac à sable lui-même (le proxy, un autre
    # programme de l'utilisateur, tués ou relancés sinon).
    lines.append("(deny signal)")
    lines.append("(allow signal (target same-sandbox))")
    for path in policy.closed:
        lines.append(f"(deny file-read* file-write* (subpath {_str(path)}))")
    # Le dossier de travail vit sous `state/` du proxy, fermé juste au-dessus.
    lines.append(f"(allow file-read* (subpath {_str(policy.work.base)}))")
    for path in [policy.work.base] if policy.work_writable else [policy.work.cache]:
        lines.append(f"(allow file-write* (subpath {_str(path)}))")
    for path in policy.read_files:
        lines.append(f"(allow file-read* (literal {_str(path)}))")
    lines.append(r'(deny file-write* (regex #"/\.git(/|$)"))')
    # Relecture S3-3 : un `setsid` survit à la commande et formait un dépôt
    # « bare » APRÈS le parcours d'après (pris ensuite pour un dépôt de
    # l'utilisateur, jamais neutralisé). Un nom `HEAD` ou `commondir` (casse
    # ignorée) ne se CRÉE plus sous une racine écrivable, hors du dossier de
    # travail : sans lui, git ne reconnaît pas de « bare ». Création directe,
    # renommage, lien physique ou symbolique, `mkdir` : refusés (mesuré). Le
    # dossier `.git` d'un commit confiné est rouvert plus bas (`GIT_FILES`).
    # Reste le dépôt construit dans le dossier de travail puis DÉPLACÉ sous
    # une racine (Seatbelt juge le chemin renommé, pas son contenu) : repéré
    # par identité (`Shell.moved_from_work`).
    for root in policy.writable:
        lines.append(f'(deny file-write-create (require-all (subpath {_str(root)}) (regex #"/{BARE_NAMES}$") '
                     f'(require-not (subpath {_str(policy.work.base)}))))')
    # Dépôts « bare » des racines (sans nom `.git`, la regex ne les voit pas) :
    # fermés comme un `.git` (O1). Ceux qu'une commande crée sont neutralisés
    # après elle (`sandbox.appeared`).
    # Seatbelt juge au CHEMIN : renommer un dossier parent sortait le dépôt
    # de son `subpath` (relecture). Chaque ancêtre jusqu'à la racine est donc
    # fermé lui-même (`literal` : le dossier, pas son contenu) ; y créer
    # reste permis, le renommer ou en changer les droits non (mesuré).
    frozen: dict[str, None] = {}
    for root, scan in policy.scans.items():
        for bare in sorted(scan.bares):
            lines.append(f"(deny file-write* (subpath {_str(bare)}))")
            current = os.path.dirname(bare) if bare != root else None
            while current is not None and is_within(current, root):
                frozen.setdefault(current)
                if current == root:
                    break
                current = os.path.dirname(current)
    for path in frozen:
        lines.append(f"(deny file-write* (literal {_str(path)}))")
    for git_dir in policy.git_dirs:
        # Commit (R1) : liste des seuls noms qu'un commit écrit. Tout autre
        # nom reste fermé : `commondir`, `config.worktree`, `worktrees/`,
        # `modules/`, `objects/info/alternates` détournaient la config et
        # les hooks lus par le git de l'utilisateur (relecture d'AY-3).
        quoted = _ere(git_dir)
        for sub in ("objects", "refs", "logs"):
            lines.append(f"(allow file-write* (subpath {_str(os.path.join(git_dir, sub))}))")
        lines.append(f'(allow file-write* (regex #"^{quoted}/({GIT_FILES})(\\.lock)?$"))')
        lines.append(f"(deny file-write* (subpath {_str(os.path.join(git_dir, 'refs', 'miaou'))}))")
        lines.append(f"(deny file-write* (subpath {_str(os.path.join(git_dir, 'objects', 'info'))}))")
    if policy.mark is not None:
        # Marque de la commande (survivants, n° 4) : jamais lue, témoin lisible,
        # ni l'une ni l'autre retirée ou remplacée, même en grand ouvert.
        lines.append(f"(deny file-read-data (literal {_str(policy.mark.path)}))")
        lines.append(f"(allow file-read-data (literal {_str(policy.mark.witness)}))")
        lines.append(f"(deny file-write* (subpath {_str(os.path.dirname(policy.mark.path))}))")
    uv = _ere(os.path.join(policy.work.cache, "uv"))
    lines.append(f'(allow file-write* (require-all (regex #"^{uv}/[^/]+/\\.git$") (vnode-type REGULAR-FILE)))')
    if policy.network:
        # Le port du proxy, sur toute adresse (`*` : loopback v4/v6, et l'IP
        # du réseau si le proxy écoute sur 0.0.0.0) ; mesuré, un autre port
        # reste joignable (relecture A1).
        for port in policy.closed_ports:
            lines.append(f'(deny network-outbound (remote ip "*:{int(port)}"))')
        lines.append("(deny network* (remote unix-socket))")
        lines.append(f"(allow network* (remote unix-socket (path-literal {_str(MDNS_SOCKET)})))")
    else:
        lines.append("(deny network*)")
    lines.append("(deny mach-lookup)")
    lines.append("(allow mach-lookup " + " ".join(f'(global-name "{n}")' for n in MACH_WHITELIST) + ")")
    return "\n".join(lines) + "\n"


def argv(policy: Policy, command: list[str]) -> list[str]:
    return [SANDBOX_EXEC, "-p", profile(policy), *command]


# -- survivants (seconde relecture, n° 4) --------------------------------------
#
# Un processus `setsid` (double `fork`, descripteurs fermés) quitte le groupe
# que `killpg` tue et survit à la commande ; il attendait sa fin pour
# construire un dépôt dans le dossier de travail puis le déplacer sous une
# racine, entre deux relevés. Il garde le profil de la commande (Seatbelt est
# hérité, irrévocable). Le profil refuse la LECTURE d'un fichier propre à la
# commande (la marque) et permet celle d'un témoin voisin ; `sandbox_check`
# désigne alors les processus sous CE profil : marque refusée ET témoin permis.
# Le témoin est indispensable : un processus d'une autre application sous un
# profil `deny default` (renderers Chromium, agents système) se voit refuser
# les deux — sans lui, quelque 300 processus de la session passaient pour
# marqués et ont été tués (mesuré à nos dépens, 2026-12-15 : VSCode tombé).
# Un chemin absent rend 1 même hors bac à sable : marque et témoin doivent
# EXISTER. En plus : même uid, et démarré après le lancement de la commande.

_SANDBOX_FILTER_PATH = 1
_PROC_PIDTBSDINFO = 3
_natives_cache = None


def _natives():
    global _natives_cache
    if _natives_cache is None:
        import ctypes
        import platform

        lib = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
        check = lib["sandbox_check"]
        if platform.machine() == "arm64":
            # Fonction variadique : sous arm64 Apple, les arguments variables
            # passent sur la pile, que ctypes ne sait pas viser. Cinq entiers
            # de bourrage remplissent les registres x3-x7 ; le chemin, 9e
            # argument, tombe en tête de pile, là où `va_arg` le lit (mesuré).
            check.argtypes = ([ctypes.c_int, ctypes.c_char_p, ctypes.c_int] + [ctypes.c_long] * 5
                              + [ctypes.c_char_p])
        else:
            check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p]
        check.restype = ctypes.c_int
        pids = lib["proc_listallpids"]
        pids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        pids.restype = ctypes.c_int
        info = lib["proc_pidinfo"]
        info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        info.restype = ctypes.c_int
        _natives_cache = (check, pids, info, platform.machine() == "arm64")
    return _natives_cache


def _denied(pid: int, path: str) -> int:
    check, _, _, arm64 = _natives()
    raw = os.fsencode(path)
    if arm64:
        return check(pid, b"file-read-data", _SANDBOX_FILTER_PATH, 0, 0, 0, 0, 0, raw)
    return check(pid, b"file-read-data", _SANDBOX_FILTER_PATH, raw)


def _bsdinfo(pid: int) -> tuple[int, float] | None:
    """(uid, date de démarrage) de `pid`, ou None (disparu, illisible)."""
    import ctypes

    class BsdInfo(ctypes.Structure):
        _fields_ = [("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
                    ("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
                    ("gid", ctypes.c_uint32), ("ruid", ctypes.c_uint32), ("rgid", ctypes.c_uint32),
                    ("svuid", ctypes.c_uint32), ("svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
                    ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32), ("nfiles", ctypes.c_uint32),
                    ("pgid", ctypes.c_uint32), ("pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
                    ("e_tpgid", ctypes.c_uint32), ("nice", ctypes.c_int32), ("start_tvsec", ctypes.c_uint64),
                    ("start_tvusec", ctypes.c_uint64)]

    _, _, info, _ = _natives()
    buf = BsdInfo()
    if info(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(buf), ctypes.sizeof(buf)) != ctypes.sizeof(buf):
        return None
    if buf.pid != pid:
        return None
    return buf.uid, buf.start_tvsec + buf.start_tvusec / 1e6


@dataclass
class Mark:
    """Marque d'une commande : fichier refusé à la lecture par son profil,
    témoin voisin permis, date de création (aucun processus de la commande
    n'a démarré avant)."""

    path: str
    witness: str
    since: float


def marked(pid: int, mark: Mark) -> bool:
    """`pid` tourne sous le profil qui porte `mark`. Contrôles bon marché
    d'abord : uid et date, puis marque refusée, puis témoin permis."""
    found = _bsdinfo(pid)
    if found is None:
        return False
    uid, started = found
    if uid != os.getuid() or started < mark.since:
        return False
    return _denied(pid, mark.path) == 1 and _denied(pid, mark.witness) == 0


def all_pids() -> list[int]:
    import ctypes

    _, listall, _, _ = _natives()
    size = 4096
    while True:
        buf = (ctypes.c_int * size)()
        count = listall(buf, ctypes.sizeof(buf))
        if count < 0:
            raise OSError(ctypes.get_errno(), "proc_listallpids")
        if count < size:
            return [pid for pid in buf[:count] if pid > 0]
        size *= 2


def new_mark(directory: str) -> Mark:
    """Marque et témoin vides, propres à une commande, sous `directory` (0700).
    La date est prise une seconde avant la création : `start_tvsec` d'un
    processus et l'horloge du proxy ne sont pas comparés à mieux près."""
    import tempfile

    os.makedirs(directory, mode=0o700, exist_ok=True)
    since = time.time() - 1.0
    path = tempfile.mkdtemp(prefix="mark-", dir=directory)
    for name in ("mark", "witness"):
        with open(os.path.join(path, name), "wb"):
            pass
    path = realpath(path)
    return Mark(os.path.join(path, "mark"), os.path.join(path, "witness"), since)


def drop_mark(mark: Mark) -> None:
    for path in (mark.path, mark.witness):
        try:
            os.unlink(path)
        except OSError:
            pass
    try:
        os.rmdir(os.path.dirname(mark.path))
    except OSError:
        pass


SURVIVOR_ROUNDS = 200


def kill_marked(mark: Mark, rounds: int = SURVIVOR_ROUNDS) -> tuple[int, bool]:
    """Tue (SIGKILL) chaque processus marqué par `mark`, tour après tour,
    jusqu'à un tour qui n'en trouve plus (un survivant peut `fork` pendant
    le tour). Rend (tués, fini) ; fini faux si des marqués restent après
    `rounds` tours, ou si marque ou témoin ont disparu (rien n'est tué alors :
    un chemin absent désignerait n'importe quel processus). Le processus
    courant n'est jamais visé."""
    import signal

    if not (os.path.isfile(mark.path) and os.path.isfile(mark.witness)):
        return 0, False
    me = os.getpid()
    killed = 0
    for _ in range(rounds):
        found = [pid for pid in all_pids() if pid != me and marked(pid, mark)]
        if not found:
            return killed, True
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
    return killed, False



def availability() -> Availability:
    if not os.path.isfile(SANDBOX_EXEC):
        return Availability(False, "seatbelt", False, "sandbox-exec absent de ce macOS")
    try:
        probe = subprocess.run(
            [SANDBOX_EXEC, "-p", "(version 1)(allow default)(deny network*)", "/usr/bin/true"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return Availability(False, "seatbelt", False, f"sandbox-exec inutilisable ({e})")
    if probe.returncode != 0:
        err = probe.stderr.decode("utf-8", "replace").strip().splitlines()
        return Availability(False, "seatbelt", False, f"sandbox-exec refuse un profil ({err[0] if err else probe.returncode})")
    return Availability(True, "seatbelt", os.path.isfile(LOG), None)


# -- refus observés (Q5, E7) ---------------------------------------------------

_LINE = re.compile(r"Sandbox: (\S+?)\((\d+)\) deny\(\d+\) (\S+)(?: (.*))?$")

# Refus bénins connus (Q5), fixés par nous : comptés à part, sans marque.
# [choix]
_BENIGN = (
    re.compile(r"/xcrun_db"),
    re.compile(r"/com\.apple\.DeveloperTools/"),
    re.compile(r"PlugInCache"),
    re.compile(r"/C/clang/ModuleCache"),
)


@dataclass
class Collected:
    denials: list[tuple[str, str]] = field(default_factory=list)  # (opération, cible)
    benign: int = 0


class DenialWatcher:
    """Un `log stream` partagé, démarré à la première commande (mesure de
    l'étape 1 : bruit étranger ~1/s, attribution par groupe de processus à
    la lecture de la ligne). Non exhaustif : son silence ne prouve rien."""

    SENTINEL_WAIT_S = 1.0
    START_WAIT_S = 3.0
    BACKLOG_S = 5.0

    def __init__(self, home: str, scratch: str) -> None:
        self.home = home
        # Dossier des fichiers sentinelles (un par attente, supprimé après).
        self.scratch = scratch
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._active: dict[int, Collected] = {}  # pgid → refus
        self._sentinels: dict[str, threading.Event] = {}  # chemin → attente
        self._counter = 0
        # Lignes d'un groupe pas encore inscrit : le processus est lancé
        # AVANT que son groupe soit connu, et un refus peut précéder
        # l'inscription. Gardées `BACKLOG_S`, reprises par `begin`.
        self._backlog: collections.deque[tuple[float, int, str, str]] = collections.deque(maxlen=500)
        self.broken = False

    def _benign(self, target: str) -> bool:
        if any(p.search(target) for p in _BENIGN):
            return True
        return is_within(target, os.path.join(self.home, "Library"))

    def start(self) -> bool:
        """Démarre le flux s'il ne tourne pas, et attend son en-tête : un refus
        journalisé avant n'y serait pas (mesuré : la première commande perdait
        tout). À appeler AVANT de lancer la commande."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            if self.broken:
                return False
            try:
                self._proc = subprocess.Popen(
                    [LOG, "stream", "--style", "compact", "--predicate", 'sender == "Sandbox"'],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
            except OSError:
                self.broken = True
                return False
            ready = threading.Event()
            threading.Thread(target=self._read, args=(self._proc, ready), name="miaou-local-denials",
                             daemon=True).start()
        if not ready.wait(self.START_WAIT_S):
            return self._proc is not None and self._proc.poll() is None
        return True

    def _read(self, proc: subprocess.Popen, ready: threading.Event) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            ready.set()  # première ligne : l'en-tête « Filtering the log data… »
            line = raw.decode("utf-8", "replace").rstrip("\n")
            match = _LINE.search(line)
            if not match:
                continue
            pid = int(match.group(2))
            operation, target = match.group(3), (match.group(4) or "").strip()
            with self._lock:
                event = next((e for path, e in self._sentinels.items() if path in target), None)
                if event is not None:
                    event.set()
                    continue
                try:
                    group = os.getpgid(pid)
                except (ProcessLookupError, PermissionError):
                    group = None
                if group is not None:
                    collected = self._active.get(group)
                    if collected is None:
                        self._backlog.append((time.monotonic(), group, operation, target))
                        continue
                elif len(self._active) == 1:
                    # Processus déjà mort : attribué seulement quand une seule
                    # commande de ce serveur tourne. [choix]
                    collected = next(iter(self._active.values()))
                else:
                    continue
                self._add(collected, operation, target)
        ready.set()

    def _add(self, collected: Collected, operation: str, target: str) -> None:
        if self._benign(target):
            collected.benign += 1
        else:
            collected.denials.append((operation, target))

    def begin(self, pgid: int) -> Collected | None:
        """Inscrit le groupe d'une commande lancée (après `start`)."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return None
            collected = Collected()
            self._active[pgid] = collected
            horizon = time.monotonic() - self.BACKLOG_S
            kept = collections.deque(maxlen=self._backlog.maxlen)
            for item in self._backlog:
                if item[0] < horizon:
                    continue
                if item[1] == pgid:
                    self._add(collected, item[2], item[3])
                else:
                    kept.append(item)
            self._backlog = kept
            return collected

    def end(self, pgid: int) -> Collected | None:
        """Attend que le journal ait rattrapé la fin de la commande (refus
        sentinelle, au plus `SENTINEL_WAIT_S`), puis rend ce qui a été vu."""
        self._flush()
        with self._lock:
            return self._active.pop(pgid, None)

    def _flush(self) -> None:
        """Refus sentinelle : un `cat` confiné à qui la lecture d'un fichier
        EXISTANT, propre à cette attente, est refusée ; sa ligne au journal
        dit que le flux a rattrapé la fin de la commande. Un chemin absent ne
        sert pas : ENOENT passe avant le bac à sable, rien n'est journalisé
        (mesuré)."""
        with self._lock:
            self._counter += 1
            marker = os.path.join(self.scratch, f".miaou-sentinel-{os.getpid()}-{self._counter}")
        try:
            os.makedirs(self.scratch, exist_ok=True)
            with open(marker, "w"):
                pass
        except OSError:
            return
        event = threading.Event()
        with self._lock:
            self._sentinels[marker] = event
        try:
            proc = subprocess.Popen(
                [SANDBOX_EXEC, "-p", f"(version 1)(allow default)(deny file-read-data (literal {_str(marker)}))",
                 "/bin/cat", marker],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            event.wait(self.SENTINEL_WAIT_S)
        except OSError:
            pass
        finally:
            with self._lock:
                self._sentinels.pop(marker, None)
            try:
                os.unlink(marker)
            except OSError:
                pass

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()

