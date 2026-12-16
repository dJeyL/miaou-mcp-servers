"""Outil `bash` du serveur `local` (lot AY-3, spec § 2 à § 8 ; E2-E4, E7, E10,
E11). Fonctions synchrones, appelées sous `asyncio.to_thread`.

Même découpage que les écritures : `Shell.plan` (garde du `cwd`, mode,
politique du bac à sable, avertissements, carte), puis `Shell.run` (dossier
de travail, instantané du dépôt du `cwd`, lancement confiné, sortie, refus).

Une commande, un processus `bash --noprofile --norc -c`, sans état entre deux
appels, stdin fermé, dans un nouveau groupe de processus : tué entier à
l'échéance, et aussi quand bash rend la main (un `cmd &` oublié ne survit
pas). Limite : un processus qui fait `setsid` survit — confiné, le bac à
sable s'hérite.

Sous Windows (AY-4) : pas de bac à sable. Git Bash est lancé en intégrité
basse dans un Job Object (`sandbox_windows`) : l'écriture se limite aux
racines étiquetées Low et au dossier de travail ; lecture et réseau restent
ouverts. Avant chaque commande, chaque `.git` trouvé sous les racines
écrivables (et chaque dossier protégé) reçoit une étiquette Medium explicite
et est tenu par un handle sans partage de suppression jusqu'à la fin ; le Job
entier est tué à l'échéance comme à la fin de bash.
"""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .checkpoints import Checkpoints
from .cmdwords import matches, min_prefix, simple_words
from .config import PROXY_DIR, LocalConfig
from .fsops import READ_CAP
from .modes import FREE, SHELL, CallMeta, decide, effective, max_mode, network_open
from .visible import capped, visible_line, visible_name
from .paths import PathGuard, PathRefused, Root, is_link, is_within, normalize_input, realpath, show
from .sandbox import (
    DEFAULT_TIMEOUT_S,
    MAX_TIMEOUT_S,
    Availability,
    Policy,
    WorkDir,
    closed_paths,
    moved_in,
    prepare_scans,
    repo_identities,
    shell_path_env,
    tool_dirs,
    undo,
    undo_appeared,
)

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
IS_WINDOWS = sys.platform == "win32"

# Phrase de la carte et du message sans bac à sable (F4).
NO_SANDBOX_SENTENCE = (
    "Aucun bac à sable : la commande a tes droits en lecture, réseau compris ; "
    "elle n'écrit que dans les racines, les dossiers de travail et les dossiers que Windows "
    "laisse en intégrité basse."
)
# Racine au parcours coupé sous Windows (F10).
CUT_ROOT_REFUSAL = (
    "trop d'entrées ou dossier illisible ; les dépôts git n'ont pas pu être tous protégés"
)

# Octets gardés en tête et en queue de chaque flux pendant la lecture : la
# sortie entière d'une commande bavarde n'est jamais tenue en mémoire. [choix]
_KEEP_BYTES = READ_CAP * 4

DENIAL_SAMPLES = 5  # E7

# Avertissements consultatifs de la carte (§ 7) : ils aident l'humain, ne
# décident jamais (AY-a). [choix]
_NETWORK_CMD = re.compile(
    r"(?:^|[\s;&|(`])(?:curl|wget|ssh|scp|sftp|rsync|nc|ncat|telnet|ftp"
    r"|git\s+(?:push|pull|fetch|clone|ls-remote)"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:install|i|ci|add|update|publish)"
    r"|pip3?\s+install|uv\s+(?:add|sync|lock|pip\s+install|tool\s+install)"
    r"|cargo\s+(?:install|fetch|update|publish)|go\s+(?:get|install|mod\s+download)"
    r"|brew\s+(?:install|upgrade|update))(?=$|[\s;&|)`])"
)
_SUDO = re.compile(r"(?:^|[\s;&|(`])(?:sudo|doas|su)(?=$|\s)")
_GIT_DIR = re.compile(r"(?:^|[\s/'\"=])\.git(?=$|[\s/'\";&|)])")
_SYSTEM_PREFIXES = ("/usr", "/bin", "/sbin", "/opt", "/etc", "/dev", "/proc", "/sys", "/System", "/Library",
                    "/Applications", "/nix", "/snap", "/private/etc")



# Sous Windows (AY-4) : variable qui porte la commande, retirée de l'export
# avant de l'évaluer (les programmes lancés ne la voient pas).
WINDOWS_COMMAND_VAR = "MIAOU_LOCAL_COMMAND"
WINDOWS_WRAPPER = f'export -n {WINDOWS_COMMAND_VAR}; eval "${WINDOWS_COMMAND_VAR}"'

class ShellError(Exception):
    """Commande refusée avant tout lancement ; message adressé au modèle."""


