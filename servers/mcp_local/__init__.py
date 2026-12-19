#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp>=2.2,<3", "uvicorn", "starlette", "truststore", "pyyaml"]
# ///
"""
Serveur MCP `local` (lot AY) : fichiers et dépôts git de l'ordinateur de
l'utilisateur, dans des dossiers choisis (racines), et nulle part ailleurs.

AY-1 : lecture. Outils `fs` (list, glob, grep, read) et `git` (git_status,
git_diff, git_log, git_show, git_blame).
AY-2 : écritures `fs` (write, edit, move, delete), sous le mode de la
conversation (`modes.py`, `_meta["miaou/local"]` de `tools/call`), approuvées
par élicitation à usage unique (`approval.py`), précédées d'un instantané
(`checkpoints.py`).
AY-3 : outil `bash` (`shell.py`), confiné par Seatbelt (`sandbox_macos.py`) ou
Landlock + seccomp (`sandbox_linux.py`, `confine.py`) ; commit à hooks confiné.
AY-4 : `bash` sous Windows, sans bac à sable : Git Bash en intégrité basse dans
un Job Object, racines étiquetées Low, `.git` étiquetés Medium et tenus pendant
la commande (`sandbox_windows.py`) ; chaque commande approuvée hors
`unrestricted`, aucune en `read-only`.

Config (bloc `config` de l'entrée inprocess, cf. config.defaults.jsonc et
docs/servers.md) : `roots` (liste de {path, ceiling}), `families` (fs, git,
shell), `dangerous_modes`, `deny`, `git_path`, `checkpoint_days`, `shell_path`,
`read_paths`. Sans racine, l'init échoue
(`LocalConfigError`) et le proxy retire l'upstream.

Garde de chemins (`paths.PathGuard`) : chaque chemin reçu est résolu
(`realpath`) puis jugé — dans une racine, hors des interdits (dossier du
proxy, magasins d'identifiants, intérieur de `.git` pour `fs`, `deny`).

Variables d'environnement : MIAOU_LOCAL_READ_CAP (caractères, 20000),
MIAOU_LOCAL_LIST_CAP (entrées, 500), MIAOU_LOCAL_GREP_CAP (correspondances,
200) ; en lancement autonome, MIAOU_LOCAL_ROOTS (chemins séparés par
os.pathsep, plafond `ask`).

Lancement autonome (package) :
    MIAOU_LOCAL_ROOTS=~/dev/projet uv run --directory servers python -m mcp_local   # HTTP 127.0.0.1:8773
"""

import asyncio
import hashlib
import json
import os
import sys
import weakref
from pathlib import Path
from typing import Annotated, Any

from mcp import types
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, ElicitationResult
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from pydantic import BaseModel, ConfigDict, Field

from mcp_base import MiaouMCPBase, server_log

from . import approval as _approval
from .approval import ApproveCommand, ApproveOnce, ApproveOrGrant, Gate, MetaElicit, Nonces, question_meta
from .checkpoints import CheckpointError, Checkpoints, decode_token
from .config import PROXY_DIR, LocalConfig, LocalConfigError, find_git, parse_config
from .fsops import GREP_CAP, LIST_CAP, READ_CAP, FsError, fs_glob, fs_grep, fs_list, fs_read
from .fswrite import Plan, message, plan_delete, plan_edit, plan_move, plan_write
from .gitops import MAX_LOG, GitTools
from .gitrun import GitFailed
from .gitwrite import GitPlan, GitWriter
from .gitwrite import message as git_message
from .modes import ABSENT_REFUSAL, ASK, FS, GIT, REFUSE, REMOTE, FREE, SHELL, CallMeta, META_KEY, applied_modes, decide, effective, max_mode, network_open, parse_meta
from .paths import PathRefused, realpath, realpath_or_name, show
from .sandbox import DEFAULT_TIMEOUT_S, MAX_TIMEOUT_S, Availability, detect, find_bash
from .shell import Shell, ShellError, ShellPlan
from .shell import message as shell_message

_SKILLS_DIR = Path(__file__).resolve().parent / "skills"

__all__ = ["LocalConfigError", "LocalServer", "build", "miaou_local_restore", "miaou_local_status"]


# Phrase du shell dans les instructions (§ 10) [à mesurer].
_SHELL_SENTENCE = (
    "L'outil bash lance une commande dans un bac à sable réglé par l'utilisateur : en général, écriture "
    "limitée aux racines et réseau coupé ; jamais de dépôt .git modifiable (les outils git_* les "
    "écrivent) ni de magasin d'identifiants lisible. "
)
# Variante sans bac à sable (Windows, AY-4, F8). Rien n'y dit que les
# identifiants sont lisibles : l'énoncer n'aide aucune tâche légitime. [choix]
_SHELL_SENTENCE_WINDOWS = (
    "L'outil bash lance une commande Git Bash, approuvée par l'utilisateur selon le réglage de la "
    "conversation : écriture limitée aux racines, aux dossiers de travail et aux dossiers que Windows "
    "laisse en intégrité basse ; jamais de dépôt .git modifiable (les outils git_* "
    "les écrivent) ; réseau ouvert. "
)

# Description de `bash` sans bac à sable (Windows, F8) : la proposition sur le
# bac à sable de la docstring remplacée, la suite inchangée.
_BASH_DOC_WINDOWS = (
    "Lance une commande Git Bash (Windows), approuvée par l'utilisateur selon le réglage de la "
    "conversation : écriture dans les racines, dans un dossier de travail propre à la conversation "
    "(HOME, TMP, caches) — et ceux des autres conversations —, et dans les dossiers que Windows laisse "
    "en intégrité basse (LocalLow, %TEMP%\\Low) seulement ; aucun dépôt git modifiable ni créé (écritures git : outils git_*) ; "
    "réseau ouvert. `/c/…` et `C:/…` désignent le même fichier."
)
_BASH_DOC_COMMON = (
    " stdin fermé ; à l'échéance comme à la fin, la commande et les processus de son groupe sont tués. "
    "Rend le code de sortie, puis stdout et stderr chacun à part ; une sortie longue est déjà coupée au "
    "milieu (début et fin gardés). Écrire la commande seule : pas de `| tail`, `| head`, `2>&1`, "
    "`>/dev/null` ni `echo $?`."
)


def _instructions(config: LocalConfig, shell: bool = False, windows: bool = False) -> str:
    roots = "\n".join(f"- {show(r.path)} (plafond : {r.ceiling})" for r in config.roots)
    relative = (
        "Un chemin relatif l'est à cette racine unique."
        if len(config.roots) == 1
        else "Toujours des chemins absolus : il y a plusieurs racines."
    )
    return (
        "Les outils `local` lisent et modifient les fichiers et les dépôts git de l'ordinateur de "
        "l'utilisateur, dans les dossiers suivants (racines) et nulle part ailleurs :\n"
        # Ligne blanche après la liste : sans elle, en markdown, le paragraphe
        # suivant est une continuation paresseuse de la dernière puce (rendu en
        # retrait sous elle dans MIAOU, relevé le 2026-12-12).
        f"{roots}\n\n"
        f"Les chemins rendus sont absolus. {relative} "
        "Les fichiers joints à la conversation ou à un Espace ne sont pas sur ce "
        "disque : les outils `local` ne les voient pas. "
        "Quand l'utilisateur parle de son projet, de son dépôt, de son code, ou d'un "
        "fichier qu'il nomme sans l'avoir joint, c'est avec les outils `local` qu'il faut le "
        "chercher : la bibliothèque de fichiers de l'Espace n'en contient pas une copie.\n"
        "Une écriture peut attendre l'approbation de l'utilisateur. "
        "Un refus (hors des racines, interdit, lecture seule, refus de l'utilisateur) n'est pas à contourner. "
        f"{(_SHELL_SENTENCE_WINDOWS if windows else _SHELL_SENTENCE) if shell else ''}"
        "Avant d'utiliser un outil `local`, lire sa skill MCP « local », par son URI."
    )


