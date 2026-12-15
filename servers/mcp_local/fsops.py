"""Outils `fs` en lecture : list, glob, grep, read. Fonctions synchrones,
appelées par le serveur sous `asyncio.to_thread`.

Liste des fichiers : dans un dépôt git, celle de `git ls-files -co
--exclude-standard` (le `.gitignore` appliqué par git lui-même) ; hors dépôt,
ou avec `include_ignored`, un parcours du disque. `.git` n'apparaît jamais ;
les fichiers cachés, si.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .gitrun import GitFailed, run_git
from .paths import PathGuard, PathRefused, has_git_component, is_link, realpath, show

READ_CAP = int(os.environ.get("MIAOU_LOCAL_READ_CAP", "20000"))
LIST_CAP = int(os.environ.get("MIAOU_LOCAL_LIST_CAP", "500"))
GREP_CAP = int(os.environ.get("MIAOU_LOCAL_GREP_CAP", "200"))

MAX_DEPTH = 5
MAX_CONTEXT = 5
GREP_MAX_FILE_BYTES = 2 * 1024 * 1024
IMAGE_MAX_BYTES = 2 * 1024 * 1024
# Au-delà, `read` refuse (le fichier serait lu en entier pour être décodé et
# empreinté) : grep y cherche. [choix]
READ_MAX_FILE_BYTES = 32 * 1024 * 1024
# Parcours du disque hors dépôt : borne du nombre de fichiers vus. [choix]
SCAN_MAX_FILES = 100_000
# Ligne de grep rendue au plus sur tant de caractères. [choix]
GREP_LINE_MAX = 400

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


class FsError(Exception):
    """Refus ou échec adressé au modèle."""


@dataclass
class FileList:
    """Chemins relatifs (séparateur `/`) sous `base`."""

    base: str
    files: list[str]
    dirs: set[str] = field(default_factory=set)
    truncated: bool = False
    source: str = "disque"


def iso_mtime(st: os.stat_result) -> str:
    return datetime.fromtimestamp(st.st_mtime, timezone.utc).astimezone().isoformat(timespec="seconds")


def is_binary(head: bytes) -> bool:
    return b"\x00" in head


def image_format(data: bytes) -> str | None:
    for magic, fmt in _IMAGE_MAGIC:
        if data.startswith(magic):
            return fmt
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


# ---------------------------------------------------------------------------
# Motifs
# ---------------------------------------------------------------------------


def glob_to_regex(pattern: str, case_insensitive: bool) -> re.Pattern[str]:
    """`**` : zéro ou plusieurs dossiers ; `*` et `?` : hors `/` ; `[…]` :
    classe (`[!…]` en négation)."""
    out = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i : i + 2] == "**":
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pattern.find("]", i + 2 if pattern[i + 1 : i + 2] in ("!", "]") else i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("(?s:" + "".join(out) + r")\Z", re.IGNORECASE if case_insensitive else 0)


# Plafond d'un motif de glob (relecture A7). [choix]
GLOB_PATTERN_CAP = 1024

# Jetons du motif (relecture A7).
_LIT, _ONE, _CLASS, _STAR, _ANY, _DIRS = range(6)

# Seconde relecture, n° 5 : linéaire ne veut pas dire borné. `"**/"*340+"x"`
# coûtait 6,3 ms par chemin (340 états actifs à chaque caractère), soit des
# minutes de CPU dans le proxy sur 100 000 fichiers. Jokers consécutifs
# fusionnés (`_merge_wildcards`), puis plafond de jokers, puis budget de
# temps du filtrage. [choix]
GLOB_WILDCARD_CAP = 32
GLOB_FILTER_BUDGET_S = 20.0
_WILD = (_STAR, _ANY, _DIRS)


def _merge_wildcards(tokens: list[tuple[int, Any]]) -> list[tuple[int, Any]]:
    """Fusionne deux jokers voisins quand leur suite équivaut à un seul :
    même genre (`[^/]*[^/]*` = `[^/]*`, `(?:.*/)?(?:.*/)?` = `(?:.*/)?`,
    `.*.*` = `.*`), ou `**` nu à côté de `*` ou de `**/` (`.*` absorbe
    l'autre). `*` à côté de `**/` ne se réduit pas (`[^/]*(?:.*/)?` ne
    reconnaît pas `a/b`). Sémantique vérifiée en propriété contre
    `glob_to_regex`."""
    out: list[tuple[int, Any]] = []
    for token in tokens:
        if out and token[0] in _WILD and out[-1][0] in _WILD:
            a, b = out[-1][0], token[0]
            if a == b:
                continue
            if _ANY in (a, b):
                out[-1] = (_ANY, None)
                continue
        out.append(token)
    return out


def _glob_tokens(pattern: str, case_insensitive: bool) -> list[tuple[int, Any]]:
    """Même lecture que `glob_to_regex`, en jetons. Une classe `[…]` garde sa
    sémantique exacte : compilée seule, elle ne juge qu'UN caractère (aucun
    retour arrière possible)."""
    flags = re.IGNORECASE if case_insensitive else 0
    tokens: list[tuple[int, Any]] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i : i + 2] == "**":
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                    tokens.append((_DIRS, None))  # (?:.*/)?
                else:
                    tokens.append((_ANY, None))  # .*
                continue
            tokens.append((_STAR, None))  # [^/]*
        elif c == "?":
            tokens.append((_ONE, None))  # [^/]
        elif c == "[":
            j = pattern.find("]", i + 2 if pattern[i + 1 : i + 2] in ("!", "]") else i + 1)
            if j == -1:
                tokens.append((_LIT, re.compile(re.escape(c), flags) if case_insensitive else c))
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                tokens.append((_CLASS, re.compile("(?s:[" + body.replace("\\", "\\\\") + "])", flags)))
                i = j
        else:
            tokens.append((_LIT, re.compile(re.escape(c), flags) if case_insensitive else c))
        i += 1
    return tokens


def _step_one(kind: int, arg: Any, ch: str) -> bool:
    if kind == _LIT:
        return ch == arg if isinstance(arg, str) else arg.fullmatch(ch) is not None
    if kind == _ONE:
        return ch != "/"
    return arg.fullmatch(ch) is not None  # _CLASS


class Matcher:
    """Motif sans `/` : comparé au nom du fichier, à toute profondeur ; avec
    `/` : au chemin relatif entier. Même règle pour `glob` et le filtre de
    `grep`. [choix]

    Relecture A7 : le motif vient du modèle et le parcours tourne DANS le
    processus du proxy. L'expression régulière de `glob_to_regex` y retournait
    en arrière de façon exponentielle (`"*a"*10 + "b"` sur 40 caractères :
    12 s, le double à chaque `*`) et gelait le proxy entier, en lecture seule
    et sans question. Le motif est donc lu en jetons et simulé comme un
    automate (ensemble d'états, un pas par caractère) : temps linéaire en
    longueur du nom × longueur du motif. `glob_to_regex` reste la référence
    de sémantique (test de propriété)."""

    def __init__(self, pattern: str, case_insensitive: bool) -> None:
        if not pattern or not isinstance(pattern, str):
            raise FsError("motif vide")
        if len(pattern) > GLOB_PATTERN_CAP:
            raise FsError(f"motif trop long ({len(pattern)} caractères, plafond {GLOB_PATTERN_CAP})")
        if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern) or "\\" in pattern:
            raise FsError(
                "motif relatif attendu, avec des / (le dossier de départ se donne par path)"
            )
        self.on_name = "/" not in pattern
        try:
            self.tokens = _merge_wildcards(_glob_tokens(pattern, case_insensitive))
        except re.error as e:
            raise FsError(f"motif invalide : {pattern} ({e})") from None
        wild = sum(1 for kind, _ in self.tokens if kind in _WILD)
        if wild > GLOB_WILDCARD_CAP:
            raise FsError(f"motif à trop de jokers ({wild} après fusion des voisins, plafond {GLOB_WILDCARD_CAP})")

    def _closure(self, states: set[int]) -> set[int]:
        """États 2k (avant le jeton k) et 2k+1 (dans le `.*` d'un `**/`) ; un
        jeton qui accepte le vide laisse passer au suivant."""
        out = set()
        stack = list(states)
        while stack:
            s = stack.pop()
            if s in out:
                continue
            out.add(s)
            k = s // 2
            if s % 2 == 0 and k < len(self.tokens) and self.tokens[k][0] in (_STAR, _ANY, _DIRS):
                stack.append(2 * (k + 1))
        return out

    def matches(self, rel: str) -> bool:
        target = rel.rsplit("/", 1)[-1] if self.on_name else rel
        tokens = self.tokens
        end = 2 * len(tokens)
        states = self._closure({0})
        for ch in target:
            nxt: set[int] = set()
            for s in states:
                k = s // 2
                if k >= len(tokens):
                    continue
                kind, arg = tokens[k]
                if s % 2 == 1:  # dans le `.*` de `**/`
                    nxt.add(s)
                    if ch == "/":
                        nxt.add(2 * (k + 1))
                elif kind == _STAR:
                    if ch != "/":
                        nxt.add(s)
                elif kind == _ANY:
                    nxt.add(s)
                elif kind == _DIRS:
                    nxt.add(s + 1)
                    if ch == "/":
                        nxt.add(2 * (k + 1))
                elif _step_one(kind, arg, ch):
                    nxt.add(2 * (k + 1))
            if not nxt:
                return False
            states = self._closure(nxt)
        return end in states


# ---------------------------------------------------------------------------
# Liste des fichiers
# ---------------------------------------------------------------------------


def _in_repo(git: str | None, directory: str) -> bool:
    if git is None:
        return False
    try:
        result = run_git(git, directory, ["rev-parse", "--is-inside-work-tree"], check=False, timeout=10)
    except GitFailed:
        return False
    return result.returncode == 0 and result.stdout.strip() == b"true"


def _git_files(git: str, directory: str) -> FileList:
    result = run_git(git, directory, ["ls-files", "-z", "-c", "-o", "--exclude-standard"])
    files: list[str] = []
    dirs: set[str] = set()
    seen: set[str] = set()
    for item in result.stdout.split(b"\x00"):
        if not item:
            continue
        rel = item.decode("utf-8", errors="surrogateescape")
        if rel.endswith("/"):  # dépôt imbriqué non suivi
            dirs.add(rel.rstrip("/"))
            continue
        if rel in seen:
            continue
        seen.add(rel)
        if has_git_component(rel):
            continue
        if not os.path.lexists(os.path.join(directory, *rel.split("/"))):
            continue  # suivi mais supprimé de l'arbre de travail
        if os.path.isdir(os.path.join(directory, *rel.split("/"))) and not os.path.islink(
            os.path.join(directory, *rel.split("/"))
        ):
            dirs.add(rel)  # sous-module : listé, pas parcouru
            continue
        files.append(rel)
    return FileList(directory, files, dirs, source="git, .gitignore appliqué")


def _walk_files(directory: str, max_depth: int | None) -> FileList:
    files: list[str] = []
    dirs: set[str] = set()
    truncated = False
    base_depth = directory.rstrip(os.sep).count(os.sep)
    for current, subdirs, names in os.walk(directory, followlinks=False):
        rel_dir = os.path.relpath(current, directory)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        depth = current.rstrip(os.sep).count(os.sep) - base_depth
        kept = []
        for name in subdirs:
            if name.casefold() == ".git":
                continue
            full = os.path.join(current, name)
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if is_link(full):
                files.append(rel)  # lien ou jonction vers un dossier : entrée, jamais suivie
                continue
            dirs.add(rel)
            kept.append(name)
        subdirs[:] = sorted(kept) if max_depth is None or depth + 1 < max_depth else []
        for name in names:
            if name.casefold() == ".git":
                continue  # fichier .git d'un sous-module ou d'un worktree
            files.append(f"{rel_dir}/{name}" if rel_dir else name)
        if len(files) > SCAN_MAX_FILES:
            truncated = True
            break
    return FileList(directory, files, dirs, truncated=truncated)


def _ignored_by_git(git: str, directory: str) -> bool:
    """Le dossier lui-même est ignoré (`node_modules` demandé nommément) : la
    liste de git y serait vide, ce qui mentirait."""
    parent, name = os.path.split(directory.rstrip("/\\"))
    if not name or not _in_repo(git, parent):
        return False
    try:
        # Depuis le parent : `check-ignore .` ne voit pas une règle de dossier.
        result = run_git(
            git, parent, ["check-ignore", "-q", "--", name + "/"], check=False, timeout=10, literal=False
        )
    except GitFailed:
        return False
    return result.returncode == 0


def _drop_escaping(guard: PathGuard, listing: FileList) -> FileList:
    """Retire ce qui vit sous un dossier dont le chemin RÉSOLU sort des
    racines ou tombe dans un interdit (jonction que git ou le parcours aurait
    traversée) : un nom ne doit pas fuiter plus qu'un contenu. Jugé une fois
    par dossier."""
    verdicts: dict[str, bool] = {"": True}

    def ok(rel_dir: str) -> bool:
        if rel_dir not in verdicts:
            try:
                target = realpath(_join(listing.base, rel_dir))
                verdicts[rel_dir] = guard.check_resolved(target) is None
            except OSError:
                verdicts[rel_dir] = False
        return verdicts[rel_dir]

    def keep(rel: str) -> bool:
        # Le dossier parent jugé résolu, l'entrée elle-même jugée sur son nom :
        # un interdit (`.netrc`, `deny`) n'apparaît pas même par son nom.
        return ok(rel.rsplit("/", 1)[0] if "/" in rel else "") and guard.denial(_join(listing.base, rel)) is None

    listing.files = [r for r in listing.files if keep(r)]
    listing.dirs = {d for d in listing.dirs if keep(d)}
    return listing


def list_files(
    git: str | None,
    directory: str,
    include_ignored: bool,
    max_depth: int | None = None,
    guard: PathGuard | None = None,
) -> FileList:
    listing = _list_files(git, directory, include_ignored, max_depth)
    return _drop_escaping(guard, listing) if guard is not None else listing


def _list_files(git: str | None, directory: str, include_ignored: bool, max_depth: int | None = None) -> FileList:
    if not include_ignored and _in_repo(git, directory):
        if _ignored_by_git(git, directory):  # type: ignore[arg-type]
            listing = _walk_files(directory, max_depth)
            listing.source = "disque, dossier ignoré par git"
            return listing
        try:
            return _git_files(git, directory)  # type: ignore[arg-type]
        except GitFailed:
            pass
    return _walk_files(directory, max_depth)


def _join(base: str, rel: str) -> str:
    return os.path.join(base, *rel.split("/"))


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _entry_line(guard: PathGuard, full: str, is_dir: bool) -> str:
    try:
        st = os.lstat(full)
    except OSError:
        return f"?  {show(full)} (illisible)"
    if is_link(full):
        try:
            reason = guard.check_resolved(realpath(full))
        except OSError:
            reason = "hors des racines"
        if reason is not None:
            tag = "→ hors des racines" if reason == "hors des racines" else f"→ interdit ({reason})"
            return f"l  {iso_mtime(st)}  -  {show(full)} {tag}"
        try:
            st = os.stat(full)
        except OSError:
            return f"l  {iso_mtime(os.lstat(full))}  -  {show(full)} → cible absente"
        is_dir = stat.S_ISDIR(st.st_mode)
        kind = "l"
    else:
        is_dir = stat.S_ISDIR(st.st_mode)
        kind = "d" if is_dir else "f"
    size = "-" if is_dir else str(st.st_size)
    suffix = "/" if is_dir else ""
    return f"{kind}  {iso_mtime(st)}  {size}  {show(full)}{suffix}"


def _sort_key(rel: str, dirs: set[str]) -> tuple:
    parts = rel.split("/")
    key = []
    for i, part in enumerate(parts):
        prefix = "/".join(parts[: i + 1])
        is_dir = i < len(parts) - 1 or prefix in dirs
        key.append((0 if is_dir else 1, part.casefold(), part))
    return tuple(key)


def fs_list(guard: PathGuard, git: str | None, raw: str, depth: int = 1, include_ignored: bool = False) -> str:
    _, directory = guard.resolve(raw)
    if not os.path.isdir(directory):
        raise FsError(f"pas un dossier : {raw} (read pour un fichier)")
    depth = max(1, min(int(depth), MAX_DEPTH))
    listing = list_files(git, directory, include_ignored, max_depth=depth, guard=guard)
    entries: set[str] = set()
    dirs: set[str] = set()
    for rel in listing.files:
        parts = rel.split("/")
        for k in range(1, min(len(parts), depth + 1)):
            dirs.add("/".join(parts[:k]))
        if len(parts) <= depth:
            entries.add(rel)
    for rel in listing.dirs:
        parts = rel.split("/")
        for k in range(1, min(len(parts), depth) + 1):
            dirs.add("/".join(parts[:k]))
    entries |= dirs
    ordered = sorted(entries, key=lambda r: _sort_key(r, dirs))
    total = len(ordered)
    shown = ordered[:LIST_CAP]
    lines = [f"{show(directory)}/ — {total} entrée{'s' if total != 1 else ''} (profondeur {depth}, liste : {listing.source})"]
    for rel in shown:
        lines.append(_entry_line(guard, _join(directory, rel), rel in dirs))
    if total > LIST_CAP:
        lines.append(
            f"[{total - LIST_CAP} entrées omises (plafond {LIST_CAP}) : préciser path ou réduire depth]"
        )
    if listing.truncated:
        lines.append(f"[parcours arrêté après {SCAN_MAX_FILES} fichiers : préciser path]")
    if not ordered:
        lines.append("(dossier vide)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# glob
# ---------------------------------------------------------------------------


class _FilterBudget:
    """Borne le filtrage d'une liste par un motif (n° 5) : au-delà de
    `GLOB_FILTER_BUDGET_S`, refus qui dit quoi faire, plutôt qu'un fil qui
    tient le GIL du proxy des minutes. Horloge lue tous les 256 chemins."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + GLOB_FILTER_BUDGET_S
        self.count = 0

    def tick(self) -> None:
        self.count += 1
        if self.count % 256 == 0 and time.monotonic() > self.deadline:
            raise FsError(f"filtrage par le motif arrêté après {GLOB_FILTER_BUDGET_S:g} s "
                          f"({self.count} chemins) : préciser path ou simplifier le motif")


def fs_glob(guard: PathGuard, git: str | None, pattern: str, raw: str | None, include_ignored: bool = False) -> str:
    directories = _start_dirs(guard, raw)
    matcher = Matcher(pattern, guard.case_insensitive)
    found: list[tuple[float, str]] = []
    truncated = False
    budget = _FilterBudget()
    for directory in directories:
        listing = list_files(git, directory, include_ignored, guard=guard)
        truncated = truncated or listing.truncated
        for rel in listing.files:
            budget.tick()
            if not matcher.matches(rel):
                continue
            full = _join(directory, rel)
            try:
                mtime = os.lstat(full).st_mtime
            except OSError:
                continue
            found.append((mtime, full))
    found.sort(key=lambda item: (-item[0], item[1]))
    total = len(found)
    where = ", ".join(f"{show(d)}/" for d in directories)
    lines = [f"{total} fichier{'s' if total != 1 else ''} pour « {pattern} » sous {where} (le plus récent d'abord)"]
    lines += [show(full) for _, full in found[:LIST_CAP]]
    if total > LIST_CAP:
        lines.append(f"[{total - LIST_CAP} fichiers omis (plafond {LIST_CAP}) : préciser le motif ou path]")
    if truncated:
        lines.append(f"[parcours arrêté après {SCAN_MAX_FILES} fichiers : préciser path]")
    return "\n".join(lines)


def _start_dirs(guard: PathGuard, raw: str | None) -> list[str]:
    """Dossiers où chercher. `path` absent = toutes les racines (les racines ne
    s'imbriquent pas : aucun fichier vu deux fois). Avec plusieurs racines, un
    refus « path requis » faisait boucler deepseek, qui rappelait `glob` sans
    `path` 16 à 20 fois (banc AY-2, 2026-12-12). Les chemins rendus sont absolus :
    le modèle sait de quelle racine vient chaque résultat."""
    if raw is None or raw == "":
        return [r.path for r in guard.roots]
    _, directory = guard.resolve(raw)
    return [directory]


# ---------------------------------------------------------------------------
# grep
# ---------------------------------------------------------------------------


def _decode(data: bytes) -> tuple[str, str | None]:
    """Texte et note d'encodage (None si UTF-8)."""
    try:
        text = data.decode("utf-8-sig")
        return text, None
    except UnicodeDecodeError:
        return data.decode("latin-1"), "décodé en latin-1 (pas de l'UTF-8 valide)"


GREP_TIMEOUT_S = float(os.environ.get("MIAOU_LOCAL_GREP_TIMEOUT_S", "20"))
_GREPCORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "grepcore.py")


def _run_grepcore(job: dict) -> dict:
    """La recherche dans un processus à part, tué à l'échéance (cf.
    grepcore.py : une regex catastrophique garde le GIL). Interpréteur de
    base, isolé (`-I`) : grepcore n'importe que la bibliothèque standard, et
    sous Windows le lanceur du venv n'est pas interposé entre nous et lui."""
    import json
    import subprocess
    import sys

    python = getattr(sys, "_base_executable", None) or sys.executable
    try:
        proc = subprocess.run(
            [python, "-I", _GREPCORE],
            input=json.dumps(job).encode("ascii"),
            capture_output=True,
            timeout=GREP_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise FsError(
            f"grep interrompu après {GREP_TIMEOUT_S:g} s (expression trop coûteuse, ou trop de "
            f"fichiers) : préciser path ou glob, simplifier le motif, ou fixed"
        ) from None
    except OSError as e:
        raise FsError(f"grep n'a pas pu démarrer ({e.strerror or e})") from None
    if proc.returncode != 0:
        last = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["?"]
        raise FsError(f"grep en échec : {last[0]}")
    return json.loads(proc.stdout.decode("ascii"))


def fs_grep(
    guard: PathGuard,
    git: str | None,
    pattern: str,
    raw: str | None,
    glob: str | None = None,
    fixed: bool = False,
    ignore_case: bool = False,
    context: int = 0,
    include_ignored: bool = False,
) -> str:
    if not isinstance(pattern, str) or pattern == "":
        raise FsError("motif vide")
    source = re.escape(pattern) if fixed else pattern
    flags = re.IGNORECASE if ignore_case else 0
    try:
        re.compile(source, flags)  # erreur de syntaxe dite ici, sans processus
    except re.error as e:
        raise FsError(f"expression régulière invalide : {e}") from None
    context = max(0, min(int(context), MAX_CONTEXT))
    matcher = Matcher(glob, guard.case_insensitive) if glob else None

    candidates = []
    truncated_scan = False
    for start in _start_dirs(guard, raw):
        if os.path.isfile(start):
            candidates.append(start)
            continue
        listing = list_files(git, start, include_ignored, guard=guard)
        truncated_scan = truncated_scan or listing.truncated
        budget = _FilterBudget()
        candidates += [
            _join(start, rel) for rel in sorted(listing.files)
            if matcher is None or (budget.tick() or matcher.matches(rel))
        ]
    files = []
    refused = 0
    for full in candidates:
        try:
            bad = guard.check_resolved(realpath(full)) is not None
        except OSError:
            bad = True
        if bad:  # lien, ou fichier sous une jonction : jugé sur sa cible
            refused += 1
            continue
        files.append([full, show(full)])

    found = _run_grepcore({
        "pattern": source, "flags": flags, "context": context, "files": files,
        "grep_cap": GREP_CAP, "max_bytes": GREP_MAX_FILE_BYTES, "line_max": GREP_LINE_MAX,
    })
    matches, files_with = found["matches"], found["files_with"]
    skipped = found["skipped"]
    body = "\n".join(found["lines"])
    notes = []
    if len(body) > READ_CAP:
        body = body[:READ_CAP].rsplit("\n", 1)[0]
        notes.append(f"sortie coupée au plafond de {READ_CAP} caractères : préciser path, glob ou le motif")
    if found["capped"]:
        notes.append(f"arrêt à {GREP_CAP} correspondances (plafond) : préciser path, glob ou le motif")
    if skipped["binary"]:
        notes.append(f"{skipped['binary']} fichier(s) binaire(s) ignoré(s)")
    if skipped["big"]:
        notes.append(f"{skipped['big']} fichier(s) de plus de {GREP_MAX_FILE_BYTES // (1024 * 1024)} Mio ignoré(s)")
    if skipped["other"] + refused:
        notes.append(f"{skipped['other'] + refused} fichier(s) illisible(s) ou hors des racines ignoré(s)")
    if truncated_scan:
        notes.append(f"parcours arrêté après {SCAN_MAX_FILES} fichiers : préciser path")
    head = f"{matches} correspondance{'s' if matches != 1 else ''} dans {files_with} fichier{'s' if files_with != 1 else ''}"
    parts = [head]
    if body:
        parts.append(body)
    parts += [f"[{note}]" for note in notes]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


@dataclass
class ReadResult:
    text: str
    image: tuple[bytes, str] | None = None


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def number_lines(
    lines: list[str], line_start: int | None, line_end: int | None, cap: int | None = None
) -> tuple[str, list[str]]:
    """Fenêtre numérotée (`N\\t` en tête), plafonnée à `cap` caractères : la
    plage déplace la fenêtre, elle ne lève pas le plafond. Rend le texte et
    les notices."""
    if cap is None:
        cap = READ_CAP
    total = len(lines)
    notes: list[str] = []
    if total == 0:
        return "", notes
    start = 1 if line_start is None else max(1, int(line_start))
    end = total if line_end is None else min(total, int(line_end))
    if start > total:
        notes.append(f"line_start={start} au-delà de la dernière ligne ({total})")
        return "", notes
    if end < start:
        notes.append(f"plage vide (line_end={end} < line_start={start})")
        return "", notes
    out: list[str] = []
    used = 0
    for n in range(start, end + 1):
        line = f"{n}\t{lines[n - 1]}"
        if used + len(line) + 1 > cap:
            if not out:
                out.append(line[:cap])
                notes.append(
                    f"ligne {n} coupée à {cap} caractères (plus longue que le plafond) ; "
                    f"grep pour y chercher, suite à line_start={n + 1}"
                    if n < end
                    else f"ligne {n} coupée à {cap} caractères (plus longue que le plafond) ; grep pour y chercher"
                )
            else:
                notes.append(f"sortie tronquée au plafond de {cap} caractères : reprendre à line_start={n}")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out), notes


def fs_read(guard: PathGuard, raw: str, line_start: int | None = None, line_end: int | None = None) -> ReadResult:
    _, path = guard.resolve(raw)
    if os.path.isdir(path):
        raise FsError(f"est un dossier : {raw} (list pour son contenu)")
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise FsError(f"fichier introuvable : {raw}") from None
    except OSError as e:
        raise FsError(f"fichier illisible : {raw} ({e.strerror or e})") from None
    if not stat.S_ISREG(st.st_mode):
        raise FsError(f"pas un fichier ordinaire : {raw}")
    if st.st_size > READ_MAX_FILE_BYTES:
        raise FsError(
            f"fichier trop gros pour read ({st.st_size} octets, plafond {READ_MAX_FILE_BYTES}) : "
            f"grep pour y chercher"
        )
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as e:
        raise FsError(f"fichier illisible : {raw} ({e.strerror or e})") from None
    digest = hashlib.sha256(data).hexdigest()
    head = f"{show(path)} — {len(data)} octets"
    if is_binary(data[:8192]):
        fmt = image_format(data)
        if fmt is not None and len(data) <= IMAGE_MAX_BYTES:
            return ReadResult(f"{head}, image {fmt}, sha256:{digest}", (data, fmt))
        if fmt is not None:
            raise FsError(
                f"image {fmt} de {len(data)} octets, au-delà de {IMAGE_MAX_BYTES} : non rendue"
            )
        import mimetypes

        kind = mimetypes.guess_type(path)[0] or "type inconnu"
        raise FsError(f"fichier binaire ({kind}, {len(data)} octets) : non lisible en texte")
    text, note = _decode(data)
    crlf = "\r\n" in text
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if crlf:
        lines = [line[:-1] if line.endswith("\r") else line for line in lines]
    body, notes = number_lines(lines, line_start, line_end)
    header = f"{head}, {len(lines)} ligne{'s' if len(lines) != 1 else ''}, sha256:{digest}"
    extras = []
    if note:
        extras.append(note)
    if data.startswith(b"\xef\xbb\xbf"):
        extras.append("BOM UTF-8 retiré")
    if crlf:
        extras.append("fins de ligne CRLF")
    if extras:
        header += " (" + ", ".join(extras) + ")"
    parts = [header]
    if not lines:
        parts.append("(fichier vide)")
    elif body:
        parts.append(body)
    parts += [f"[{n}]" for n in notes]
    return ReadResult("\n".join(parts))


__all__ = [
    "FsError",
    "PathRefused",
    "READ_CAP",
    "LIST_CAP",
    "GREP_CAP",
    "fs_list",
    "fs_glob",
    "fs_grep",
    "fs_read",
    "number_lines",
    "sha256_file",
]