@dataclass
class ShellPlan:
    command: str
    cwd: str  # résolu
    root: Root  # racine du `cwd` (plafond qui borne le mode, § 3)
    mode: str  # mode effectif
    network: bool
    timeout_s: int
    repository: str | None  # dépôt du `cwd`, instantané avant la commande (E11)
    warnings: list[str]
    kind: str | None
    fallback: str | None = None  # "integrity-levels" sans bac à sable (F4)
    # Relecture A3 : racines écrivables pour CETTE commande (None : toutes
    # celles que le plafond permet, cas d'une commande approuvée), et pourquoi
    # d'autres ne le sont pas (dit dans la carte, le message et le résultat).
    writable: list[str] | None = None
    narrowed: list[str] = field(default_factory=list)
    # Sans bac à sable (Windows, étiquettes fixes) : une commande qui serait
    # libre est posée en question, motif ici.
    ask_reason: str | None = None

    @property
    def roots(self) -> list[Root]:
        return [self.root]

    def meta(self) -> dict[str, Any]:
        return {"operation": "bash", "command": self.command, "cwd": show(self.cwd)}

    def card(self) -> dict[str, Any]:
        """Carte d'une commande (E4). Déterministe : elle entre dans
        l'empreinte de la question. `words` et `min_prefix` (E13) : les mots
        de la commande tels que le serveur les compare à un préfixe, et le
        nombre minimal de mots d'un préfixe ; absents ensemble quand aucun
        préfixe n'est possible (commande composée, analyse qui échoue,
        programme à accord exact seulement, chaîne de lanceurs sans programme
        après elle). MIAOU ne découpe rien lui-même."""
        box: dict[str, Any] = {"kind": self.kind, "network": "open" if self.network else "closed"}
        if self.fallback is not None:
            box["fallback"] = self.fallback
        card: dict[str, Any] = {
            "sandbox": box,
            "warnings": list(self.warnings),
            "checkpoint_scope": [show(self.repository)] if self.repository and self.mode != "read-only" else [],
        }
        words = simple_words(self.command)
        need = min_prefix(words) if words is not None else None
        if words is not None and need is not None and need <= len(words):
            card["words"] = words
            card["min_prefix"] = need
        return card


def message(plan: ShellPlan) -> str:
    """Message autoportant de la question (R9) : un client générique n'a que lui."""
    network = "réseau ouvert" if plan.network else "réseau coupé"
    lines = [
        "Les outils `local` demandent l'autorisation de lancer une commande sur l'ordinateur.",
        "Commande :",
        *[f"  {visible_line(line)}" for line in capped(plan.command.split("\n"), 40)],
        f"Dossier : {visible_name(show(plan.cwd))}",
        f"Mode : {plan.mode}",
        NO_SANDBOX_SENTENCE if plan.fallback is not None else
        f"Bac à sable : {plan.kind or 'aucun'}, {network} ; écriture limitée aux racines et au dossier de travail.",
    ]
    if plan.repository and plan.mode != "read-only":
        lines.append(f"Défaire possible : dépôt {show(plan.repository)} seulement ; ailleurs, rien de récupérable.")
    else:
        lines.append("Défaire : impossible (hors dépôt git) ; rien de récupérable.")
    lines += [visible_line(f"Attention : {w}") for w in plan.warnings]
    return "\n".join(lines)


@dataclass
class _Stream:
    head: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    total: int = 0


def _drain(pipe: Any, out: _Stream) -> None:
    while True:
        chunk = pipe.read(65536)
        if not chunk:
            break
        out.total += len(chunk)
        room = _KEEP_BYTES - len(out.head)
        if room > 0:
            out.head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            out.tail += chunk
            if len(out.tail) > _KEEP_BYTES:
                del out.tail[: len(out.tail) - _KEEP_BYTES]
    pipe.close()


def _render(name: str, stream: _Stream, cap: int) -> str:
    """Flux décodé, début et fin gardés, milieu coupé et compté."""
    if stream.total == 0:
        return ""
    head = stream.head.decode("utf-8", "replace")
    tail = stream.tail.decode("utf-8", "replace")
    lost = stream.total - len(stream.head) - len(stream.tail)
    whole = head + tail if lost == 0 else None
    if whole is not None and len(whole) <= cap:
        return f"[{name}]\n{whole}"
    half = cap // 2
    text_head = head[:half]
    text_tail = (tail if tail else head[half:])[-half:]
    return (
        f"[{name}, {stream.total} octets : début et fin seulement]\n{text_head}\n"
        f"[… milieu coupé …]\n{text_tail}"
    )


@dataclass
class ShellResult:
    text: str
    checkpoint: str | None
    repositories: list[str]
    blocked: dict[str, Any] | None
    exit_code: int | None  # None : tuée à l'échéance ; négatif : tuée par ce signal


