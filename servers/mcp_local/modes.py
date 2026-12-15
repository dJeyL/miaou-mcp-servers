"""Modes et accords (lot AY-2, spec § 3 et § 4 ; contrats C1, C2, C4, C5).

Le mode de la conversation arrive dans le `_meta` de `tools/call`, sous
`"miaou/local": {"mode": …, "conversation": …, "grants": [...]}` (C1, C5),
posé par MIAOU. Le mode EFFECTIF d'un appel est le plus restrictif de : ce
mode, le plafond de chaque racine touchée, et le plafond global
(`dangerous_modes: false` interdit `unrestricted`). Le serveur ne garde aucun
accord ; il ne demande jamais au modèle de changer de mode (R5).

Grille (R4 ; shell : AY-3-spec § 3) :

| mode          | fs     | git local                 | remote (push, clone) | shell (bash) |
|---------------|--------|---------------------------|----------------------|--------------|
| read-only     | refusé | refusé                    | refusé               | libre (rien n'y écrit) |
| ask           | approb | approb                    | approb               | approb       |
| accept-edits  | libre  | approb                    | approb               | approb       |
| sandboxed     | libre  | libre (instantané d'abord)| approb               | libre        |
| unrestricted  | libre  | libre                     | approb               | libre        |

Le shell tourne confiné dans TOUS les modes, approuvé compris (AY-a) ; ce que
le bac à sable permet dépend du mode (`shell.build_policy`).

Sans bac à sable (Windows, AY-4, F2), la colonne shell devient : `read-only`
refusé (rien n'empêcherait la commande d'écrire), `ask`, `accept-edits` et
`sandboxed` approuvés, `unrestricted` libre ; le filet d'intégrité basse
borne l'écriture dans tous les modes (`no_sandbox` de `decide`). Axe réseau (E9) :
`"network": "open"` dans le même `_meta`, combinable avec `ask`,
`accept-edits`, `sandboxed` ; `unrestricted` l'a déjà ; jamais en
`read-only` ; interdit par `dangerous_modes: false`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .cmdwords import valid_prefix
from .config import MODES

META_KEY = "miaou/local"

# Mode porté par un `_meta` sans mode. Ce `CallMeta` n'est jamais appliqué :
# `absent` le fait refuser (relecture A2 : `local` ne sert que MIAOU, qui envoie
# toujours le mode ; « absent = ask » faisait passer « Lecture seule » à
# « Demander » quand MIAOU perdait son statut).
ABSENT_MODE = "ask"
ABSENT_REFUSAL = (
    "Refusé : appel sans le mode de la conversation (`_meta` « miaou/local » absent) ; "
    "le serveur `local` ne sert que MIAOU. Rien n'a été modifié."
)
# Mode inconnu (C1) : lecture seule.
UNKNOWN_MODE = "read-only"

FS = "fs"
GIT = "git"
REMOTE = "remote"
SHELL = "shell"

# Outils git dont un accord « toujours » est recevable (R2, C5) : jamais un
# outil qui touche un remote.
GRANTABLE = frozenset({"git_init", "git_add", "git_commit", "git_switch", "git_restore"})

MODE_LABEL = {
    "read-only": "lecture seule",
    "ask": "approbation de chaque écriture",
    "accept-edits": "fichiers libres, git sur approbation",
    "sandboxed": "fichiers et git local libres",
    "unrestricted": "tout accepter",
}

FREE, ASK, REFUSE = "free", "ask", "refuse"

# Colonne shell sans bac à sable (Windows, AY-4, F2) : `sandboxed` vaut
# `accept-edits` (AY-g).
_SHELL_NO_SANDBOX = {"read-only": REFUSE, "ask": ASK, "accept-edits": ASK, "sandboxed": ASK, "unrestricted": FREE}

_GRID = {
    "read-only": {FS: REFUSE, GIT: REFUSE, REMOTE: REFUSE, SHELL: FREE},
    "ask": {FS: ASK, GIT: ASK, REMOTE: ASK, SHELL: ASK},
    "accept-edits": {FS: FREE, GIT: ASK, REMOTE: ASK, SHELL: ASK},
    "sandboxed": {FS: FREE, GIT: FREE, REMOTE: ASK, SHELL: FREE},
    "unrestricted": {FS: FREE, GIT: FREE, REMOTE: ASK, SHELL: FREE},
}

# Identifiant de conversation utilisable tel quel dans un nom de ref. [choix]
_CONV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
NO_CONVERSATION = "sans-conversation"


def rank(mode: str) -> int:
    return MODES.index(mode)


@dataclass(frozen=True)
class CallMeta:
    """Ce que MIAOU dit de la conversation pour cet appel."""

    mode: str
    mode_given: str | None  # tel que reçu, pour le texte d'un refus
    conversation: str
    grants: frozenset[str] = field(default_factory=frozenset)
    # Accords « toujours » d'une commande (E3) : (commande exacte, `cwd` tel
    # que reçu, réseau ouvert) ; le serveur résout le `cwd` avant de comparer.
    # Un accord donné réseau coupé ne vaut pas réseau ouvert (question 3 de
    # la maquette d'AY-3) : la commande exacte ne fixe pas le code exécuté
    # (`npm test` lit `package.json`, que le modèle écrit).
    commands: frozenset[tuple[str, str, bool]] = field(default_factory=frozenset)
    network: bool = False  # « accès réseau » demandé (E9), avant bornage
    # Accords « toujours » par préfixe (E13) : (mots, `cwd` tel que reçu,
    # réseau ouvert). Seuls les préfixes recevables (`cmdwords.valid_prefix`)
    # sont gardés : un préfixe arrêté sur un lanceur générique est ignoré.
    prefixes: frozenset[tuple[tuple[str, ...], str, bool]] = field(default_factory=frozenset)
    # Pas de mode transmis (`_meta` absent, ou bloc sans `mode`) : tout geste
    # soumis au mode est refusé (`ABSENT_REFUSAL`, relecture A2).
    absent: bool = False


def conversation_slug(raw: Any) -> str:
    """Identifiant opaque de MIAOU → segment de ref git sûr. Hors de la forme
    simple, son empreinte (deux conversations distinctes ne se confondent
    pas). [choix]"""
    if not isinstance(raw, str) or not raw:
        return NO_CONVERSATION
    if _CONV_RE.match(raw):
        return raw
    return "h-" + hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def parse_meta(meta: Any) -> CallMeta:
    """`_meta` de la requête `tools/call` (mapping ou None)."""
    block = None
    if isinstance(meta, dict) or hasattr(meta, "get"):
        try:
            block = meta.get(META_KEY)
        except Exception:
            block = None
    if block is None:
        return CallMeta(ABSENT_MODE, None, NO_CONVERSATION, absent=True)
    if not isinstance(block, dict):
        return CallMeta(UNKNOWN_MODE, repr(block)[:40], NO_CONVERSATION)
    given = block.get("mode")
    if given is None:
        mode = ABSENT_MODE  # objet présent sans mode = mode absent : refusé
    elif isinstance(given, str) and given in MODES:
        mode = given
    else:
        mode = UNKNOWN_MODE
    grants: set[str] = set()
    commands: set[tuple[str, str, bool]] = set()
    prefixes: set[tuple[tuple[str, ...], str, bool]] = set()
    raw_grants = block.get("grants")
    if isinstance(raw_grants, list):
        for item in raw_grants:
            if not isinstance(item, dict) or not isinstance(item.get("tool"), str):
                continue
            if item["tool"] in GRANTABLE:
                grants.add(item["tool"])
                continue
            if item["tool"] != "bash" or not isinstance(item.get("cwd"), str) or not item["cwd"]:
                continue
            network = item.get("network") == "open"
            # `command` ET `prefix` : forme ambiguë, ignorée (E13).
            if "prefix" in item and "command" in item:
                continue
            if isinstance(item.get("command"), str) and item["command"]:
                commands.add((item["command"], item["cwd"], network))
            elif valid_prefix(item.get("prefix")):
                prefixes.add((tuple(item["prefix"]), item["cwd"], network))
    return CallMeta(
        mode,
        given if isinstance(given, str) else (None if given is None else repr(given)[:40]),
        conversation_slug(block.get("conversation")),
        frozenset(grants),
        frozenset(commands),
        block.get("network") == "open",
        frozenset(prefixes),
        absent=given is None,
    )


@dataclass(frozen=True)
class Verdict:
    action: str  # FREE, ASK, REFUSE
    mode: str  # mode effectif
    reason: str | None = None  # texte du refus (C4)


def effective(meta: CallMeta, ceilings: Iterable[tuple[str, str]], dangerous_modes: bool) -> tuple[str, str]:
    """(mode effectif, source) ; source = « conversation », « plafond:<racine> »
    ou « config »."""
    mode, source = meta.mode, "conversation"
    for root, ceiling in ceilings:
        if rank(ceiling) < rank(mode):
            mode, source = ceiling, f"plafond:{root}"
    if not dangerous_modes and rank(mode) > rank("sandboxed"):
        mode, source = "sandboxed", "config"
    return mode, source


# Raison ajoutée au refus d'une commande en lecture seule sans bac à sable (F2).
NO_SANDBOX_READ_ONLY = (
    "sans bac à sable sur ce système (Windows), rien n'empêcherait une commande d'écrire : "
    "aucune n'est lancée dans ce mode"
)


def _refusal(mode: str, source: str, meta: CallMeta, shell_no_sandbox: bool = False) -> str:
    """C4 : une phrase qui nomme le mode effectif et sa source, sans inviter à
    en changer (R5)."""
    if shell_no_sandbox:
        if source == "conversation" and not (meta.mode == UNKNOWN_MODE and meta.mode_given not in (None, UNKNOWN_MODE)):
            return f"Refusé : la conversation est en lecture seule (mode read-only) ; {NO_SANDBOX_READ_ONLY}."
        if source == "conversation":
            return (f"Refusé : mode de conversation inconnu « {meta.mode_given} », traité en lecture seule ; "
                    f"{NO_SANDBOX_READ_ONLY}.")
        root = source.split(":", 1)[1]
        return f"Refusé : la racine {root} est plafonnée en lecture seule (mode read-only) ; {NO_SANDBOX_READ_ONLY}."
    if source == "conversation":
        if meta.mode == UNKNOWN_MODE and meta.mode_given not in (None, UNKNOWN_MODE):
            return (
                f"Refusé : mode de conversation inconnu « {meta.mode_given} », "
                f"traité en lecture seule ; aucune écriture n'est permise."
            )
        return "Refusé : la conversation est en lecture seule (mode read-only) ; aucune écriture n'est permise."
    root = source.split(":", 1)[1]
    return (
        f"Refusé : la racine {root} est plafonnée en lecture seule (mode read-only) ; "
        f"aucune écriture n'y est permise."
    )


def decide(
    meta: CallMeta,
    tool: str,
    family: str,
    ceilings: Iterable[tuple[str, str]],
    dangerous_modes: bool,
    granted_command: bool = False,
    no_sandbox: bool = False,
) -> Verdict:
    """`granted_command` : la commande exacte (E3) ou un préfixe de ses mots
    (E13), dans le même `cwd` résolu, figure dans les accords ; le serveur
    l'a comparé. `no_sandbox` : le shell tourne sans bac à sable (Windows,
    F2) ; accords gardés (F3 (e))."""
    if meta.absent:
        return Verdict(REFUSE, meta.mode, ABSENT_REFUSAL)
    mode, source = effective(meta, list(ceilings), dangerous_modes)
    shell_no_sandbox = no_sandbox and family == SHELL
    action = _SHELL_NO_SANDBOX[mode] if shell_no_sandbox else _GRID[mode][family]
    if action == REFUSE:
        return Verdict(REFUSE, mode, _refusal(mode, source, meta, shell_no_sandbox))
    if action == ASK and family == GIT and tool in meta.grants:
        return Verdict(FREE, mode)
    if action == ASK and family == SHELL and granted_command:
        return Verdict(FREE, mode)
    return Verdict(action, mode)


def network_open(meta: CallMeta, mode: str, dangerous_modes: bool) -> bool:
    """Réseau ouvert pour une commande au mode EFFECTIF `mode` (E9) :
    `unrestricted`, ou l'axe réseau demandé hors `read-only`, jamais sous
    `dangerous_modes: false`."""
    if not dangerous_modes or mode == "read-only":
        return False
    return mode == "unrestricted" or meta.network


def applied_modes(dangerous_modes: bool) -> list[str]:
    """C9 : modes que le serveur applique."""
    return [m for m in MODES if dangerous_modes or m != "unrestricted"]


def max_mode(ceiling: str, dangerous_modes: bool) -> str:
    """C9 : plafond effectif d'une racine."""
    if not dangerous_modes and rank(ceiling) > rank("sandboxed"):
        return "sandboxed"
    return ceiling
