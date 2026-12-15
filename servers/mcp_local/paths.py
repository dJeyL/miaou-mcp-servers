"""Garde de chemins du serveur `local` : TOUT accès au disque passe par
`PathGuard.resolve`, y compris pour un chemin recopié d'une sortie précédente.

Ordre (AY-1-spec § 4) : normalisation de l'entrée (`normalize_input`, pure, et
donc testable pour Windows depuis macOS), résolution par `realpath` (liens,
jonctions, noms 8.3), appartenance à une racine, puis interdits (§ 5). Le
jugement porte toujours sur le chemin RÉSOLU.

Un refus ne dit jamais ce que désigne un chemin résolu hors des racines : un
lien symbolique ne doit pas servir à sonder l'arborescence.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
# Systèmes de fichiers par défaut : APFS et NTFS ignorent la casse, ext4 non.
CASE_INSENSITIVE = IS_WINDOWS or sys.platform == "darwin"

# Magasins d'identifiants, relatifs au dossier personnel (étage 1 d'AY-f).
CREDENTIAL_STORES = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker/config.json",
    ".config/gh",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    "Library/Keychains",
)

_DRIVE_MSYS = re.compile(r"^/([A-Za-z])(?=/|$)")
_DRIVE = re.compile(r"^[A-Za-z]:")


class PathRefused(Exception):
    """Chemin refusé par la garde. Le message est adressé au modèle."""


def normalize_input(
    raw: str,
    *,
    windows: bool = IS_WINDOWS,
    home: str | None = None,
) -> str:
    """Forme d'entrée → chemin que `realpath` sait juger, sans toucher au disque.

    `~` développé ; sous Windows : `/c/…` → `C:/…` (sinon `realpath` rendrait
    `C:\\c\\…` en silence, S4w-a), préfixe `\\\\?\\` retiré, UNC refusé, tout
    `:` hors de la lettre de lecteur refusé (flux NTFS), `/tmp` et `/tmp/…`
    refusés (F11 d'AY-4 : dans une commande, Git Bash y monte le dossier
    temporaire de la COMMANDE, son dossier de travail ; le traduire vers le
    `%TEMP%` du proxy jugeait un autre dossier). Un chemin relatif est rendu
    tel quel : la garde le joint à la racine unique, ou le refuse.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise PathRefused("chemin vide")
    if "\x00" in raw:
        raise PathRefused("chemin invalide (caractère nul)")
    path = raw
    if path == "~" or path.startswith("~/") or (windows and path.startswith("~\\")):
        base = home if home is not None else os.path.expanduser("~")
        path = base + path[1:]
    elif path.startswith("~"):
        raise PathRefused(f"forme « ~utilisateur » non prise en charge : {raw}")
    if not windows:
        return path
    unified = path.replace("\\", "/")
    if unified.startswith("//?/") or unified.startswith("//./"):
        unified = unified[4:]
        if unified[:4].upper() == "UNC/":
            raise PathRefused(f"chemin réseau (UNC) refusé : {raw}")
    if unified.startswith("//"):
        raise PathRefused(f"chemin réseau (UNC) refusé : {raw}")
    match = _DRIVE_MSYS.match(unified)
    if match:
        unified = f"{match.group(1).upper()}:" + (unified[2:] or "/")
    elif unified == "/tmp" or unified.startswith("/tmp/"):
        raise PathRefused(f"/tmp est le dossier temporaire des commandes, hors des racines : {raw}")
    elif unified.startswith("/"):
        # Racine Git Bash (/usr, /etc…) ou lecteur courant : ambigu sous Windows.
        raise PathRefused(
            f"chemin de style Unix non reconnu sous Windows : {raw} (écrire C:/…)"
        )
    rest = unified[2:] if _DRIVE.match(unified) else unified
    if ":" in rest:
        raise PathRefused(f"« : » interdit dans un chemin (flux de fichier) : {raw}")
    return unified