class Shell:
    def __init__(
        self,
        config: LocalConfig,
        guard: PathGuard,
        availability: Availability,
        bash: str | None,
        checkpoints: Checkpoints,
        state_dir: str,
        home: str | None = None,
    ) -> None:
        self.config = config
        self.guard = guard
        self.availability = availability
        self.bash = bash
        self.checkpoints = checkpoints
        self.state_dir = state_dir
        self.home = realpath(home if home is not None else os.path.expanduser("~"))
        self.proxy_dir = realpath(PROXY_DIR)
        self.path_env = os.environ.get("PATH", "/usr/bin:/bin")
        self.watcher = None
        # Windows (AY-4) : étiquettes des racines (`sandbox_windows.LabelBook`),
        # posées par le serveur ; None ailleurs.
        self.labels: Any = None
        # Motif quand les étiquettes ne sont pas gérées (n° 12 : inventaire
        # tenu par un autre proxy).
        self.labels_refusal: str | None = None
        # Windows : copie privée de Git (`sandbox_windows.PrivateGit`), dont le
        # bash démarre en Low même quand un Git Bash de l'utilisateur tourne.
        self.private_git: Any = None
        self.no_sandbox = not availability.available and availability.fallback is not None
        # Port d'écoute du proxy (ou du serveur lancé seul), fermé aux
        # commandes (relecture A1) ; posé par `LocalServer.close_port`.
        self.closed_ports: list[int] = []
        # Relecture S3-3 : identités des dépôts vus dans chaque dossier de
        # travail (par conversation, en mémoire seulement), relevées à la fin
        # de chaque commande et au début de la suivante. Un dépôt d'une racine
        # qui en porte une y a été DÉPLACÉ (par un survivant `setsid`, sous
        # macOS) : défait avant la commande suivante.
        self._work_repos: dict[str, set[tuple]] = {}
        self._work_lock = threading.Lock()
        # Seconde relecture, n° 4 : marques dont des processus restaient en
        # vie après `kill_marked` ; retentées avant chaque commande.
        self._stale_marks: list[Any] = []
        if IS_MAC and availability.reports_denials:
            from .sandbox_macos import DenialWatcher

            self.watcher = DenialWatcher(self.home, os.path.join(realpath(state_dir), "sentinels"))

    # -- plan ------------------------------------------------------------------

    def resolve_cwd(self, raw: str | None) -> tuple[Root, str]:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if len(self.guard.roots) != 1:
                listed = ", ".join(show(r.path) for r in self.guard.roots)
                raise ShellError(f"cwd requis avec plusieurs racines (l'une de : {listed}, ou un de leurs dossiers)")
            raw = self.guard.roots[0].path
        root, resolved = self.guard.resolve(raw)
        if not os.path.isdir(resolved):
            raise ShellError(f"cwd : pas un dossier : {raw}")
        return root, resolved

    def granted(self, meta: CallMeta, command: str, cwd: str, network: bool) -> bool:
        """Accord « toujours » de cette commande EXACTE (E3), ou d'un préfixe de
        ses mots si elle est une commande simple (E13), dans ce `cwd` résolu,
        donné réseau ouvert si `network` (réseau EFFECTIF de l'appel) : un accord
        réseau ouvert vaut aussi réseau coupé, pas l'inverse."""
        candidates = [raw_cwd for granted_command, raw_cwd, granted_network in meta.commands
                      if granted_command == command and (granted_network or not network)]
        candidates += [raw_cwd for prefix, raw_cwd, granted_network in meta.prefixes
                       if (granted_network or not network) and matches(prefix, command)]
        for raw_cwd in candidates:
            try:
                # Même résolution que le `cwd` de l'appel (relatif = racine
                # unique, liens résolus, interdits refusés).
                _, resolved = self.guard.resolve(raw_cwd)
            except (PathRefused, OSError):
                continue
            if resolved == cwd:
                return True
        return False

    def plan(self, command: str, raw_cwd: str | None, timeout_s: int | None, meta: CallMeta) -> ShellPlan:
        if not isinstance(command, str) or not command.strip():
            raise ShellError("commande vide")
        if "\x00" in command:
            raise ShellError("caractère nul refusé dans la commande")
        root, cwd = self.resolve_cwd(raw_cwd)
        mode = effective(meta, [(show(root.path), root.ceiling)], self.config.dangerous_modes)[0]
        # Sans bac à sable, rien ne coupe le réseau (F4).
        network = True if self.no_sandbox else network_open(meta, mode, self.config.dangerous_modes)
        timeout = DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
        timeout = max(1, min(int(timeout), MAX_TIMEOUT_S))
        repository = self.checkpoints.repo_of(cwd) if mode != "read-only" else None
        if repository is not None:
            top_root = self.guard.root_of(repository)
            if top_root is None or max_mode(top_root.ceiling, self.config.dangerous_modes) == "read-only":
                repository = None
        warnings = self.warnings(command, network)
        writable, narrowed, ask_reason = self._writable_roots(meta, root, cwd, command, network)
        warnings += narrowed
        if ask_reason:
            warnings.append(ask_reason)
        return ShellPlan(
            command=command,
            cwd=cwd,
            root=root,
            mode=mode,
            network=network,
            timeout_s=timeout,
            repository=repository,
            warnings=warnings,
            kind=self.availability.kind,
            fallback=self.availability.fallback if self.no_sandbox else None,
            writable=writable,
            narrowed=narrowed,
            ask_reason=ask_reason,
        )

    def _writable_roots(self, meta: CallMeta, root: Root, cwd: str, command: str,
                        network: bool) -> tuple[list[str] | None, list[str], str | None]:
        """Relecture A3 : une commande LIBRE (sans question) n'écrit que dans
        les racines où le shell serait libre lui aussi, à leur propre mode
        effectif (le mode de la conversation borné par LEUR plafond) ; les
        autres sont en lecture seule pour elle, sans quoi le plafond `ask`
        d'une racine se contournait par un `cwd` pris dans une autre. Un accord
        « toujours » vaut pour la racine de son `cwd`, pas pour les autres. Une
        commande APPROUVÉE garde toutes les racines que leur plafond permet :
        l'humain a vu la commande. Sans bac à sable (Windows) : rien ne se ferme
        par commande, une commande qui serait libre devient une question."""
        dangerous = self.config.dangerous_modes
        granted = self.granted(meta, command, cwd, network)
        action = decide(meta, "bash", SHELL, [(show(root.path), root.ceiling)], dangerous,
                        granted_command=granted, no_sandbox=self.no_sandbox).action
        if action != FREE:
            return None, [], None
        writable, lower = self.free_roots(meta, [root.path], "bash", SHELL)
        if lower and self.no_sandbox:
            names = ", ".join(f"{show(r.path)} (plafond {r.ceiling})" for r in lower)
            return None, [], (
                f"approbation demandée : sans bac à sable, la commande pourrait aussi écrire dans {names}, "
                f"où elle ne serait pas libre"
            )
        narrowed = [f"racine {show(r.path)} en lecture seule pour cette commande : son plafond "
                    f"({r.ceiling}) y demanderait une approbation" for r in lower]
        return writable, narrowed, None

    def free_roots(self, meta: CallMeta, own: list[str], tool: str, family: str) -> tuple[list[str], list[Root]]:
        """Racines qu'un geste LIBRE peut écrire (relecture A3) : celles de
        `own` (le geste y a été jugé libre), plus chaque autre racine où le
        même geste serait libre à son propre mode effectif. Rend aussi les
        racines écartées pour cette raison ; celles qu'un plafond `read-only`
        ferme ne figurent dans aucune des deux listes."""
        dangerous = self.config.dangerous_modes
        writable: list[str] = []
        lower: list[Root] = []
        for other in self.guard.roots:
            if max_mode(other.ceiling, dangerous) == "read-only":
                continue  # fermée par son plafond, comme avant
            if other.path in own:
                writable.append(other.path)
                continue
            verdict = decide(meta, tool, family, [(show(other.path), other.ceiling)], dangerous,
                             no_sandbox=self.no_sandbox)
            if verdict.action == FREE and verdict.mode != "read-only":
                writable.append(other.path)
            else:
                lower.append(other)
        return writable, lower

    def warnings(self, command: str, network: bool) -> list[str]:
        out: list[str] = []
        if _SUDO.search(command):
            out.append("élévation de privilèges (sudo)" + ("" if self.no_sandbox else " : sans effet dans le bac à sable"))
        if _NETWORK_CMD.search(command):
            out.append("commande réseau" + ("" if network else " : le réseau est coupé dans le bac à sable"))
        if _GIT_DIR.search(command):
            out.append(".git : fermé à la commande (les outils git_* l'écrivent)")
        try:
            tokens = shlex.split(command, comments=True)
        except ValueError:
            tokens = command.split()
        outside: list[str] = []
        # `~` désigne le dossier de travail dans la commande (HOME) : seuls les
        # chemins absolus comptent.
        for token in tokens:
            for piece in re.split(r"[=;&|()<>]", token):
                if IS_WINDOWS:
                    resolved = self._windows_path(piece)
                    if resolved is None:
                        continue
                elif not piece.startswith("/"):
                    continue
                else:
                    try:
                        resolved = realpath(piece)
                    except OSError:
                        continue
                if self.guard.root_of(resolved) is not None:
                    continue
                if any(is_within(resolved, p) for p in self._system_dirs()):
                    continue
                if piece not in outside:
                    outside.append(piece)
        if outside:
            listed = ", ".join(outside[:3]) + (f" et {len(outside) - 3} autre(s)" if len(outside) > 3 else "")
            out.append(f"chemin hors des racines : {listed}")
        return out

    @staticmethod
    def _windows_path(piece: str) -> str | None:
        """Chemin absolu d'un mot de commande Git Bash (`/c/…`, `C:/…`), résolu ;
        None pour un chemin de Git Bash (`/usr/…`), relatif ou injugeable."""
        if not (piece.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", piece)):
            return None
        try:
            return realpath(normalize_input(piece))
        except (PathRefused, OSError, ValueError):
            return None

    @staticmethod
    def _system_dirs() -> list[str]:
        if not IS_WINDOWS:
            return list(_SYSTEM_PREFIXES)
        found = [os.environ.get(k) for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")]
        return [realpath(p) for p in found if p]

    # -- politique --------------------------------------------------------------

    @property
    def work_root(self) -> str:
        """Dossier de TOUS les dossiers de travail."""
        return realpath(os.path.join(self.state_dir, "work"))

    def workdir(self, conversation: str) -> WorkDir:
        base = os.path.join(self.state_dir, "work", conversation)
        work = WorkDir(base)
        work.ensure()
        os.utime(base)  # ménage par âge (§ 6)
        return WorkDir(realpath(base))

    def note_work(self, work: WorkDir) -> None:
        """Relève les dépôts du dossier de travail `work` (S3-3), en plus des
        relevés précédents : un dépôt déplacé depuis n'y est plus, son
        identité doit rester connue.

        macOS seulement (seconde relecture, n° 13) : seul système où une
        commande laisse un survivant (`setsid` ; Linux le refuse, Windows tue
        le Job). Ailleurs le relevé n'a pas d'objet et ext4 RÉUTILISE les
        inodes (mesuré sous ext4 : 200 sur 200) : un `.git` de l'utilisateur
        qui reprenait l'inode d'un dépôt supprimé du dossier de travail était
        défait. Sous macOS, APFS ne réutilise pas d'inode et l'identité porte
        la date de naissance."""
        if not IS_MAC:
            return
        found = repo_identities(work.base)
        with self._work_lock:
            self._work_repos.setdefault(work.base, set()).update(found)

    def moved_from_work(self, policy: Policy) -> list[tuple[str, str, bool]]:
        """Défait les dépôts des racines venus d'un dossier de travail (toute
        conversation), et les retire des dépôts à fermer de `policy`. macOS
        seulement (n° 13, `note_work`)."""
        if not IS_MAC:
            return []
        with self._work_lock:
            known = set().union(*self._work_repos.values()) if self._work_repos else set()
        if not known:
            return []
        return undo(moved_in(policy.scans, known))

    @property
    def marks_dir(self) -> str:
        return os.path.join(realpath(self.state_dir), "marks")

    def end_survivors(self, policy: Policy) -> list[str]:
        """Tue les processus de la commande encore en vie (macOS : survivants
        `setsid`, que `killpg` ne vise pas), AVANT le parcours d'après et le
        relevé du dossier de travail : un survivant n'agit plus entre deux
        commandes (seconde relecture, n° 4). Rend les notes au modèle."""
        mark, policy.mark = policy.mark, None
        return self._end_mark(mark) if mark is not None else []

    def _end_mark(self, mark: Any) -> list[str]:
        from . import sandbox_macos

        notes: list[str] = []
        try:
            killed, done = sandbox_macos.kill_marked(mark)
        except OSError as e:
            killed, done = 0, False
            notes.append(f"Processus de la commande non recherchés ({e}) : un processus détaché peut survivre")
        if killed:
            notes.append(f"Processus détaché(s) de la commande (setsid, démon) tué(s) à sa fin : {killed}")
        if done:
            sandbox_macos.drop_mark(mark)
        else:
            with self._work_lock:
                self._stale_marks.append(mark)
            notes.append("Processus de la commande encore en vie après leur recherche : retentée à la commande suivante")
        return notes

    def _retry_stale_marks(self) -> None:
        with self._work_lock:
            marks, self._stale_marks = self._stale_marks, []
        for mark in marks:
            self._end_mark(mark)

    def policy(self, plan: ShellPlan, work: WorkDir) -> Policy:
        return self._policy(plan.mode, plan.network, work, only=plan.writable)

    def _policy(
        self,
        mode: str,
        network: bool,
        work: WorkDir,
        git_writable: list[str] | None = None,
        extra_read: list[str] | None = None,
        read_files: list[str] | None = None,
        only: list[str] | None = None,
    ) -> Policy:
        """`only` : racines écrivables retenues par le plan (A3) ; None = toutes
        celles que le plafond permet."""
        writable: list[str] = []
        if mode != "read-only":
            for root in self.guard.roots:
                if only is not None and root.path not in only:
                    continue
                if max_mode(root.ceiling, self.config.dangerous_modes) != "read-only":
                    writable.append(root.path)
        read_paths = tool_dirs(self.home, self.path_env, self.proxy_dir, self.config.read_paths)
        for path in extra_read or []:
            if path not in read_paths:
                read_paths.append(path)
        policy = Policy(
            roots=[r.path for r in self.guard.roots],
            writable=writable,
            work=work,
            work_writable=mode != "read-only",
            read_paths=read_paths,
            closed=closed_paths(self.home, self.proxy_dir, self.config.deny),
            home=self.home,
            wide=IS_MAC and mode == "unrestricted",
            network=network,
            closed_ports=list(self.closed_ports),
            read_files=list(read_files or []),
            git_writable=list(git_writable or []),
        )
        if IS_MAC:
            from . import sandbox_macos

            self._retry_stale_marks()
            policy.mark = sandbox_macos.new_mark(self.marks_dir)
        self.note_work(work)
        prepare_scans(policy, self.work_root)
        policy.moved = self.moved_from_work(policy)
        return policy

    def git_wrap(self, mode: str, network: bool, conversation: str, top: str, hooks_dir: str | None,
                 git_dirs: list[str], global_config: str, only: list[str] | None = None) -> Any:
        """Enveloppe de `run_git` pour un commit à hooks (§ 9, E12) : bac à
        sable du mode, `.git` de `top` écrivable pour ce seul processus,
        dossier des hooks lisible (un hook illisible serait sauté en
        silence par git), HOME et caches = dossier de travail de la
        conversation. `git_dirs` : dossier git et dossier commun du dépôt
        (worktree lié, sous-module). Config globale : la copie filtrée
        `global_config` (O2), écrite dans le dossier de travail et désignée par
        `GIT_CONFIG_GLOBAL` ; `~/.gitconfig` et ses `include` restent fermés.
        `only` : racines écrivables d'un commit LIBRE (relecture A3, comme une
        commande `bash` libre) ; None = approuvé, toutes celles que le plafond
        permet."""
        import tempfile

        from .gitrun import GitFailed

        def wrap(cmd: list[str], env: dict[str, str]):
            work = self.workdir(conversation)
            fd, config = tempfile.mkstemp(prefix="gitconfig-", dir=work.tmp)
            with os.fdopen(fd, "wb") as f:
                f.write(global_config.encode("utf-8", "surrogateescape"))

            def forget() -> None:
                try:
                    os.unlink(config)
                except OSError:
                    pass

            extra = [realpath(hooks_dir)] if hooks_dir and os.path.isdir(hooks_dir) else []
            policy = self._policy(mode, network, work, git_writable=[top], extra_read=extra, only=only)
            policy.git_dirs = list(git_dirs)
            new_env = dict(env)
            new_env.update(self.env(work, network))
            new_env["GIT_CONFIG_GLOBAL"] = config

            def finish() -> None:
                # Un hook confiné peut créer un dépôt sous une racine (« bare »
                # sous macOS, `.git` aussi sous Linux) ou un lien vers le
                # dossier de travail, comme une commande `bash` : défaits
                # pareil (relecture), sans quoi le git de l'utilisateur en
                # exécuterait la config hors bac à sable.
                try:
                    self.end_survivors(policy)
                    undo_appeared(policy.scans, self.work_root)
                    self.note_work(work)
                finally:
                    forget()

            if IS_MAC:
                from . import sandbox_macos

                try:
                    return sandbox_macos.argv(policy, cmd), new_env, (), finish
                except ValueError as e:
                    self.end_survivors(policy)
                    forget()
                    raise GitFailed(f"bac à sable impossible à construire : {e}") from None
            from . import sandbox_linux

            try:
                linux = sandbox_linux.build(policy)
            except BaseException:
                forget()
                raise

            def cleanup() -> None:
                linux.ruleset.close()
                finish()

            return sandbox_linux.launcher_argv(linux, network, cmd), new_env, (linux.ruleset.fd,), cleanup

        return wrap

    def env(self, work: WorkDir, network: bool) -> dict[str, str]:
        """Environnement en liste blanche (AY-f, étage 1) : rien de celui du
        proxy dans le sien, aucun agent SSH. Ne cache pas celui du proxy à
        qui le lit ailleurs (relecture S3-2 : `KERN_PROCARGS2` sous macOS)."""
        env = {key: value for key, value in os.environ.items() if key == "LANG" or key.startswith("LC_")}
        cache = work.cache
        path_env = shell_path_env(self.path_env, self.proxy_dir)
        if IS_WINDOWS:
            env.update(self._windows_env(work))
            path_env = self._windows_path_env(path_env)
        env.update({
            "PATH": path_env,
            "HOME": work.home,
            "TMPDIR": work.tmp,
            "TERM": "dumb",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            # Un `git status` ne tente pas de réécrire l'index (refusé par le
            # bac à sable : un refus journalisé à chaque `git status`). [choix]
            "GIT_OPTIONAL_LOCKS": "0",
            "XDG_CACHE_HOME": cache,
            "UV_CACHE_DIR": os.path.join(cache, "uv"),
            "GOCACHE": os.path.join(cache, "go-build"),
            "GOPATH": os.path.join(cache, "go"),
            "GOMODCACHE": os.path.join(cache, "go", "pkg", "mod"),
            "npm_config_cache": os.path.join(cache, "npm"),
            "npm_config_update_notifier": "false",
            "CLANG_MODULE_CACHE_PATH": os.path.join(cache, "clang"),
            # Les `.pyc` des bibliothèques hors racine (Homebrew, uv) ne
            # s'écrivent pas : refus à chaque import non compilé. [choix]
            "PYTHONPYCACHEPREFIX": os.path.join(cache, "pycache"),
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_ANALYTICS": "1",
        })
        env.setdefault("LANG", "C.UTF-8")
        if IS_WINDOWS:
            # Git Bash monte `/tmp` sur `TMP` (M-d) : le dossier de travail.
            env.update({"TMP": work.tmp, "TEMP": work.tmp})
        if not network:
            # Échouer vite plutôt qu'attendre un réseau coupé. [choix]
            env.update({"UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never", "GOPROXY": "off",
                        "GOTOOLCHAIN": "local", "npm_config_offline": "true"})
        return env

    # Variables que Git Bash, git et uv exigent sous Windows (mesuré, M-a, M-e).
    # `APPDATA`, `LOCALAPPDATA` et `USERPROFILE` désignent les vrais dossiers :
    # l'écriture y est refusée par le filet (Low), et uv ou git y LISENT leur
    # config. [choix]
    _WINDOWS_ENV_KEYS = (
        "SystemRoot", "SystemDrive", "windir", "ComSpec", "PATHEXT", "USERPROFILE", "USERNAME", "USERDOMAIN",
        "COMPUTERNAME", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS", "OS",
        "APPDATA", "LOCALAPPDATA", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
        "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432", "ALLUSERSPROFILE", "PUBLIC",
    )

    def _windows_env(self, work: WorkDir) -> dict[str, str]:
        wanted = {k.upper() for k in self._WINDOWS_ENV_KEYS}
        return {key: value for key, value in os.environ.items() if key.upper() in wanted}

    def windows_bash(self) -> str | None:
        """Bash lancé sous Windows : celui de la copie privée de Git une fois
        prête, celui de l'installation sinon."""
        return self.private_git.bash if self.private_git is not None else self.bash

    def _windows_path_env(self, path_env: str) -> str:
        """Outils de Git for Windows d'abord (`usr\\bin`, `mingw64\\bin`, `cmd`) :
        sans profil (`--noprofile`), Git Bash ne les ajoute pas. Ceux de la copie
        privée quand elle sert, et alors aucun de l'installation d'origine : un
        outil MSYS d'origine buterait sur le même espace d'objets."""
        bash = self.windows_bash()
        if not bash:
            return path_env
        def dirs(top: str) -> list[str]:
            return [os.path.join(top, "usr", "bin"), os.path.join(top, "mingw64", "bin"), os.path.join(top, "cmd")]

        first = dirs(os.path.dirname(os.path.dirname(os.path.dirname(bash))))
        dropped = {os.path.normcase(os.path.normpath(p))
                   for p in first + (dirs(os.path.dirname(os.path.dirname(os.path.dirname(self.bash))))
                                     if self.bash else [])}
        kept = [p for p in path_env.split(os.pathsep) if p and os.path.normcase(os.path.normpath(p)) not in dropped]
        return os.pathsep.join(first + kept)

    # -- exécution --------------------------------------------------------------

    def argv(self, plan: ShellPlan, policy: Policy) -> tuple[list[str], Any]:
        assert self.bash is not None
        command = [self.bash, "--noprofile", "--norc", "-c", plan.command]
        if IS_MAC:
            from . import sandbox_macos

            try:
                return sandbox_macos.argv(policy, command), None
            except ValueError as e:  # chemin à guillemet ou saut de ligne
                raise ShellError(f"bac à sable impossible à construire : {e}") from None
        if IS_LINUX:
            from . import sandbox_linux

            linux = sandbox_linux.build(policy)
            return sandbox_linux.launcher_argv(linux, policy.network, command), linux
        raise ShellError("bac à sable indisponible sur ce système")

    # -- Windows (AY-4) ------------------------------------------------------------

    def windows_ready(self, plan: ShellPlan) -> None:
        """Refus avant tout geste : étiquette de la racine du `cwd` pas encore
        posée (F5 (i)) ou en échec."""
        if self.labels is None:
            raise ShellError("filet d'intégrité indisponible : étiquettes non gérées"
                             + (f" ({self.labels_refusal})" if self.labels_refusal else ""))
        why = self.labels.pending(plan.root.path)
        if why is not None:
            raise ShellError(f"commande refusée dans {show(plan.root.path)} : {why}")
        why = self.private_git.pending() if self.private_git is not None else None
        if why is not None:
            raise ShellError(f"commande refusée pour l'instant : {why}")

    def protected_under(self, policy: Policy) -> list[str]:
        """Dossiers protégés sous une racine écrivable (F5 (ii)), présents ou
        non, liens compris : `LabelBook.protect` crée l'absent (S4-1) et ferme
        le lien lui-même (S4-3)."""
        return [path for path in self.labels.protected
                if any(is_within(path, root) for root in policy.writable)]

    def windows_protect(self, policy: Policy, plan: ShellPlan) -> list[Any]:
        """F10, puis F5 (ii) et F6 (b'') : Medium explicite sur chaque `.git` et
        dépôt « bare » trouvé sous les racines écrivables, handle tenu sur
        chacun et sur chaque dossier protégé présent sous elles. Rend les
        handles ; tout échec refuse la commande (rien n'est lancé)."""
        from . import sandbox_windows as win

        if any(is_within(plan.root.path, cut) for cut in policy.read_only_roots):
            raise ShellError(f"commande refusée dans {show(plan.root.path)} : {CUT_ROOT_REFUSAL}")
        held: list[Any] = []
        try:
            for scan in policy.scans.values():
                for path in [*scan.gits, *scan.bares]:
                    try:
                        if is_link(path):
                            # Jonction ou lien nommé `.git` : l'étiquette et le
                            # handle fermeraient le lien seul (SetNamedSecurityInfoW
                            # ne le suit pas, mesuré le 2026-12-14), pas la
                            # cible que git suit. Refus.
                            raise ShellError(f"commande refusée : {show(path)} est un lien ; "
                                             "un dépôt git sous une racine ne peut pas l'être ici")
                        is_dir = os.path.isdir(path)
                        self.labels.ensure_medium(path, inherit=is_dir)
                        held.append(win.hold(path))
                    except FileNotFoundError:
                        continue  # disparu entre le parcours et la pose : rien à tenir
            for path in self.protected_under(policy):
                # Avant chaque commande : un dossier protégé apparu ou retiré
                # depuis le démarrage hériterait sinon la Low de sa racine, ou
                # serait créé par la commande elle-même.
                self.labels.protect(path)
                held.append(win.hold(path))
        except ShellError:
            for handle in held:
                win.release(handle)
            raise
        except OSError as e:
            for handle in held:
                win.release(handle)
            raise ShellError(f"protection des dépôts git impossible ({e.strerror or e}) : commande non lancée") from None
        return held

    def _run_windows(self, plan: ShellPlan, policy: Policy, work: WorkDir) -> tuple[int | None, bool, _Stream, _Stream]:
        """Lance Git Bash en Low IL dans son Job ; rend (code, échéance, flux)."""
        from . import sandbox_windows as win

        assert self.bash is not None
        bash = self.windows_bash()
        stdout, stderr = _Stream(), _Stream()
        try:
            # La commande passe par l'environnement, jamais par la ligne de
            # commande : le runtime MSYS de Git Bash la redécoupe à sa façon
            # (apostrophes avalées, `{a,b}` et `*` développés, `\\` réduit
            # entre guillemets, mesuré) et l'exécuté différerait de l'approuvé.
            env = self.env(work, plan.network)
            env[WINDOWS_COMMAND_VAR] = plan.command
            proc = win.Proc(bash, [bash, "--noprofile", "--norc", "-c", WINDOWS_WRAPPER], plan.cwd, env)
        except win.LaunchFailed as e:
            # F9 : jamais de relance dégradée (sans Job ni en Medium).
            raise ShellError(f"lancement impossible, commande non lancée : {e}") from None
        readers = [
            threading.Thread(target=_drain, args=(proc.stdout, stdout), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()
        code: int | None = None
        try:
            code = proc.wait(plan.timeout_s)
        finally:
            # Le Job entier, à l'échéance comme à la fin ; les tubes se ferment
            # ensuite, quand plus aucun descendant ne les tient (piège Windows).
            proc.terminate()
            for reader in readers:
                reader.join(timeout=5)
            proc.close()
        if win.msys_blocked(code, bytes(stderr.head)):
            # Bash mort avant d'avoir rien exécuté : un refus qui dit la cause,
            # pas un code de sortie brut.
            raise ShellError(win.msys_blocked_message(
                self.private_git.failed if self.private_git is not None else None))
        return code, code is None, stdout, stderr


    def run(self, plan: ShellPlan, meta: CallMeta) -> ShellResult:
        if IS_WINDOWS and self.no_sandbox:
            self.windows_ready(plan)
        work = self.workdir(meta.conversation)
        checkpoint, repositories = None, []
        if plan.repository is not None:
            ref = self.checkpoints.snapshot(plan.repository, meta.conversation)
            from .checkpoints import Taken

            taken = Taken()
            taken.items.append({"git": plan.repository, "ref": ref})
            checkpoint, repositories = taken.token(), [show(plan.repository)]
        if IS_WINDOWS and self.no_sandbox:
            return self._run_windows_full(plan, meta, work, checkpoint, repositories)
        policy = self.policy(plan, work)
        try:
            return self._run_confined(plan, policy, work, checkpoint, repositories)
        finally:
            self.end_survivors(policy)  # no-op si déjà fait (lancement en échec)

    def _run_confined(self, plan: ShellPlan, policy: Policy, work: WorkDir, checkpoint: str | None,
                      repositories: list[str]) -> ShellResult:
        argv, linux = self.argv(plan, policy)
        notes: list[str] = [n[0].upper() + n[1:] for n in plan.narrowed]
        if policy.read_only_roots:
            notes.append(
                "Racine(s) où les dépôts git n'ont pas pu être tous cherchés (trop d'entrées, ou dossier "
                "illisible), en lecture seule pour cette commande : "
                + ", ".join(show(p) for p in policy.read_only_roots)
            )
        watcher = self.watcher
        if watcher is not None and not watcher.start():
            watcher = None
        started = time.monotonic()
        stdout, stderr = _Stream(), _Stream()
        timed_out = False
        try:
            proc = subprocess.Popen(
                argv,
                cwd=plan.cwd,
                env=self.env(work, plan.network),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=(linux.ruleset.fd,) if linux is not None else (),
            )
        except OSError as e:
            if linux is not None:
                linux.ruleset.close()
            raise ShellError(f"lancement impossible ({e.strerror or e})") from None
        if linux is not None:
            linux.ruleset.close()
        pgid = proc.pid
        collected = watcher.begin(pgid) if watcher is not None else None
        readers = [
            threading.Thread(target=_drain, args=(proc.stdout, stdout), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()
        try:
            proc.wait(timeout=plan.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Le groupe entier, à l'échéance comme à la fin normale. [choix]
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
            # Avant de joindre les lecteurs : un survivant qui garde le tube
            # les ferait attendre.
            notes += self.end_survivors(policy)
            for reader in readers:
                reader.join(timeout=5)
        elapsed = time.monotonic() - started
        if collected is not None and watcher is not None:
            collected = watcher.end(pgid)
        blocked_items: list[tuple[str, str]] = list(collected.denials) if collected is not None else []
        return self._finish(plan, policy, proc.returncode, timed_out, elapsed, stdout, stderr, blocked_items, notes,
                            checkpoint, repositories)

    def _run_windows_full(self, plan: ShellPlan, meta: CallMeta, work: WorkDir, checkpoint: str | None,
                          repositories: list[str]) -> ShellResult:
        from . import sandbox_windows as win

        policy = self.policy(plan, work)
        held = self.windows_protect(policy, plan)
        try:
            started = time.monotonic()
            code, timed_out, stdout, stderr = self._run_windows(plan, policy, work)
            elapsed = time.monotonic() - started
            return self._finish(plan, policy, code, timed_out, elapsed, stdout, stderr, [], [],
                                checkpoint, repositories)
        finally:
            for handle in held:
                win.release(handle)

    def _finish(self, plan, policy, returncode, timed_out, elapsed, stdout, stderr, blocked_items, notes,
                checkpoint, repositories) -> ShellResult:
        # E10 (Linux) et O1 : un dépôt créé par la commande porterait une
        # config et des hooks que le git de l'utilisateur exécuterait hors bac
        # à sable. Un `.git` (que Landlock ne sait pas empêcher) est supprimé ;
        # un dépôt « bare » (les deux systèmes) perd `HEAD` et `commondir` ; un
        # lien vers les dossiers de travail (où un dépôt peut se créer) est
        # retiré.
        created: list[str] = []
        links: list[str] = []
        moved: list[str] = []
        for path, kind, done in policy.moved:
            moved.append(show(path) + ("" if done else " (suppression impossible)"))
            blocked_items.append(("git-dir-created", show(path)))  # même genre pour MIAOU
        for path, kind, done in undo_appeared(policy.scans, self.work_root):
            shown = show(path) + ("" if done else " (suppression impossible)")
            (links if kind == "link" else created).append(shown)
            blocked_items.append(("git-dir-created" if kind != "link" else "link-to-workdir", show(path)))
        # Relevé de fin (S3-3) : ce que la commande a laissé dans son dossier
        # de travail, qu'un survivant pourrait déplacer après le parcours.
        self.note_work(policy.work)
        if created:
            notes.append(
                "Dépôt git créé par la commande, défait (aucun dépôt ne se crée par le shell ; "
                "git_init le crée) : " + ", ".join(created)
            )
        if moved:
            notes.append(
                "Dépôt git venu du dossier de travail sous une racine depuis la commande précédente, défait "
                "(un processus survivant l'y a déplacé) : " + ", ".join(moved)
            )
        if links:
            notes.append(
                "Lien vers le dossier de travail retiré des racines (un dépôt peut s'y trouver) : "
                + ", ".join(links)
            )
        return ShellResult(
            text=self._text(plan, returncode, timed_out, elapsed, stdout, stderr, blocked_items, notes),
            checkpoint=checkpoint,
            repositories=repositories,
            blocked=self._blocked(blocked_items),
            exit_code=None if timed_out else returncode,
        )

    @staticmethod
    def _blocked(items: list[tuple[str, str]]) -> dict[str, Any] | None:
        """E7 : absent quand rien n'est observé, jamais `count: 0`."""
        if not items:
            return None
        return {
            "count": len(items),
            "samples": [{"operation": op, "target": target} for op, target in items[:DENIAL_SAMPLES]],
        }

    def _text(self, plan, returncode, timed_out, elapsed, stdout, stderr, blocked, notes) -> str:
        if timed_out:
            head = f"Délai de {plan.timeout_s} s dépassé : groupe de processus tué ({elapsed:.1f} s)."
        else:
            head = f"Code de sortie {returncode} ({elapsed:.1f} s)."
        parts = [head, *notes]
        both = stdout.total and stderr.total
        cap = READ_CAP // 2 if both else READ_CAP
        cut = False
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            rendered = _render(name, stream, cap)
            if rendered:
                parts.append(rendered)
                cut = cut or rendered.startswith(f"[{name},")
        if not stdout.total and not stderr.total:
            parts.append("(aucune sortie)")
        if cut:
            parts.append(
                "Sortie coupée : pour la lire en entier, rediriger la commande vers un fichier "
                "d'une racine, puis le lire avec read."
            )
        blocked = [item for item in blocked if item[0] not in ("git-dir-created", "link-to-workdir")]  # dits par leur note
        if blocked:
            shown = "; ".join(f"{op} {target}" for op, target in blocked[:DENIAL_SAMPLES])
            more = f" ; et {len(blocked) - DENIAL_SAMPLES} autre(s)" if len(blocked) > DENIAL_SAMPLES else ""
            parts.append(f"{len(blocked)} accès refusé(s) par le bac à sable : {shown}{more}")
        return "\n".join(parts)

    # -- ménage -----------------------------------------------------------------

    def prune(self, now: float | None = None) -> int:
        """Dossiers de travail plus vieux que `checkpoint_days` (§ 6)."""
        import shutil

        base = os.path.join(self.state_dir, "work")
        now = time.time() if now is None else now
        horizon = now - self.config.checkpoint_days * 86400
        removed = 0
        try:
            names = os.listdir(base)
        except OSError:
            return 0
        for name in names:
            path = os.path.join(base, name)
            try:
                if os.path.isdir(path) and not os.path.islink(path) and os.stat(path).st_mtime < horizon:
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed

    def stop(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