# Tête de chaque description d'outil : sans elle, rien dans « Contenu d'un fichier
# texte » ne dit DE QUOI parle l'outil. Mesuré le 2026-12-11 (gpt-oss-120b dans
# MIAOU, skill pas encore approuvée) : 4 fois sur 4 il se tourne vers ces outils
# et demande l'approbation, contre 2 sur 4 sans, où il concluait à l'absence du
# fichier après la bibliothèque de l'Espace. Jamais « serveur local » ici : gpt-oss
# en a tiré un faux nom de serveur (`server: "local"` au lieu de la carte).
TOOL_PREFIX = "Sur l'ordinateur de l'utilisateur (ses projets, ses dépôts), dans les racines : "


_Page = Annotated[
    int | None,
    Field(description="Ligne de la sortie où reprendre, quand la notice le demande."),
]


def _append(mcp: MCPServer, name: str, text: str) -> None:
    """Complète la description d'un outil déjà enregistré (plafonds interpolés)."""
    tool = mcp._tool_manager._tools[name]
    tool.description = (tool.description or "").rstrip() + text


def _refuse(e: Exception) -> ToolError:
    return ToolError(str(e))


def state_dir() -> str:
    """Copies hors dépôt et liste des dépôts instantanés : sous le `state/`
    du clone (l'inprocess ne connaît pas celui du proxy) ; surchargeable par
    MIAOU_LOCAL_STATE_DIR (tests). [choix]"""
    return os.environ.get("MIAOU_LOCAL_STATE_DIR") or os.path.join(PROXY_DIR, "state", "local")


def remove_orphan_labels(ops: Any = None, background: bool = True, windows: bool | None = None) -> Any:
    """Relecture S4-9 : aucune entrée `local` n'a démarré (désactivée, ou
    retirée de la config) mais l'inventaire `labels.json` d'un démarrage
    précédent existe : tout ce qu'il dit posé par nous est retiré (racines,
    Medium, dossier de travail), comme pour une famille `shell` coupée. Appelé
    par le proxy (`local_ext.release_orphan_labels`) ; sans effet hors Windows
    ou sans inventaire. Rend le `LabelBook` (tests), ou None."""
    if not (sys.platform == "win32" if windows is None else windows):
        return None
    path = os.path.join(state_dir(), "labels.json")
    if not os.path.exists(path):
        return None
    from .paths import is_within
    from .sandbox_windows import INVENTORY_BUSY, LabelBook, hold_inventory

    hold = hold_inventory(path)
    if hold is None:
        # Seconde relecture, n° 12 : un proxy en service tient l'inventaire ;
        # ses étiquettes ne sont pas orphelines. [choix, rien retiré]
        server_log(f"miaou-local : étiquettes non retirées : {INVENTORY_BUSY}", "WARNING")
        return None
    book = LabelBook(path, [], windows_protected(os.path.expanduser("~"), os.environ),
                     realpath(os.path.join(state_dir(), "work")), is_within, ops=ops,
                     log=lambda msg: server_log(f"miaou-local : {msg}"),
                     hold=hold, release_when_done=True)
    book.start(background=background)
    return book


def windows_protected(home: str, env: Any) -> list[str]:
    """Dossiers qui ne doivent pas hériter la Low d'une racine (F5) : clone du
    proxy, `%APPDATA%`, `%LOCALAPPDATA%`, `~/.ssh`, `~/.gnupg`, état du
    serveur. Pur (hors `state_dir`).

    `.ssh` et `.gnupg` par leur NOM et par leur CIBLE (relecture S4-3, comme
    `closed_paths` sous macOS/Linux) : `~/.ssh` lien vers un dossier de
    dotfiles hors racine n'était jugé que par sa cible, et le lien lui-même,
    sous une racine, restait remplaçable. L'état du serveur (`labels.json`
    compris) peut être déplacé hors du clone par MIAOU_LOCAL_STATE_DIR, et sous
    une racine : une commande réécrirait sinon l'inventaire, dont le démarrage
    suivant retire les étiquettes. Le dossier de travail, posé Low après,
    l'emporte.

    Cible illisible (WinError 448 en session SSH, `realpath_or_name`) : le
    NOM seul est gardé ; le serveur ne démarrait plus."""
    home = realpath(home)
    out = [realpath(PROXY_DIR)]
    out += [realpath(env[k]) for k in ("APPDATA", "LOCALAPPDATA") if env.get(k)]
    for name in (".ssh", ".gnupg"):
        path = os.path.join(home, name)
        out += [path, realpath_or_name(path) or path]
    out.append(realpath(state_dir()))
    return list(dict.fromkeys(out))


def call_meta(ctx: Any) -> CallMeta:
    """`_meta["miaou/local"]` de la requête `tools/call` en cours (C1, C5).
    Sans mode transmis : refus AVANT tout calcul (relecture A2), pour chaque
    outil soumis au mode — `LocalServer._preflight`, en tête de chaque
    `gate_*` ; les lectures ne l'appellent pas."""
    try:
        meta = ctx.request_context.meta
    except Exception:  # hors requête : aucun mode transmis
        meta = None
    parsed = parse_meta(meta)
    if parsed.absent:
        raise ToolError(ABSENT_REFUSAL)
    return parsed


# Relecture A8.
LEGACY_ASK_REFUSED = (
    "Refusé : ce geste demande l'approbation de l'utilisateur, que le serveur `local` ne pose "
    "qu'à MIAOU (protocole MCP 2026-07-28). Rien n'a été modifié."
)
CHANGED_SINCE_QUESTION = (
    "Rien n'a été fait : le geste a changé entre la question et son exécution (fichier, index ou "
    "branche modifiés entre-temps). Relancer l'appel pour une nouvelle question."
)

# Refus de l'humain (C4) : l'appel est avorté, le modèle lit ce texte.
REFUSED_BY_USER = "Refusé par l'utilisateur : rien n'a été modifié."
CANCELLED_BY_USER = "Approbation annulée par l'utilisateur : rien n'a été modifié."


def check_approval(outcome: Any) -> str:
    """Issue du résolveur → mode d'exécution (« libre » ou décision) ; lève
    le refus de l'humain."""
    if isinstance(outcome, AcceptedElicitation):
        data = outcome.data
        if isinstance(data, Gate):
            return "free"
        decision = getattr(data, "decision", None)
        if decision in ("once", "conversation"):
            return decision
        raise ToolError(REFUSED_BY_USER)
    if isinstance(outcome, CancelledElicitation):
        raise ToolError(CANCELLED_BY_USER)
    raise ToolError(REFUSED_BY_USER)


_WRITE_NOTE = (
    " Selon le réglage de la conversation, l'écriture peut attendre l'approbation de "
    "l'utilisateur. Rend l'empreinte sha256 du fichier écrit, à reprendre comme "
    "expected_sha256 d'une écriture suivante."
)


# Un remplacement de la liste `edits` de l'outil edit. Sans docstring : Pydantic
# la publierait en description du schéma, bruit renvoyé au modèle à chaque requête.
class EditEntry(BaseModel):

    model_config = ConfigDict(extra="forbid")
    old: str = Field(description="Passage exact du fichier tel que lu, sans les numéros de ligne de read ; doit y apparaître une seule fois.")
    new: str = Field(description="Texte qui le remplace.")