def strip_verbatim(path: str) -> str:
    """`realpath` sous Windows peut garder `\\\\?\\` (S4w-a, P5)."""
    if path.startswith("\\\\?\\") and not path[4:].upper().startswith("UNC\\"):
        return path[4:]
    return path


def show(path: str | os.PathLike) -> str:
    """Forme rendue au modèle : absolue, barres obliques sous Windows (AY-c)."""
    text = os.fspath(path)
    return text.replace("\\", "/") if IS_WINDOWS else text


_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT


def is_link(path: str) -> bool:
    """Lien symbolique, ou, sous Windows, tout point d'analyse (jonction
    comprise : `islink` ne la voit pas)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    import stat as _stat

    if _stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def realpath(path: str) -> str:
    return strip_verbatim(os.path.realpath(path))


def realpath_or_name(path: str) -> str | None:
    """Cible de `path`, ou None si elle est illisible dans cette session
    (Windows, WinError 448 : jonction non approuvée, RedirectionTrust, mesuré
    en session SSH). L'appelant garde alors le chemin par son NOM : une
    commande ou un outil de la même session ne peut pas davantage traverser
    la jonction (`PathGuard.resolve` la refuse). Toute autre erreur lève."""
    try:
        return realpath(path)
    except OSError as e:
        if getattr(e, "winerror", None) != 448:
            raise
        return None


def _key(path: str, case_insensitive: bool) -> str:
    norm = os.path.normpath(path)
    if sys.platform == "darwin":
        # APFS désigne le même fichier en NFC et en NFD : un interdit écrit
        # dans une forme se contournait par l'autre (vérifié).
        norm = unicodedata.normalize("NFC", norm)
    if IS_WINDOWS:
        norm = norm.replace("/", "\\")
    return norm.casefold() if case_insensitive else norm


def is_within(path: str, base: str, case_insensitive: bool = CASE_INSENSITIVE) -> bool:
    """Égal à `base` ou en descend, par composantes (jamais un simple préfixe
    de chaîne : `/a/bc` ne descend pas de `/a/b`)."""
    p, b = _key(path, case_insensitive), _key(base, case_insensitive)
    if p == b:
        return True
    sep = "\\" if IS_WINDOWS else "/"
    prefix = b if b.endswith(sep) else b + sep
    return p.startswith(prefix)


def rel_within(path: str, top: str, case_insensitive: bool = CASE_INSENSITIVE) -> str:
    """Chemin de `path` relatif à `top` (barres obliques), `path` étant dans
    `top` au sens d'`is_within` ; `.` pour `top` lui-même. Relecture S1-4 :
    `os.path.relpath` compare en respectant la casse, alors que la garde
    l'ignore sous macOS et Windows — une racine, un chemin ou un `deny` saisis
    dans une autre casse que le disque sortaient du dépôt (« outside
    repository »). Suffixe pris par nombre de composantes, puis recasé sur le
    disque composante par composante, tant qu'elles existent (git cherche un
    chemin dans l'arbre en respectant la casse) ; le reste, absent du disque,
    est rendu tel quel."""
    tail = list(Path(os.path.normpath(path)).parts[len(Path(os.path.normpath(top)).parts):])
    if not case_insensitive:
        return "/".join(tail) or "."
    out: list[str] = []
    current = top
    for i, name in enumerate(tail):
        try:
            entries = os.listdir(current)
        except OSError:
            out += tail[i:]
            break
        key = _key(name, True)
        match = name if name in entries else next((e for e in entries if _key(e, True) == key), None)
        if match is None:
            out += tail[i:]
            break
        out.append(match)
        current = os.path.join(current, match)
    return "/".join(out) or "."


def has_git_component(path: str, case_insensitive: bool = CASE_INSENSITIVE) -> bool:
    """Un composant `.git`, points et espaces finaux ignorés, sous tous les
    OS (relecture S1-5 : Win32 crée `.git` pour `.git.` ou `.git `, qui
    passaient ce test et donnaient un faux dépôt à filtres)."""
    parts = Path(path).parts
    name = ".git"
    return any((part.rstrip(". ").casefold() if case_insensitive else part.rstrip(". ")) == name
               for part in parts)


def bare_form(names: set[str] | list[str]) -> bool:
    """Ces noms d'entrées font-ils d'un dossier un dépôt pour git, sans nom
    `.git` (dépôt « bare ») ? `HEAD` avec `objects` et `refs`, ou avec
    `commondir`. Plus large que git (qui valide aussi le contenu de `HEAD`) et
    sans égard à la casse : échoue fermé (O1 d'AY-3)."""
    folded = {n.casefold() for n in names}
    return "head" in folded and (("objects" in folded and "refs" in folded) or "commondir" in folded)


def bare_repo_around(path: str, root: str) -> str | None:
    """Dossier, entre la racine `root` et le parent de `path` (résolus), qui
    est un dépôt « bare », ou qui le deviendrait si `path` était créé ; None
    sinon. Garde des écritures `fs` : un tel dépôt porte une config et des
    hooks que le git de l'utilisateur exécute (O1 d'AY-3)."""
    child = path
    current = os.path.dirname(path)
    while is_within(current, root):
        try:
            names = set(os.listdir(current))
        except OSError:
            names = set()
        names.add(os.path.basename(child))
        if bare_form(names):
            return current
        if current == root:
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        child, current = current, parent
    return None


@dataclass(frozen=True)
class Root:
    path: str  # résolu
    ceiling: str


@dataclass(frozen=True)
class Denied:
    path: str  # résolu
    reason: str


class PathGuard:
    """Racines et interdits, résolus une fois à la construction."""

    def __init__(self, roots: list[Root], denied: list[Denied], case_insensitive: bool = CASE_INSENSITIVE) -> None:
        self.roots = roots
        self.denied = denied
        self.case_insensitive = case_insensitive

    def root_of(self, resolved: str) -> Root | None:
        for root in self.roots:
            if is_within(resolved, root.path, self.case_insensitive):
                return root
        return None

    def denial(self, resolved: str, allow_git_dir: bool = False) -> str | None:
        """Raison du refus d'un chemin résolu, ou None."""
        for denied in self.denied:
            if is_within(resolved, denied.path, self.case_insensitive):
                return denied.reason
        if not allow_git_dir and has_git_component(resolved, self.case_insensitive):
            return "intérieur d'un dossier .git, réservé aux outils git"
        return None

    def check_resolved(self, resolved: str) -> str | None:
        """Raison du refus d'un chemin DÉJÀ résolu (cible d'un lien au listage)."""
        if self.root_of(resolved) is None:
            return "hors des racines"
        return self.denial(resolved)

    def resolve(self, raw: str) -> tuple[Root, str]:
        """(racine, chemin résolu) ; `PathRefused` sinon, avec le chemin tel
        que reçu et la raison."""
        path = normalize_input(raw)
        if not os.path.isabs(path):
            if len(self.roots) != 1:
                listed = ", ".join(show(r.path) for r in self.roots)
                raise PathRefused(
                    f"chemin relatif refusé avec plusieurs racines : {raw} "
                    f"(donner un chemin absolu dans l'une de : {listed})"
                )
            path = os.path.join(self.roots[0].path, path)
        try:
            resolved = realpath(path)
        except OSError as e:
            # Windows : `realpath` lève sur un point de montage non approuvé
            # (WinError 448, RedirectionTrust, mesuré en session SSH). Le
            # chemin n'est pas jugeable : refusé, jamais suivi.
            raise PathRefused(f"chemin impossible à résoudre ({e.strerror or e}) : {raw}") from None
        root = self.root_of(resolved)
        if root is None:
            raise PathRefused(f"hors des racines : {raw}")
        reason = self.denial(resolved)
        if reason is not None:
            raise PathRefused(f"interdit ({reason}) : {raw}")
        return root, resolved
