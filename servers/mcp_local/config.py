"""Config du serveur `local` (bloc `config` de l'entrée inprocess), validée
au démarrage : une config qui ne donnerait aucun outil fonctionnel fait
échouer l'init (`LocalConfigError`), et le proxy retire alors l'upstream.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import (
    CASE_INSENSITIVE,
    CREDENTIAL_STORES,
    Denied,
    PathGuard,
    PathRefused,
    Root,
    is_within,
    normalize_input,
    realpath,
    realpath_or_name,
    show,
)

# Modes d'AY-d, du plus restrictif au plus ouvert.
MODES = ("read-only", "ask", "accept-edits", "sandboxed", "unrestricted")
DEFAULT_CEILING = "ask"

FAMILIES = ("fs", "git", "shell")
DEFAULT_FAMILIES = {"fs": True, "git": True, "shell": False}

_KEYS = {"roots", "families", "dangerous_modes", "deny", "git_path", "checkpoint_days", "shell_path", "read_paths"}

DEFAULT_CHECKPOINT_DAYS = 30

# Racine du clone miaou-mcp-servers : servers/mcp_local/config.py → ../../..
PROXY_DIR = str(Path(__file__).resolve().parents[2])


class LocalConfigError(ValueError):
    """Config de mcp_local invalide : le message nomme la clé et la cause."""


@dataclass
class LocalConfig:
    roots: list[Root]
    families: dict[str, bool]
    dangerous_modes: bool
    deny: list[str]
    git_path: str | None
    guard: PathGuard = field(repr=False)
    checkpoint_days: int = DEFAULT_CHECKPOINT_DAYS
    # Shell (AY-3) : bash imposé, et dossiers lisibles en plus des défauts
    # (dossiers d'outils, E5).
    shell_path: str | None = None
    read_paths: list[str] = field(default_factory=list)


def _absolute(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise LocalConfigError(f"{where} : chemin (chaîne non vide) attendu")
    try:
        path = normalize_input(raw)
    except PathRefused as e:
        raise LocalConfigError(f"{where} : {e}") from None
    if not os.path.isabs(path):
        # Relatif à quoi, selon la couche de config qui le déclare ? Refusé.
        raise LocalConfigError(f"{where} : chemin absolu ou commençant par ~ attendu, reçu « {raw} »")
    return path


def default_denied(home: str | None = None) -> list[Denied]:
    """Interdits fixes : dossier du proxy, magasins d'identifiants. Magasin
    à la cible illisible (WinError 448 en session SSH, `realpath_or_name`) :
    interdit par son nom ; le serveur ne démarrait plus."""
    home = realpath(home if home is not None else os.path.expanduser("~"))
    denied = [Denied(realpath(PROXY_DIR), "dossier du serveur")]
    for rel in CREDENTIAL_STORES:
        path = os.path.join(home, *rel.split("/"))
        denied.append(Denied(realpath_or_name(path) or path, "magasin d'identifiants"))
    return denied


def parse_config(config: Any, home: str | None = None) -> LocalConfig:
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise LocalConfigError("bloc config : objet attendu")
    unknown = sorted(set(config) - _KEYS)
    if unknown:
        raise LocalConfigError(f"clé(s) inconnue(s) : {', '.join(unknown)}")

    families = dict(DEFAULT_FAMILIES)
    raw_families = config.get("families", {})
    if not isinstance(raw_families, dict):
        raise LocalConfigError("families : objet attendu")
    for key, value in raw_families.items():
        if key not in FAMILIES:
            raise LocalConfigError(f"families : famille inconnue « {key} » ({', '.join(FAMILIES)})")
        if not isinstance(value, bool):
            raise LocalConfigError(f"families.{key} : booléen attendu")
        families[key] = value
    if not any(families.values()):
        raise LocalConfigError(
            "aucune famille d'outils active (« disabled »: true sur l'entrée pour la couper)"
        )

    dangerous = config.get("dangerous_modes", True)
    if not isinstance(dangerous, bool):
        raise LocalConfigError("dangerous_modes : booléen attendu")

    git_path = config.get("git_path")
    if git_path is not None:
        # Relecture S1-2 : un relatif était validé contre le dossier du proxy
        # mais exécuté depuis le dépôt (`cwd`), donc dans une racine que le
        # modèle écrit ; `~` n'était pas développé. Absolu ou `~`, résolu.
        git_path = realpath(_absolute(git_path, "git_path"))

    shell_path = config.get("shell_path")
    if shell_path is not None:
        shell_path = _absolute(shell_path, "shell_path")

    raw_read = config.get("read_paths", [])
    if not isinstance(raw_read, list):
        raise LocalConfigError("read_paths : liste de chemins attendue")
    read_paths = [realpath(_absolute(item, f"read_paths[{i}]")) for i, item in enumerate(raw_read)]

    days = config.get("checkpoint_days", DEFAULT_CHECKPOINT_DAYS)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3650:
        raise LocalConfigError("checkpoint_days : entier de 1 à 3650 attendu")

    raw_deny = config.get("deny", [])
    if not isinstance(raw_deny, list):
        raise LocalConfigError("deny : liste de chemins attendue")
    deny = [realpath(_absolute(item, f"deny[{i}]")) for i, item in enumerate(raw_deny)]

    denied = default_denied(home)
    denied += [Denied(path, "interdit par la config") for path in deny]
    for i, path in enumerate(read_paths):
        for d in denied:
            if is_within(path, d.path, CASE_INSENSITIVE):
                raise LocalConfigError(f"read_paths[{i}] : situé dans un dossier interdit ({d.reason}) : {show(path)}")

    raw_roots = config.get("roots")
    if not isinstance(raw_roots, list) or not raw_roots:
        raise LocalConfigError("roots : au moins une racine attendue ({\"path\": …, \"ceiling\": …})")
    roots: list[Root] = []
    for i, item in enumerate(raw_roots):
        where = f"roots[{i}]"
        if not isinstance(item, dict):
            raise LocalConfigError(f"{where} : objet {{\"path\", \"ceiling\"}} attendu")
        extra = sorted(set(item) - {"path", "ceiling"})
        if extra:
            raise LocalConfigError(f"{where} : clé(s) inconnue(s) : {', '.join(extra)}")
        path = realpath(_absolute(item.get("path"), f"{where}.path"))
        if not os.path.isdir(path):
            raise LocalConfigError(f"{where}.path : dossier introuvable : {item.get('path')}")
        ceiling = item.get("ceiling", DEFAULT_CEILING)
        if ceiling not in MODES:
            raise LocalConfigError(f"{where}.ceiling : l'un de {', '.join(MODES)} attendu, reçu « {ceiling} »")
        for d in denied:
            if is_within(path, d.path, CASE_INSENSITIVE):
                raise LocalConfigError(f"{where}.path : situé dans un dossier interdit ({d.reason}) : {show(path)}")
        for other in roots:
            if is_within(path, other.path) or is_within(other.path, path):
                raise LocalConfigError(
                    f"{where}.path : racines imbriquées ({show(other.path)} et {show(path)}), "
                    f"le plafond d'un chemin serait ambigu"
                )
        roots.append(Root(path, ceiling))
    if git_path is not None:
        for root in roots:
            if is_within(git_path, root.path, CASE_INSENSITIVE):
                raise LocalConfigError(
                    f"git_path : situé dans la racine {show(root.path)}, que le modèle peut écrire : {show(git_path)}"
                )

    return LocalConfig(
        roots=roots,
        families=families,
        dangerous_modes=dangerous,
        deny=deny,
        git_path=git_path,
        guard=PathGuard(roots, denied),
        checkpoint_days=days,
        shell_path=shell_path,
        read_paths=read_paths,
    )


def find_git(git_path: str | None, roots: list[Root] = ()) -> str | None:
    """`git_path` (déjà vérifié hors des racines par `parse_config`), sinon le
    `git` du PATH, résolu (`realpath` : une entrée relative du PATH ne suit
    pas le dossier courant) et refusé sous une racine comme `git_path` : le
    modèle pourrait le réécrire, puis le faire exécuter hors bac à sable par
    le `git_status` suivant (seconde relecture, n° 3 : shim de scoop sous un
    profil Windows servi en racine)."""
    if git_path:
        return git_path if os.path.isfile(git_path) else None
    found = shutil.which("git")
    if not found:
        return None
    found = realpath(os.path.abspath(found))
    for root in roots:
        if is_within(found, root.path, CASE_INSENSITIVE):
            raise LocalConfigError(
                f"git du PATH situé dans la racine {show(root.path)}, que le modèle peut écrire : {show(found)} "
                f"(déclarer \"git_path\" vers un git hors des racines)"
            )
    return found