def _inline_defs(schema: dict) -> None:
    """Remplace les `$ref` vers `#/$defs/…` par leur sous-schéma et retire
    `$defs` : un schéma d'outil à références est mal suivi par une partie des
    modèles, et MIAOU le rend tel quel. Défs non récursives seulement."""
    defs = schema.pop("$defs", None) or {}

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = json.loads(json.dumps(defs[ref.rsplit("/", 1)[1]]))
                rest = {k: v for k, v in node.items() if k != "$ref"}
                node.clear()
                node.update(walk(target))
                node.update(rest)
                return node
            for k, v in node.items():
                node[k] = walk(v)
        elif isinstance(node, list):
            return [walk(x) for x in node]
        return node

    walk(schema)


_LOOPBACK_PEERS = ("127.0.0.1", "::1")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


def standalone_client_allowed(scope: dict) -> bool:
    """Lancement autonome (sans proxy, lot AY, B3) : pair TCP loopback,
    `Host` loopback, et AUCUN `Origin` — ce serveur ne sert aucune page, donc
    toute requête de navigateur (qui pose `Origin` sur un POST, `file://`
    compris) vient d'une page étrangère. Un processus local passe : il a déjà
    les droits de l'utilisateur. Même règle que `origin_guard.local_client`
    du proxy, moins le cas de MIAOU servi sous `/app/`."""
    client = scope.get("client")
    if not client or client[0] not in _LOOPBACK_PEERS:
        return False
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    if "origin" in headers:
        return False
    name, sep, port = headers.get("host", "").strip().lower().rpartition(":")
    return bool(sep) and name in _LOOPBACK_HOSTS and port.isdigit()


# Relecture A1 (2026-12-14) : sans le proxy, pas d'appairage. Le port du
# serveur n'est fermé aux commandes confinées que sous macOS (Seatbelt) ;
# Landlock ne ferme pas un port isolé quand le réseau est ouvert, et Windows
# n'a pas de bac à sable : une commande s'enverrait `bash` en `unrestricted`.
# Lancé seul en HTTP, `local` ne fait donc que lire. [décidé]
STANDALONE_READ_ONLY = (
    "Refusé : le serveur local lancé seul ne fait que lire (pas d'appairage hors du proxy) ; "
    "écritures, git en écriture et commandes passent par le proxy, depuis MIAOU (/app/)."
)


class _StandaloneGuard:
    """Middleware ASGI de `standalone_client_allowed` : 403 avant tout le reste."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not standalone_client_allowed(scope):
            body = (
                "Serveur local : seul un programme de cette machine peut l'appeler, "
                "pas une page web ; depuis MIAOU, passer par le proxy (/app/)."
            ).encode()
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


class LocalServer(MiaouMCPBase):
    def _make_app(self):
        """Lancement autonome : la garde B3 devant l'app de la base (CORS
        compris), et lecture seule (`STANDALONE_READ_ONLY`). Le proxy, lui,
        n'appelle pas `_make_app` (inprocess)."""
        self.standalone = True
        return _StandaloneGuard(super()._make_app())

    def run_http(self, host: str = "127.0.0.1", port: int | None = None) -> None:
        self.close_port(self.default_port if port is None else port)
        super().run_http(host, port)

    def close_port(self, port: int) -> None:
        """Ferme `port` aux commandes confinées (relecture A1) : le proxy, ou
        ce serveur lancé seul, ne doit pas être joignable d'une commande à
        réseau ouvert."""
        for shell in {id(s): s for s in (self.runner, self.shell) if s is not None}.values():
            if port not in shell.closed_ports:
                shell.closed_ports.append(port)

    def __init__(self, config: dict | None = None) -> None:
        # Lancé seul en HTTP (`_make_app`) : aucune écriture ni commande.
        self.standalone = False
        self.local = parse_config(config)
        # Bac à sable du système (E8), détecté même sans shell : un commit à
        # hooks y tourne confiné (E12).
        self.sandbox: Availability = detect()
        self.bash: str | None = None
        self.shell_off_reason: str | None = None
        if self.local.families["shell"]:
            self.bash = find_bash(self.local.shell_path)
            if not self.sandbox.shell_possible:
                self.shell_off_reason = f"bac à sable indisponible : {self.sandbox.reason}"
            elif self.bash is None:
                self.shell_off_reason = f"bash introuvable ({self.local.shell_path or 'emplacements usuels'})"
        shell_on = self.local.families["shell"] and self.shell_off_reason is None
        super().__init__(
            "miaou-local",
            default_port=8773,
            config=config,
            instructions=_instructions(self.local, shell_on, windows=self.sandbox.fallback is not None),
            skills_dir=_SKILLS_DIR,
        )
        self.guard = self.local.guard
        self.git = find_git(self.local.git_path, self.local.roots) if (self.local.families["git"] or self.local.families["fs"]) else None
        self.git_enabled = self.local.families["git"] and self.git is not None
        if self.local.families["git"] and self.git is None:
            where = self.local.git_path or "PATH"
            server_log(f"miaou-local : git introuvable ({where}), famille git désactivée", "WARNING")
            if not self.local.families["fs"] and not shell_on:
                raise LocalConfigError(f"git introuvable ({where}) et famille fs désactivée : aucun outil")
        if self.shell_off_reason is not None:
            # Pas d'outil sans config fonctionnelle (E8) : la famille tombe,
            # les autres restent ; seule, elle fait échouer l'init. [choix]
            server_log(f"miaou-local : famille shell désactivée : {self.shell_off_reason}", "WARNING")
            if not self.local.families["fs"] and not self.git_enabled:
                raise LocalConfigError(f"famille shell : {self.shell_off_reason} ; aucune autre famille active")
        if self.local.families["fs"]:
            self._register_fs()
        self.checkpoints = Checkpoints(self.guard, self.git, state_dir(), self.local.checkpoint_days)
        # Lanceur confiné : l'outil bash, et un commit à hooks (E12), là où
        # le bac à sable existe.
        self.runner: Shell | None = None
        if self.sandbox.available:
            self.runner = Shell(self.local, self.guard, self.sandbox, self.bash, self.checkpoints, state_dir())
        self.nonces = Nonces()
        # Empreinte du geste approuvé, du résolveur au corps (relecture A8).
        self._approved: dict[int, tuple[str, Any]] = {}
        _approval.install()
        if self.local.families["fs"]:
            self._register_fs_write()
        if self.git_enabled:
            self.gittools = GitTools(self.guard, self.git)  # type: ignore[arg-type]
            self._register_git()
        self.shell: Shell | None = None
        if shell_on:
            # Sans bac à sable (Windows), un lanceur à part : `runner` reste None,
            # et un commit à hooks garde B2 (question hors `unrestricted`, non
            # confiné, § 7 d'AY-4).
            self.shell = self.runner or Shell(self.local, self.guard, self.sandbox, self.bash, self.checkpoints,
                                              state_dir())
            self._register_shell()
        self.labels = self._windows_labels(shell_on)
        if self.shell is not None:
            self.shell.labels = self.labels
            self.shell.private_git = self._windows_private_git()
        self.finalize_tools(requires_skill="local")
        for tool in self.mcp._tool_manager._tools.values():
            tool.description = TOOL_PREFIX + (tool.description or "")
        _INSTANCES[self.mcp] = self

    def _windows_labels(self, shell_on: bool) -> Any:
        """Étiquettes Low des racines (AY-4, F5) : inventaire, poses et retraits
        en tâche de fond. Sous Windows seulement ; aussi famille coupée, pour
        retirer ce qu'un démarrage précédent a posé."""
        if self.sandbox.fallback is None or sys.platform != "win32":
            return None
        from .sandbox_windows import INVENTORY_BUSY, LabelBook, hold_inventory
        from .paths import is_within

        path = os.path.join(state_dir(), "labels.json")
        if not shell_on and not os.path.exists(path):
            return None
        hold = hold_inventory(path)
        if hold is None:
            # Seconde relecture, n° 12 : ni pose ni retrait sur l'inventaire
            # d'un autre proxy ; sans étiquettes gérées, toute commande est
            # refusée (`windows_ready`), avec ce motif. [choix, échoue fermé]
            server_log(f"miaou-local : étiquettes non gérées : {INVENTORY_BUSY}", "WARNING")
            if self.shell is not None:
                self.shell.labels_refusal = INVENTORY_BUSY
            return None
        targets = [r.path for r in self.local.roots
                   if shell_on and max_mode(r.ceiling, self.local.dangerous_modes) != "read-only"]
        protected = windows_protected(os.path.expanduser("~"), os.environ)
        work = self.shell.work_root if self.shell is not None else realpath(os.path.join(state_dir(), "work"))
        book = LabelBook(path, targets, protected, work, is_within,
                         log=lambda msg: server_log(f"miaou-local : {msg}"), hold=hold)
        book.start()
        return book

    def _windows_private_git(self) -> Any:
        """Copie privée de Git (Git Bash en Low IL malgré un Git Bash ordinaire
        ouvert), faite en tâche de fond. Sous Windows seulement, famille
        `shell` active et Git Bash trouvé. Sous `%LOCALAPPDATA%\\miaou-local\\git-low`
        et non dans l'état du clone : environ 400 Mo, partagés par les clones et
        les suites de tests du compte ; surchargeable par
        MIAOU_LOCAL_GIT_COPY_DIR. Lisible des commandes (Low lit le Medium), pas
        écrivable. [choix]"""
        if self.labels is None or not self.bash or sys.platform != "win32":
            return None
        from .sandbox_windows import PrivateGit

        base = os.environ.get("MIAOU_LOCAL_GIT_COPY_DIR") or os.path.join(
            os.environ.get("LOCALAPPDATA") or state_dir(), "miaou-local", "git-low")
        copy = PrivateGit(self.bash, base,
                          log=lambda msg: server_log(f"miaou-local : {msg}"))
        copy.start()
        return copy

    # -- fs -----------------------------------------------------------------

    def _register_fs(self) -> None:
        guard, git = self.guard, self.git

        async def run(fn, *args):
            try:
                return await asyncio.to_thread(fn, *args)
            except (PathRefused, FsError) as e:
                raise _refuse(e) from None
            except OSError as e:
                raise ToolError(f"accès disque en échec : {e.strerror or e}") from None

        @self.mcp.tool(name="list")
        async def list_(
            path: str,
            depth: Annotated[int, Field(description="1 à 5 ; borné en silence.")] = 1,
            include_ignored: bool = False,
        ) -> str:
            """Contenu d'un dossier : une ligne par entrée (type f/d/l, date de
            modification, taille, chemin absolu), dossiers d'abord. Dans un dépôt
            git, les fichiers ignorés par .gitignore n'apparaissent pas, sauf avec
            include_ignored ; .git n'apparaît jamais."""
            return await run(fs_list, guard, git, path, depth, include_ignored)


        @self.mcp.tool()
        async def glob(
            pattern: Annotated[
                str,
                Field(description="Motif relatif : sans « / » il vise le nom du fichier à toute profondeur (*.py) ; avec, le chemin relatif à path (src/**/*.ts)."),
            ],
            path: Annotated[str | None, Field(description="Dossier de départ ; absent : toutes les racines.")] = None,
            include_ignored: bool = False,
        ) -> str:
            """Fichiers dont le chemin correspond au motif (**, *, ?, […]), en
            chemins absolus, le plus récemment modifié d'abord."""
            return await run(fs_glob, guard, git, pattern, path, include_ignored)

        @self.mcp.tool()
        async def grep(
            pattern: Annotated[str, Field(description="Expression régulière Python (re), ou texte littéral avec fixed.")],
            path: Annotated[str | None, Field(description="Dossier ou fichier ; absent : toutes les racines.")] = None,
            glob: Annotated[str | None, Field(description="Filtre sur les fichiers, même règle que l'outil glob.")] = None,
            fixed: bool = False,
            ignore_case: bool = False,
            context: Annotated[int, Field(description="Lignes de contexte autour de chaque correspondance, 0 à 5 ; borné en silence.")] = 0,
            include_ignored: bool = False,
        ) -> str:
            """Cherche dans le contenu des fichiers texte ; une ligne par
            correspondance, « chemin:ligne:texte » (contexte en « chemin-ligne-texte »).
            Fichiers binaires et de plus de 2 Mio ignorés, et comptés."""
            return await run(fs_grep, guard, git, pattern, path, glob, fixed, ignore_case, context, include_ignored)


        async def read(
            path: str,
            line_start: int | None = None,
            line_end: int | None = None,
        ) -> types.CallToolResult:
            result = await run(fs_read, guard, path, line_start, line_end)
            content: list[Any] = [types.TextContent(type="text", text=result.text)]
            if result.image is not None:
                data, fmt = result.image
                content.append(Image(data=data, format=fmt).to_image_content())
            return types.CallToolResult(content=content)

        read.__doc__ = f"""Contenu d'un fichier texte, chaque ligne précédée de son numéro et
        d'une tabulation (« 12\\t… », numéro qui ne fait pas partie du fichier).
        En-tête : chemin, taille, nombre de lignes, empreinte sha256 du fichier
        entier. Réponse plafonnée à {READ_CAP} caractères : line_start/line_end
        déplacent la fenêtre, ils ne lèvent pas le plafond ; la notice dit où
        reprendre. Une image png, jpeg, gif ou webp de 2 Mio au plus est rendue
        en image ; tout autre fichier binaire est refusé."""
        self.mcp.tool(name="read")(read)
        _append(self.mcp, "list", f" Plafond : {LIST_CAP} entrées, avec le nombre d'entrées omises.")
        _append(self.mcp, "glob", f" Plafond : {LIST_CAP} fichiers.")
        _append(self.mcp, "grep", f" Plafond : {GREP_CAP} correspondances et {READ_CAP} caractères.")

    # -- fs : écritures (AY-2) -------------------------------------------------

    def _preflight(self, ctx: Any) -> None:
        """Refus qui ne dépendent pas du geste, levés par chaque `gate_*` AVANT
        le calcul du plan (seconde relecture, n° 21 : le plan lit le disque,
        lance `git diff`/`write-tree` ; un appel sans mode n'en mérite aucun)."""
        if self.standalone:
            raise ToolError(STANDALONE_READ_ONLY)
        call_meta(ctx)

    async def _gate(self, ctx: Any, tool: str, family: str, plan: Any, schema: type) -> Any:
        """Résolveur commun : refus, geste libre, ou question (usage unique)."""
        if self.standalone:
            raise ToolError(STANDALONE_READ_ONLY)
        meta = call_meta(ctx)
        granted = isinstance(plan, ShellPlan) and self.shell is not None and self.shell.granted(
            meta, plan.command, plan.cwd, plan.network)
        verdict = decide(
            meta, tool, family, [(show(r.path), r.ceiling) for r in plan.roots], self.local.dangerous_modes,
            granted_command=granted, no_sandbox=self.shell is not None and self.shell.no_sandbox,
        )
        if verdict.action == REFUSE:
            raise ToolError(verdict.reason or "Refusé.")
        if isinstance(plan, ShellPlan) and plan.ask_reason:
            # Windows (A3) : une autre racine étiquetée a un plafond plus bas.
            if verdict.action == FREE:
                verdict = type(verdict)(ASK, verdict.mode)
            # Un accord « toujours » n'y changerait rien (la question revient
            # tant que la raison tient) : pas offert (seconde relecture, n° 9).
            schema = ApproveOnce
        if getattr(plan, "hooks", None) and self.runner is None and verdict.action == FREE and verdict.mode != "unrestricted":
            # Un hook tourne NON confiné avant AY-3, et son code (husky,
            # pre-commit, lint-staged) ou sa config peut vivre dans l'arbre
            # de travail, que le modèle écrit : ni `sandboxed` (qui suppose un
            # bac à sable) ni un accord « toujours » ne le libèrent. Seul
            # « tout accepter » le fait, non confiné par définition (AY-g).
            # [B2, validé le 2026-12-11]
            verdict = type(verdict)(ASK, verdict.mode)
        if getattr(plan, "hooks", None) and self.runner is None:
            # B2 reste tel quel là où il n'y a pas de bac à sable (Windows,
            # E8) ; ailleurs le commit tourne confiné (E12) et redevient
            # libre en `sandboxed` et sous accord « toujours ».
            schema = ApproveOnce  # pas d'accord « toujours » offert
        if verdict.action == FREE:
            return Gate(mode=verdict.mode)
        if not _approval.uses_input_required(ctx):
            # Relecture A8 : en legacy, la question est une requête en cours
            # d'appel et le corps de l'outil recalcule son geste après la
            # réponse — exécuté ≠ approuvé (un commit fait pendant l'attente
            # partait avec le push). `local` ne sert que MIAOU (2026-07-28).
            raise ToolError(LEGACY_ASK_REFUSED)
        render = git_message if isinstance(plan, GitPlan) else shell_message if isinstance(plan, ShellPlan) else message
        if getattr(ctx, "input_responses", None):
            # Round qui répond : ce que l'humain a vu, à retrouver à
            # l'identique dans le corps de l'outil (`_check_approved`).
            self._remember_approved(ctx, self._fingerprint(plan, render))
        # Carte d'approbation de MIAOU (B1) : le `_meta` de la question, que le
        # fil 2026-07-28 retire, est remonté par le proxy dans celui de
        # l'`InputRequiredResult`, rangé sous la clé de la question.
        # Déterministe : elle entre dans l'empreinte de la question.
        card = {
            **plan.meta(),
            **(plan.card if isinstance(plan, GitPlan) else plan.card()),
            "mode": verdict.mode,
            "choices": list(schema.model_fields["decision"].annotation.__args__),
        }

        def build(nonce: str) -> MetaElicit:
            # Le `_meta` (nonce et carte) n'atteint pas le fil en 2026-07-28
            # (le schéma de l'élicitation embarquée n'en a pas) : le proxy le
            # remonte dans celui du résultat (`lift_question_meta`). Il entre
            # dans l'empreinte de la question, calculée côté serveur, ce qui
            # suffit à l'usage unique.
            return MetaElicit(render(plan), schema, question_meta(nonce, **card))

        return self.nonces.question(ctx, build)

    @staticmethod
    def _fingerprint(plan: Any, render: Any = None) -> str:
        """Empreinte de ce que montre la question : son message et sa carte."""
        if render is None:
            render = git_message if isinstance(plan, GitPlan) else shell_message if isinstance(plan, ShellPlan) else message
        card = {**plan.meta(), **(plan.card if isinstance(plan, GitPlan) else plan.card())}
        blob = json.dumps({"message": render(plan), "card": card}, sort_keys=True, default=str, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8", "surrogatepass")).hexdigest()

    def _remember_approved(self, ctx: Any, digest: str) -> None:
        # Même objet `Context` pour les résolveurs et le corps d'un appel
        # (SDK, `Tool.run`) ; il n'est ni hachable ni à référence faible :
        # clef `id`, objet retenu pour que l'`id` ne resserve pas.
        self._approved[id(ctx)] = (digest, ctx)
        while len(self._approved) > 256:
            self._approved.pop(next(iter(self._approved)))

    def _check_approved(self, ctx: Any, approval: Any, plan: Any) -> None:
        """Relecture A8 : le corps recalcule son geste ; approuvé, il doit être
        celui que la question a montré, sinon rien n'est fait."""
        decision = check_approval(approval)
        entry = self._approved.pop(id(ctx), None)
        if decision == "free":
            return
        if entry is None or entry[0] != self._fingerprint(plan):
            raise ToolError(CHANGED_SINCE_QUESTION)

    async def _plan(self, fn, *args) -> Plan:
        try:
            # git : diff calculé hors du processus, borné (relecture S2-9).
            return await asyncio.to_thread(fn, self.guard, *args, git=self.git)
        except (PathRefused, FsError) as e:
            raise _refuse(e) from None
        except OSError as e:
            raise ToolError(f"accès disque en échec : {e.strerror or e}") from None

    def _ran_under(self, plan: Any, meta: CallMeta) -> str:
        """Mode effectif sous lequel le geste a tourné (mode de la conversation
        borné par le plafond des racines touchées et `dangerous_modes`), rendu
        dans le `_meta` du résultat : MIAOU marque « tout accepté » sur ce mode,
        pas sur celui qu'il a envoyé, qu'un plafond a pu abaisser."""
        return effective(meta, [(show(r.path), r.ceiling) for r in plan.roots], self.local.dangerous_modes)[0]

    async def _apply(self, plan: Plan, meta: CallMeta) -> types.CallToolResult:
        def work() -> tuple[str, str | None, list[str]]:
            taken = self.checkpoints.take(plan.paths, meta.conversation)
            repos = [show(item["git"]) for item in taken.items if "git" in item]
            return plan.apply(), taken.token(), repos

        try:
            summary, token, repositories = await asyncio.to_thread(work)
        except (PathRefused, FsError) as e:
            raise _refuse(e) from None
        except CheckpointError as e:
            raise ToolError(f"rien n'a été modifié : {e}") from None
        except OSError as e:
            raise ToolError(f"accès disque en échec : {e.strerror or e}") from None
        # `repositories` : dépôts dont l'arbre entier reviendrait avec ce jeton.
        # MIAOU y lit la portée d'une restauration (règle du dernier geste,
        # commit qui a suivi) sans décoder le jeton, opaque par contrat.
        block = {"diff": plan.diff, "checkpoint": token, **plan.meta(), "repositories": repositories,
                 "mode": self._ran_under(plan, meta)}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=summary)],
            **{"_meta": {META_KEY: block}},
        )

    def _register_fs_write(self) -> None:
        server = self

        async def gate_write(
            path: str, content: str, expected_sha256: str | None, ctx: Context
        ) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._plan(plan_write, path, content, expected_sha256)
            return await server._gate(ctx, "write", FS, plan, ApproveOnce)

        async def gate_edit(
            path: str, edits: list[EditEntry], expected_sha256: str, ctx: Context
        ) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._plan(_edit, path, edits, expected_sha256)
            return await server._gate(ctx, "edit", FS, plan, ApproveOnce)

        async def gate_move(source: str, target: str, ctx: Context) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._plan(plan_move, source, target)
            return await server._gate(ctx, "move", FS, plan, ApproveOnce)

        async def gate_delete(path: str, ctx: Context) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._plan(plan_delete, path)
            return await server._gate(ctx, "delete", FS, plan, ApproveOnce)

        def _edit(guard, path, edits, expected_sha256, git=None):
            return plan_edit(guard, path, [e.model_dump() for e in edits], expected_sha256, git=git)

        _Sha = Annotated[
            str | None,
            Field(description="Empreinte sha256 que donne l'en-tête de read ; requise si le fichier existe."),
        ]

        @self.mcp.tool()
        async def write(
            path: str,
            content: Annotated[str, Field(description="Contenu entier du fichier, en texte (écrit en UTF-8).")],
            expected_sha256: _Sha = None,
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_write)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Écrit un fichier texte entier, en le créant avec ses dossiers
            parents s'il n'existe pas. Un fichier existant exige expected_sha256
            et est refusé s'il a changé depuis la lecture. Pour changer un
            passage d'un fichier, edit."""
            check_approval(approval)
            plan = await server._plan(plan_write, path, content, expected_sha256)
            server._check_approved(ctx, approval, plan)
            return await server._apply(plan, call_meta(ctx))

        @self.mcp.tool()
        async def edit(
            path: str,
            edits: Annotated[list[EditEntry], Field(description="Remplacements {old, new} dans ce fichier ; un seul pour un passage.")],
            expected_sha256: Annotated[str, Field(description="Empreinte sha256 que donne l'en-tête de read.")],
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_edit)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Remplace dans un fichier texte un ou plusieurs passages, listés
            dans edits : tous les passages d'un même fichier en un seul appel,
            appliqué en entier ou pas du tout. Chaque old est cherché dans le
            fichier tel que lu (pas après les remplacements précédents), doit y
            apparaître exactement une fois et ne pas chevaucher un autre.
            Refusé si le fichier a changé depuis la lecture. Encodage, BOM et
            fins de ligne CRLF du fichier sont conservés."""
            check_approval(approval)
            plan = await server._plan(_edit, path, edits, expected_sha256)
            server._check_approved(ctx, approval, plan)
            return await server._apply(plan, call_meta(ctx))

        @self.mcp.tool()
        async def move(
            source: str,
            target: Annotated[str, Field(description="Nouveau chemin du fichier ; ne doit pas exister.")],
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_move)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Déplace ou renomme un fichier (pas un dossier), en créant les
            dossiers parents de la cible."""
            check_approval(approval)
            plan = await server._plan(plan_move, source, target)
            server._check_approved(ctx, approval, plan)
            return await server._apply(plan, call_meta(ctx))

        @self.mcp.tool()
        async def delete(
            path: str,
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_delete)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Supprime un fichier (pas un dossier)."""
            check_approval(approval)
            plan = await server._plan(plan_delete, path)
            server._check_approved(ctx, approval, plan)
            return await server._apply(plan, call_meta(ctx))

        _inline_defs(self.mcp._tool_manager._tools["edit"].parameters)
        for name in ("write", "edit"):
            _append(self.mcp, name, _WRITE_NOTE)
        for name in ("move", "delete"):
            _append(self.mcp, name, " Selon le réglage de la conversation, l'écriture peut attendre l'approbation de l'utilisateur.")

    # -- git ----------------------------------------------------------------

    def _register_git(self) -> None:
        tools = self.gittools

        async def run(fn, *args):
            try:
                return await asyncio.to_thread(fn, *args)
            except (PathRefused, FsError) as e:
                raise _refuse(e) from None
            except OSError as e:
                raise ToolError(f"accès disque en échec : {e.strerror or e}") from None

        @self.mcp.tool()
        async def git_status(path: str) -> str:
            """État du dépôt qui contient path : branche, amont et écart,
            fichiers indexés, modifiés, non suivis, en conflit, opération en
            cours (merge, rebase…). Chemins absolus."""
            return await run(tools.status, path)

        @self.mcp.tool()
        async def git_diff(
            path: str,
            staged: Annotated[bool, Field(description="Index contre HEAD (ou contre base) au lieu de l'arbre de travail.")] = False,
            base: str | None = None,
            target: Annotated[str | None, Field(description="Avec base seulement : diff entre deux révisions.")] = None,
            paths: list[str] | None = None,
            line_start: _Page = None,
        ) -> str:
            """Diff du dépôt qui contient path : arbre de travail contre l'index
            par défaut, l'index avec staged, contre une révision avec base, ou
            entre deux révisions avec base et target. paths restreint à des
            fichiers ou dossiers du dépôt (relatifs : au dépôt)."""
            return await run(tools.diff, path, staged, base, target, paths, line_start)

        @self.mcp.tool()
        async def git_log(
            path: str,
            max_count: Annotated[int, Field(description=f"1 à {MAX_LOG} ; borné en silence.")] = 20,
            rev: Annotated[str | None, Field(description="Révision ou plage a..b.")] = None,
            paths: list[str] | None = None,
            patch: bool = False,
            line_start: _Page = None,
        ) -> str:
            """Historique du dépôt qui contient path : une ligne par commit (hash
            court, date ISO, auteur, titre), ou messages et patchs avec patch.
            paths (relatifs : au dépôt) restreint aux commits qui les touchent."""
            return await run(tools.log, path, max_count, rev, paths, patch, line_start)

        @self.mcp.tool()
        async def git_show(
            path: str,
            rev: str,
            file: Annotated[str | None, Field(description="Fichier du dépôt (absolu, ou relatif au dépôt) : son contenu à rev, numéroté comme read.")] = None,
            line_start: _Page = None,
        ) -> str:
            """Un commit (message et diff), ou le contenu d'un fichier à une
            révision avec file."""
            return await run(tools.show_rev, path, rev, file, line_start)

        @self.mcp.tool()
        async def git_blame(
            path: Annotated[str, Field(description="Un fichier.")],
            line_start: int | None = None,
            line_end: int | None = None,
        ) -> str:
            """Dernier commit de chaque ligne d'un fichier : hash court, date,
            auteur, numéro de ligne, texte."""
            return await run(tools.blame, path, line_start, line_end)

        for name in ("git_diff", "git_log", "git_show", "git_blame"):
            _append(self.mcp, name, f" Sortie plafonnée à {READ_CAP} caractères ; la notice dit où reprendre.")
        self._register_git_write()

    # -- git : écritures (AY-2) --------------------------------------------------

    async def _gplan(self, fn, *args) -> GitPlan:
        try:
            return await asyncio.to_thread(fn, *args)
        except (PathRefused, FsError) as e:
            raise _refuse(e) from None
        except GitFailed as e:
            raise ToolError(str(e)) from None
        except OSError as e:
            raise ToolError(f"accès disque en échec : {e.strerror or e}") from None

    async def _grun(self, plan: GitPlan, meta: CallMeta, free: bool = False) -> types.CallToolResult:
        if plan.operation == "git_commit" and plan.hooks and self.runner is not None and plan.top:
            mode = self._ran_under(plan, meta)
            # Relecture A3 : le hook d'un commit libre n'écrit que là où ce
            # commit serait libre lui aussi ; approuvé, l'humain a vu les hooks.
            only = self.runner.free_roots(meta, [r.path for r in plan.roots], "git_commit", GIT)[0] if free else None
            try:
                git_dirs, global_config = await asyncio.to_thread(self.gitwriter.sandbox_inputs, plan.top)
            except GitFailed as e:
                raise ToolError(str(e)) from None
            plan.wrap = self.runner.git_wrap(
                mode, network_open(meta, mode, self.local.dangerous_modes), meta.conversation, plan.top,
                plan.hooks_dir, git_dirs, global_config, only=only)

        def work() -> tuple[str, str | None]:
            token = None
            if plan.snapshot_paths:
                token = self.checkpoints.take(plan.snapshot_paths, meta.conversation).token()
            return plan.run(), token

        try:
            summary, token = await asyncio.to_thread(work)
        except (PathRefused, FsError) as e:
            raise _refuse(e) from None
        except CheckpointError as e:
            raise ToolError(f"rien n'a été fait : {e}") from None
        except GitFailed as e:
            raise ToolError(str(e)) from None
        except OSError as e:
            raise ToolError(f"accès disque en échec : {e.strerror or e}") from None
        block = {**plan.meta(), "checkpoint": token, "mode": self._ran_under(plan, meta)}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=summary)],
            **{"_meta": {META_KEY: block}},
        )

    def _register_git_write(self) -> None:
        server = self
        writer = self.gitwriter = GitWriter(self.guard, self.git, self.gittools,  # type: ignore[arg-type]
                                            hooks_sandboxed=self.runner is not None)

        async def gate_init(path: str, ctx: Context) -> Gate | Elicit[ApproveOrGrant]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_init, path)
            return await server._gate(ctx, "git_init", GIT, plan, ApproveOrGrant)

        async def gate_add(path: str, paths: list[str], ctx: Context) -> Gate | Elicit[ApproveOrGrant]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_add, path, paths)
            return await server._gate(ctx, "git_add", GIT, plan, ApproveOrGrant)

        async def gate_commit(path: str, message: str, ctx: Context) -> Gate | Elicit[ApproveOrGrant]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_commit, path, message)
            return await server._gate(ctx, "git_commit", GIT, plan, ApproveOrGrant)

        async def gate_switch(path: str, branch: str, create: bool, ctx: Context) -> Gate | Elicit[ApproveOrGrant]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_switch, path, branch, create)
            return await server._gate(ctx, "git_switch", GIT, plan, ApproveOrGrant)

        async def gate_restore(path: str, paths: list[str], staged: bool, ctx: Context) -> Gate | Elicit[ApproveOrGrant]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_restore, path, paths, staged)
            return await server._gate(ctx, "git_restore", GIT, plan, ApproveOrGrant)

        async def gate_push(path: str, remote: str | None, branch: str | None, ctx: Context) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_push, path, remote, branch)
            return await server._gate(ctx, "git_push", REMOTE, plan, ApproveOnce)

        async def gate_clone(url: str, path: str, ctx: Context) -> Gate | Elicit[ApproveOnce]:
            server._preflight(ctx)
            plan = await server._gplan(writer.plan_clone, url, path)
            return await server._gate(ctx, "git_clone", REMOTE, plan, ApproveOnce)

        _Paths = Annotated[list[str], Field(description="Fichiers ou dossiers du dépôt (absolus, ou relatifs au dépôt).")]

        @self.mcp.tool()
        async def git_init(
            path: Annotated[str, Field(description="Dossier existant où créer le dépôt.")],
            *,
            approval: Annotated[ElicitationResult[ApproveOrGrant], Resolve(gate_init)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Crée un dépôt git dans un dossier existant."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_init, path)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        @self.mcp.tool()
        async def git_add(
            path: str,
            paths: _Paths,
            *,
            approval: Annotated[ElicitationResult[ApproveOrGrant], Resolve(gate_add)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Indexe des fichiers du dépôt qui contient path (ajouts,
            modifications et suppressions)."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_add, path, paths)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        @self.mcp.tool()
        async def git_commit(
            path: str,
            message: str,
            *,
            approval: Annotated[ElicitationResult[ApproveOrGrant], Resolve(gate_commit)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Crée un commit de ce qui est indexé dans le dépôt qui contient
            path (git_add d'abord). Les hooks de commit de l'utilisateur
            s'exécutent."""
            free = check_approval(approval) == "free"
            plan = await server._gplan(writer.plan_commit, path, message)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx), free=free)

        @self.mcp.tool()
        async def git_switch(
            path: str,
            branch: str,
            create: Annotated[bool, Field(description="Créer la branche depuis HEAD.")] = False,
            *,
            approval: Annotated[ElicitationResult[ApproveOrGrant], Resolve(gate_switch)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Passe le dépôt qui contient path sur une branche locale."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_switch, path, branch, create)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        @self.mcp.tool()
        async def git_restore(
            path: str,
            paths: _Paths,
            staged: Annotated[bool, Field(description="Retirer de l'index au lieu de rétablir l'arbre de travail.")] = False,
            *,
            approval: Annotated[ElicitationResult[ApproveOrGrant], Resolve(gate_restore)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Rétablit des fichiers à leur version de l'index (leurs
            modifications non indexées sont perdues), ou avec staged les
            retire de l'index."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_restore, path, paths, staged)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        @self.mcp.tool()
        async def git_push(
            path: str,
            remote: Annotated[str | None, Field(description="Remote ; celui de la branche suivie, ou l'unique, par défaut.")] = None,
            branch: Annotated[str | None, Field(description="Branche locale ; la branche courante par défaut.")] = None,
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_push)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Pousse une branche vers sa homonyme sur un remote, sans forcer.
            Toujours soumis à l'approbation de l'utilisateur."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_push, path, remote, branch)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        @self.mcp.tool()
        async def git_clone(
            url: Annotated[str, Field(description="https://, http://, ssh://, git:// ou utilisateur@hôte:chemin.")],
            path: Annotated[str, Field(description="Dossier à créer (ou vide) dans une racine.")],
            *,
            approval: Annotated[ElicitationResult[ApproveOnce], Resolve(gate_clone)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Clone un dépôt distant dans un dossier d'une racine. Toujours
            soumis à l'approbation de l'utilisateur."""
            check_approval(approval)
            plan = await server._gplan(writer.plan_clone, url, path)
            server._check_approved(ctx, approval, plan)
            return await server._grun(plan, call_meta(ctx))

        for name in ("git_init", "git_add", "git_commit", "git_switch", "git_restore"):
            _append(self.mcp, name, " Selon le réglage de la conversation, peut attendre l'approbation de l'utilisateur.")

    # -- shell (AY-3) -------------------------------------------------------------

    def _register_shell(self) -> None:
        server, shell = self, self.shell
        assert shell is not None

        async def _shell_plan(command: str, cwd: str | None, timeout_s: int | None, ctx: Any) -> ShellPlan:
            try:
                return await asyncio.to_thread(shell.plan, command, cwd, timeout_s, call_meta(ctx))
            except (PathRefused, ShellError) as e:
                raise _refuse(e) from None
            except OSError as e:
                raise ToolError(f"accès disque en échec : {e.strerror or e}") from None

        async def gate_bash(command: str, cwd: str | None, timeout_s: int | None, ctx: Context) -> Gate | Elicit[ApproveCommand]:
            server._preflight(ctx)
            plan = await _shell_plan(command, cwd, timeout_s, ctx)
            return await server._gate(ctx, "bash", SHELL, plan, ApproveCommand)

        @self.mcp.tool()
        async def bash(
            command: Annotated[str, Field(description="Commande bash (bash -c), sans état d'un appel à l'autre.")],
            cwd: Annotated[str | None, Field(description="Dossier de lancement, dans une racine ; requis avec plusieurs racines.")] = None,
            timeout_s: Annotated[int | None, Field(description=f"Délai en secondes, {DEFAULT_TIMEOUT_S} par défaut, {MAX_TIMEOUT_S} au plus ; borné en silence.")] = None,
            *,
            approval: Annotated[ElicitationResult[ApproveCommand], Resolve(gate_bash)],
            ctx: Context,
        ) -> types.CallToolResult:
            """Lance une commande bash dans un bac à sable dont les limites
            suivent le réglage de la conversation : en général, écriture dans
            les racines et dans un dossier de travail propre à la conversation
            (HOME, TMPDIR, caches) seulement, réseau coupé ; aucun dépôt git
            modifiable ni créé (écritures git : outils git_*) ni d'identifiants
            lisibles. stdin fermé ; à l'échéance comme à la fin, la commande
            et les processus de son groupe sont tués. Rend le code de sortie,
            puis stdout et stderr chacun à part ; une sortie longue est déjà
            coupée au milieu (début et fin gardés). Écrire la commande seule :
            pas de `| tail`, `| head`, `2>&1`, `>/dev/null` ni `echo $?`."""
            check_approval(approval)
            meta = call_meta(ctx)
            plan = await _shell_plan(command, cwd, timeout_s, ctx)
            server._check_approved(ctx, approval, plan)
            try:
                result = await asyncio.to_thread(shell.run, plan, meta)
            except (PathRefused, ShellError) as e:
                raise _refuse(e) from None
            except CheckpointError as e:
                raise ToolError(f"commande non lancée : {e}") from None
            except OSError as e:
                raise ToolError(f"lancement impossible : {e.strerror or e}") from None
            block: dict[str, Any] = {
                **plan.meta(),
                "mode": plan.mode,
                "network": "open" if plan.network else "closed",
                "exit_code": result.exit_code,
                "checkpoint": result.checkpoint,
                "repositories": result.repositories,
            }
            if result.blocked is not None:
                block["blocked"] = result.blocked
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=result.text)],
                **{"_meta": {META_KEY: block}},
            )

        if shell.no_sandbox:
            self.mcp._tool_manager._tools["bash"].description = _BASH_DOC_WINDOWS + _BASH_DOC_COMMON
        _append(self.mcp, "bash", f" Sortie plafonnée à {READ_CAP} caractères (début et fin gardés). "
                "Selon le réglage de la conversation, peut attendre l'approbation de l'utilisateur.")

    # -- miaou/local/status ---------------------------------------------------

    def status(self) -> dict[str, Any]:
        roots = []
        for root in self.local.roots:
            entry: dict[str, Any] = {
                "path": show(root.path),
                "ceiling": root.ceiling,
                "max_mode": max_mode(root.ceiling, self.local.dangerous_modes),
            }
            if self.git_enabled:
                entry["git"] = self.gittools.root_state(root.path)
            else:
                entry["git"] = None
            roots.append(entry)
        out = {
            "roots": roots,
            "families": {
                "fs": self.local.families["fs"],
                "git": self.git_enabled,
                "shell": self.shell is not None,
            },
            "dangerous_modes": self.local.dangerous_modes,
            "sandbox": {
                **self.sandbox.as_status(),
                # E6 (b) : `unrestricted` ouvre-t-il l'écriture hors des racines ?
                # Oui sous macOS (grand ouvert moins la liste), non sous Linux
                # (= sandboxed + réseau). [champ provisoire, AY-3b]
                "unrestricted_wide": self.sandbox.available and self.sandbox.kind == "seatbelt",
            },
            "modes": applied_modes(self.local.dangerous_modes),
        }
        if self.sandbox.fallback is not None:
            # Racines étiquetées Low par le serveur (F4, F5) : modification
            # durable de l'arbre de l'utilisateur, à dire.
            out["sandbox"]["labeled"] = [show(p) for p in self.labels.labeled()] if self.labels is not None else []
        # Famille `shell` DEMANDÉE puis tombée (E8) : sa cause, pour que MIAOU la
        # dise. Absente sinon : `sandbox` est publié que la famille soit demandée
        # ou non, il ne permet pas de distinguer (et bash introuvable n'y est pas).
        if self.shell_off_reason is not None:
            out["shell_off"] = self.shell_off_reason
        return out

    def announce(self) -> None:
        roots = ", ".join(show(r.path) for r in self.local.roots)
        families = [f for f in ("fs", "git") if (self.local.families[f] if f == "fs" else self.git_enabled)]
        if self.shell is not None:
            families.append(f"shell ({self.sandbox.kind or self.sandbox.fallback})")
        server_log(f"{self.mcp.name} : racines {roots} ; familles {', '.join(families)}")


# MCPServer → LocalServer : `miaou_local_status` part de l'instance que le
# proxy détient (celle que `build` a rendue), sans passer par MCP.
_INSTANCES: "weakref.WeakKeyDictionary[Any, LocalServer]" = weakref.WeakKeyDictionary()


def miaou_local_status(mcp_server: Any) -> dict[str, Any] | None:
    """État publié par l'extension `miaou/local` du proxy (AY-j, partie
    lecture), ou None si `mcp_server` n'est pas un serveur `local`.
    Synchrone (git) : à appeler hors de la boucle d'événements."""
    try:
        local = _INSTANCES.get(mcp_server)
    except TypeError:  # objet sans référence faible : pas un MCPServer
        return None
    return local.status() if local is not None else None


def miaou_local_close_port(mcp_server: Any, port: int) -> None:
    """Le proxy donne son port d'écoute (relecture A1) : fermé aux commandes."""
    local = _INSTANCES.get(mcp_server)
    if local is not None:
        local.close_port(port)


def miaou_local_peer_confined(mcp_server: Any, host: str | None, port: int | None, server_port: int | None) -> bool:
    """Windows (relecture A1) : la connexion vient-elle d'un processus d'une
    commande en cours (membre de son Job) ? Ailleurs : non."""
    from .sandbox_windows import peer_confined

    return peer_confined(host, port, server_port)


class RestoreRefused(ValueError):
    """Restauration refusée ; message lisible (rendu par le proxy en
    LOCAL_RESTORE_FAILED)."""


def miaou_local_restore(mcp_server: Any, token: str) -> dict[str, Any]:
    """Restauration demandée par MIAOU (`miaou/local/restore`, C10) : revient
    à l'état d'un instantané. Refusée si un dépôt ou un fichier visé est sous
    une racine plafonnée en lecture seule. Synchrone (git) : hors de la boucle."""
    local = _INSTANCES.get(mcp_server)
    if local is None:
        raise RestoreRefused("pas un serveur local")
    try:
        items = decode_token(token)
        for item in items:
            paths = [item["git"]] if "git" in item else local.checkpoints.copy_paths(item["copy"])
            for path in paths:
                root = local.guard.root_of(realpath(path))
                if root is not None and max_mode(root.ceiling, local.local.dangerous_modes) == "read-only":
                    raise RestoreRefused(f"la racine {show(root.path)} est plafonnée en lecture seule")
        return local.checkpoints.restore(token)
    except CheckpointError as e:
        raise RestoreRefused(str(e)) from None
    except OSError as e:
        raise RestoreRefused(f"accès disque en échec : {e.strerror or e}") from None


def build(config: dict | None = None) -> MCPServer:
    """Factory appelée par InProcessUpstream.start() du proxy, une instance
    par entrée. Lève LocalConfigError sur une config invalide."""
    server = LocalServer(config)
    server.announce()
    server.checkpoints.start_pruning()
    if server.shell is not None:
        server.shell.prune()
    return server.mcp


def standalone_config() -> dict[str, Any]:
    raw = os.environ.get("MIAOU_LOCAL_ROOTS", "")
    roots = [p for p in raw.split(os.pathsep) if p.strip()]
    return {"roots": [{"path": p} for p in roots]}
