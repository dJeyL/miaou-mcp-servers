"""Outils `fs` en écriture : write, edit, move, delete (lot AY-2, spec § 5 ;
C6, C7). Fonctions synchrones, appelées sous `asyncio.to_thread`.

Chaque geste se fait en deux temps : `plan_*` (garde, lecture préalable,
contenu final, diff — sans rien écrire ; appelé par le résolveur pour la
question, puis de nouveau par le corps de l'outil), et `Plan.apply` (après
l'instantané). Lire avant d'écrire : un fichier existant ne s'écrase ou ne
s'édite qu'avec l'empreinte `expected_sha256` recopiée de l'en-tête de `read`,
et refusée si le fichier a changé depuis (C6, sans état côté serveur).

Écriture atomique (fichier temporaire dans le même dossier, puis
remplacement), mode du fichier préservé ; `edit` préserve BOM, encodage
(UTF-8 ou latin-1) et fins de ligne CRLF d'un fichier qui n'a qu'elles.
[choix] Un lien symbolique est suivi par `write`/`edit` (la garde juge sa
cible) et refusé à `move`/`delete`. [choix]
"""

from __future__ import annotations

import difflib
import errno
import hashlib
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass, field

from .fsops import FsError, READ_MAX_FILE_BYTES, is_binary
from .paths import PathGuard, Root, bare_repo_around, is_link, normalize_input, show
from .visible import crlf_lines, visible, visible_name

# Diff porté par le `_meta` du résultat et de la question (carte de MIAOU). [choix]
DIFF_CAP = 64_000
# Relecture S2-9 : `difflib` est quadratique (20 000 lignes répétitives :
# 0,65 s, ×4 par doublement) et tenait le GIL avant même la décision de mode.
# Le diff est calculé par `git diff --no-index` en sous-processus borné ;
# sans git, `difflib` jusqu'à `DIFFLIB_MAX_LINES` lignes, sinon rien.
DIFF_TIMEOUT_S = 10.0
DIFFLIB_MAX_LINES = 5_000
# Diff cité dans le message d'approbation (client générique). [choix]
MESSAGE_DIFF_CAP = 4_000
WRITE_MAX_BYTES = READ_MAX_FILE_BYTES
# Remplacements d'un même `edit` (liste `edits`), au plus. [choix]
EDITS_MAX = 50
# Relecture A4 : un NUL ferait passer le fichier pour binaire, et le diff de
# la question pour « fichier binaire : a → b octets » — script exécutable que
# l'humain n'aurait pas vu.
NUL_REFUSED = "caractère nul (U+0000) refusé : write et edit n'écrivent que du texte"


@dataclass
class Plan:
    """Un geste prêt à s'exécuter, et ce qu'en voit l'humain."""

    operation: str  # write, edit, move, delete
    roots: list[Root]
    paths: list[str]  # chemins résolus touchés
    summary: str  # texte court pour le modèle, au passé, sans le diff
    details: list[str]  # lignes du message d'approbation
    diff: str  # unifié, borné
    data: bytes | None = None
    mode: int | None = None
    target: str | None = None
    created_dirs: list[str] = field(default_factory=list)
    # État lu au plan, revérifié juste avant d'écrire : l'instantané peut durer
    # (jusqu'à 120 s), et un éditeur sauver entre-temps (relecture d'AY-2).
    before_sha: str | None = None  # None : fichier absent

    def meta(self) -> dict:
        return {"operation": self.operation, "paths": [show(p) for p in self.paths]}

    def card(self) -> dict:
        """Données de la carte d'approbation de MIAOU (B1), en plus de
        `meta()` : diff entier (borné à DIFF_CAP), empreintes avant/après
        (`None` : absent), taille après écriture, dossiers créés."""
        writes = self.operation in ("write", "edit")
        return {
            "diff": self.diff,
            "before_sha256": self.before_sha,
            "after_sha256": sha256(self.data or b"") if writes else None,
            "size": len(self.data or b"") if writes else None,
            "created_dirs": [show(d) for d in self.created_dirs],
        }

    def _recheck(self, path: str) -> None:
        current = _current_sha(path)
        if current != self.before_sha:
            if self.before_sha is None:
                raise FsError(f"{show(path)} est apparu entre-temps : rien n'a été écrit (le lire d'abord)")
            raise FsError(f"{show(path)} a changé entre-temps : rien n'a été écrit (le relire)")

    def apply(self) -> str:
        if self.operation in ("write", "edit"):
            path = self.paths[0]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._recheck(path)
            _atomic_write(path, self.data or b"", self.mode)
        elif self.operation == "move":
            source, target = self.paths
            os.makedirs(os.path.dirname(target), exist_ok=True)
            self._recheck(source)
            if os.path.lexists(target) and not _same_file(source, target):
                raise FsError(f"la cible existe désormais : {show(target)}")
            try:
                os.rename(source, target)
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                shutil.copy2(source, target)
                os.unlink(source)
        elif self.operation == "delete":
            self._recheck(self.paths[0])
            os.unlink(self.paths[0])
        return self.summary


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _umask() -> int:
    """Masque du processus, lu sans le changer durablement (`os.umask` ne se
    lit qu'en le posant) ; une fois, à l'import."""
    current = os.umask(0o022)
    os.umask(current)
    return current


# Mode d'un fichier CRÉÉ par `write` (relecture S2-8) : celui d'un `open`
# ordinaire, et non le 0600 du temporaire de `mkstemp`.
NEW_FILE_MODE = 0o666 & ~_umask()


def _atomic_write(path: str, data: bytes, mode: int | None) -> None:
    """`mode` : celui du fichier remplacé ; None = fichier neuf, `NEW_FILE_MODE`."""
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".miaou-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Mode posé APRÈS le remplacement : un temporaire en lecture seule ne se
    # remplace ni ne se supprime sous Windows (relecture d'AY-2).
    os.chmod(path, stat.S_IMODE(mode) if mode is not None else NEW_FILE_MODE)


def _current_sha(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except FileNotFoundError:
        return None


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _describe(data: bytes) -> str:
    return f"{len(data)} octets, sha256:{sha256(data)}"


def _text_of(data: bytes) -> str | None:
    # Le fichier entier, pas ses 8 premiers Kio : un NUL plus loin passait pour
    # du texte, et le diff le portait tel quel (relecture A4).
    if is_binary(data):
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _lines(text: str) -> list[str]:
    """Lignes coupées au seul `\n` : `splitlines` coupe aussi à `\r`, `\x0b`,
    `\x85`, U+2028…, qui doivent rester visibles dans la ligne (A4)."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _git_hunks(git: str, a: list[str], b: list[str]) -> list[str] | str:
    """Lignes de hunks (`@@` compris) de `git diff --no-index` entre `a` et
    `b`, chacune finie par `\n` ; la marque « pas de fin de ligne » de git
    est traduite. Texte d'une note si le diff n'a pas pu se calculer."""
    from .gitrun import GitFailed, run_git

    with tempfile.TemporaryDirectory(prefix="miaou-diff-") as tmp:
        paths = []
        for name, lines in (("a", a), ("b", b)):
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write("".join(lines).encode("utf-8", "surrogatepass"))
            paths.append(path)
        try:
            # `--text` : un `core.attributesFile` de l'utilisateur pourrait
            # déclarer le fichier binaire ; `--no-ext-diff`/`--no-textconv` :
            # rien de sa config ne s'exécute (comme `gitrun`).
            result = run_git(git, tmp, ["diff", "--no-index", "--text", "--no-color", "--no-ext-diff",
                                        "--no-textconv", "-U3", "--", *paths],
                             check=False, timeout=DIFF_TIMEOUT_S)
        except GitFailed as e:
            return f"(diff non calculé : {e})"
    if result.returncode not in (0, 1):
        return f"(diff non calculé : git diff a échoué, code {result.returncode})"
    out: list[str] = []
    started = False
    # Coupé au seul `\n`, comme `_lines` : `splitlines` recoupait une ligne
    # ajoutée à `\x0c`, `\x85`, U+2028 ou `\r` seul, et sa suite passait pour
    # une ligne de contexte ou une SUPPRESSION (seconde relecture, n° 1).
    for line in _lines(result.stdout.decode("utf-8", "surrogateescape")):
        if line.startswith("@@"):
            started = True
        if not started:
            continue
        if line.startswith("\\"):
            out.append("\\ Pas de fin de ligne\n")
            continue
        out.append(line if line.endswith("\n") else line + "\n")
    return out


def unified(before: bytes | None, after: bytes | None, label: str, cap: int = DIFF_CAP,
            git: str | None = None) -> str:
    """Diff unifié, borné à `cap` caractères (notice en dernière ligne).

    Relecture A4 : ce que l'humain approuve n'a rien d'invisible. Un fichier
    binaire remplacé par du texte donne le diff du texte entier, sous une
    ligne qui le dit (« remplace un fichier binaire de N octets ») ; un
    caractère de contrôle, de direction ou de largeur nulle est marqué
    (`visible`) ; des fins de ligne CRLF sont dites une fois, en tête, et
    retirées des lignes."""
    a = _text_of(before) if before is not None else ""
    b = _text_of(after) if after is not None else ""
    if b is None or (a is None and after is None):
        return f"(fichier binaire : {len(before or b'')} → {len(after or b'')} octets)"
    notes: list[str] = []
    if a is None:
        notes.append(f"(remplace un fichier binaire de {len(before or b'')} octets : diff contre un fichier vide)")
        a = ""
    a, crlf_a = crlf_lines(a)
    b, crlf_b = crlf_lines(b)
    if crlf_a or crlf_b:
        ends = (lambda crlf: "CRLF" if crlf else "LF")
        notes.append(f"(fins de ligne : {ends(crlf_a)} avant, {ends(crlf_b)} après ; non montrées dans les lignes)"
                     if crlf_a != crlf_b else "(fins de ligne CRLF, non montrées dans les lignes)")
    fromfile = visible_name(label) if before is not None else "/dev/null"
    tofile = visible_name(label) if after is not None else "/dev/null"
    a_lines, b_lines = _lines(a), _lines(b)
    if a_lines == b_lines:
        lines: list[str] = []
    elif git is not None:
        hunks = _git_hunks(git, a_lines, b_lines)
        if isinstance(hunks, str):
            notes.append(hunks)
            lines = []
        else:
            lines = [f"--- {fromfile}\n", f"+++ {tofile}\n", *hunks]
    elif len(a_lines) + len(b_lines) <= DIFFLIB_MAX_LINES:
        lines = list(difflib.unified_diff(a_lines, b_lines, fromfile=fromfile, tofile=tofile, n=3))
    else:
        notes.append(f"(diff non calculé sans git au-delà de {DIFFLIB_MAX_LINES} lignes)")
        lines = []
    out = [note + "\n" for note in notes]
    used = sum(len(n) for n in out)
    for line in lines:
        line = visible(line)
        if not line.endswith("\n"):
            line += "\n\\ Pas de fin de ligne\n"
        if used + len(line) > cap:
            out.append(f"[diff coupé à {cap} caractères]\n")
            break
        out.append(line)
        used += len(line)
    return "".join(out)


def _unresolved(guard: PathGuard, raw: str) -> str:
    path = normalize_input(raw)
    if not os.path.isabs(path) and len(guard.roots) == 1:
        path = os.path.join(guard.roots[0].path, path)
    return os.path.abspath(path)


def _existing(path: str, raw: str) -> tuple[bytes | None, os.stat_result | None]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        raise FsError(f"fichier illisible : {raw} ({e.strerror or e})") from None
    if stat.S_ISDIR(st.st_mode):
        raise FsError(f"est un dossier : {raw}")
    if not stat.S_ISREG(st.st_mode):
        raise FsError(f"pas un fichier ordinaire : {raw}")
    if st.st_size > WRITE_MAX_BYTES:
        raise FsError(f"fichier trop gros ({st.st_size} octets, plafond {WRITE_MAX_BYTES})")
    with open(path, "rb") as fh:
        return fh.read(), st


def _writable(path: str, st: os.stat_result, raw: str) -> None:
    """Fichier en lecture seule : refusé sous tous les OS (POSIX le
    remplacerait sans un mot, Windows refuse). [choix]"""
    if not (st.st_mode & stat.S_IWUSR):
        raise FsError(f"fichier en lecture seule : {raw}")


def _encode(text: str, encoding: str, raw: str) -> bytes:
    try:
        return text.encode(encoding)
    except UnicodeEncodeError:
        if encoding == "latin-1":
            raise FsError(f"{raw} est en latin-1 : new contient un caractère que latin-1 ne code pas") from None
        raise FsError("texte invalide (caractère de substitution isolé, U+D800 à U+DFFF)") from None


def _check_sha(current: bytes, expected: str | None, raw: str) -> None:
    if expected is None:
        raise FsError(
            f"{raw} existe : expected_sha256 requis, l'empreinte que donne l'en-tête de read "
            f"(lire le fichier avant de l'écrire)"
        )
    actual = sha256(current)
    given = expected.strip().lower()
    if given.startswith("sha256:"):
        given = given[len("sha256:"):]
    if given != actual:
        # Sans le sha actuel (relecture S2-10) : le citer laissait le modèle le
        # recopier sans relire le fichier, et l'écraser à l'aveugle (C6).
        raise FsError(f"{raw} a changé depuis la lecture : le relire (read) avant de l'écrire")


def _parents_to_create(guard: PathGuard, path: str) -> list[str]:
    created = []
    current = os.path.dirname(path)
    while not os.path.isdir(current):
        if os.path.lexists(current):
            raise FsError(f"un fichier occupe la place d'un dossier : {show(current)}")
        created.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return list(reversed(created))


def _no_bare_repo(root: Root, path: str, raw: str) -> None:
    """Refuse d'écrire dans un dépôt « bare » (dossier à `HEAD`, `objects/`,
    `refs/`, sans nom `.git`) ou de compléter cette forme : git y exécuterait
    une config et des hooks choisis par le modèle (O1 d'AY-3)."""
    repo = bare_repo_around(path, root.path)
    if repo is not None:
        raise FsError(f"dépôt git « bare » ({show(repo)}), réservé aux outils git : {raw}")


def plan_write(guard: PathGuard, raw: str, content: str, expected_sha256: str | None, git: str | None = None) -> Plan:
    if not isinstance(content, str):
        raise FsError("content : texte attendu")
    if "\x00" in content:
        raise FsError(NUL_REFUSED)
    root, path = guard.resolve(raw)
    _no_bare_repo(root, path, raw)
    data = _encode(content, "utf-8", raw)
    if len(data) > WRITE_MAX_BYTES:
        raise FsError(f"contenu trop gros ({len(data)} octets, plafond {WRITE_MAX_BYTES})")
    before, st = _existing(path, raw)
    if before is not None:
        _check_sha(before, expected_sha256, raw)
        _writable(path, st, raw)  # type: ignore[arg-type]
    elif expected_sha256 is not None:
        raise FsError(f"fichier introuvable : {raw} (expected_sha256 donné pour un fichier absent)")
    created = _parents_to_create(guard, path) if before is None else []
    verb = "Remplacé" if before is not None else "Créé"
    after_desc = _describe(data)
    details = [
        f"Opération : write ({'remplacer le fichier entier' if before is not None else 'créer le fichier'})",
        f"Fichier : {show(path)}",
    ]
    if before is not None:
        details.append(f"Avant : {_describe(before)}")
    details.append(f"Après : {after_desc}")
    if created:
        details.append("Dossiers créés : " + ", ".join(show(d) for d in created))
    return Plan(
        "write", [root], [path], f"{verb} {show(path)} — {after_desc}", details,
        unified(before, data, show(path), git=git), data=data, mode=st.st_mode if st else None, created_dirs=created,
        before_sha=sha256(before) if before is not None else None,
    )


def _edit_entries(edits: list) -> list[tuple[str, str, str]]:
    """(préfixe des refus, old, new) de chaque remplacement de `edits`, la
    seule forme de l'outil : même un passage unique est une liste d'une entrée
    (un `old`/`new` facultatif à côté laissait des modèles appeler sans rien,
    mesuré le 2026-12-19). Les refus nomment l'entrée."""
    if not isinstance(edits, list) or not edits:
        raise FsError("edits vide : au moins un remplacement {old, new}")
    if len(edits) > EDITS_MAX:
        raise FsError(f"edits : {len(edits)} remplacements, {EDITS_MAX} au plus par appel")
    out = []
    for i, e in enumerate(edits):
        o, n = (e.get("old"), e.get("new")) if isinstance(e, dict) else (getattr(e, "old", None), getattr(e, "new", None))
        out.append((f"edits[{i}] : ", o, n))
    for label, o, n in out:
        if not isinstance(o, str) or not isinstance(n, str):
            raise FsError(f"{label}old et new : texte attendu")
        if o == "":
            raise FsError(f"{label}old vide : write pour créer ou remplacer un fichier entier")
        if o == n:
            raise FsError(f"{label}old et new identiques : aucun changement")
        if "\x00" in n:
            raise FsError(label + NUL_REFUSED)
    return out


def plan_edit(guard: PathGuard, raw: str, edits: list, expected_sha256: str | None,
              git: str | None = None) -> Plan:
    entries = _edit_entries(edits)
    root, path = guard.resolve(raw)
    _no_bare_repo(root, path, raw)
    before, st = _existing(path, raw)
    if before is None:
        raise FsError(f"fichier introuvable : {raw}")
    _check_sha(before, expected_sha256, raw)
    _writable(path, st, raw)  # type: ignore[arg-type]
    if is_binary(before):  # le fichier entier (A4)
        raise FsError(f"fichier binaire : {raw} (edit ne s'applique qu'à un fichier texte)")
    bom = before.startswith(b"\xef\xbb\xbf")
    try:
        text = before.decode("utf-8-sig")
        encoding = "utf-8"
    except UnicodeDecodeError:
        # Sans les octets du BOM : décodés en latin-1, ils seraient réécrits
        # PUIS préfixés d'un second BOM (relecture d'AY-2).
        text = before[3:].decode("latin-1") if bom else before.decode("latin-1")
        encoding = "latin-1"
    crlf_only = "\r\n" in text and text.count("\n") == text.count("\r\n")
    if crlf_only:
        text = text.replace("\r\n", "\n")
        entries = [(label, o.replace("\r\n", "\n"), n.replace("\r\n", "\n")) for label, o, n in entries]
    # Chaque old est jugé contre le texte LU, jamais contre le résultat d'une
    # entrée précédente : c'est ce qui garde l'ancre (le modèle a lu ce qu'il
    # remplace). D'où le refus des chevauchements, qui n'ont pas d'ordre.
    spans: list[tuple[int, int, str, str]] = []
    for label, o, n in entries:
        count = text.count(o)
        if count == 0:
            hint = ""
            if "\t" in o and o.split("\t", 1)[0].strip().isdigit():
                hint = " (sans les numéros de ligne que read ajoute)"
            raise FsError(f"{label}old introuvable dans {raw}{hint} : recopier le texte exact du fichier"
                          + (" tel que lu, pas après les remplacements précédents" if len(entries) > 1 else ""))
        if count > 1:
            raise FsError(f"{label}old apparaît {count} fois dans {raw} : l'élargir pour qu'il soit unique")
        start = text.index(o)
        spans.append((start, start + len(o), n, label))
    spans.sort()
    for (s1, e1, _, l1), (s2, _e2, _, l2) in zip(spans, spans[1:]):
        if s2 < e1:
            raise FsError(f"{l1.rstrip(' :')} et {l2.rstrip(' :')} se chevauchent dans {raw} : "
                          "les réunir en une seule entrée")
    parts, at = [], 0
    for s, e, n, _ in spans:
        parts += [text[at:s], n]
        at = e
    result = "".join(parts) + text[at:]
    if crlf_only:
        result = result.replace("\n", "\r\n")
    data = _encode(result, encoding, raw)
    if bom:
        data = b"\xef\xbb\xbf" + data
    desc = _describe(data)
    details = [
        "Opération : edit (remplacement exact d'un passage)" if len(entries) == 1
        else f"Opération : edit (remplacement exact de {len(entries)} passages)",
        f"Fichier : {show(path)}",
        f"Avant : {_describe(before)}",
        f"Après : {desc}",
    ]
    return Plan(
        "edit", [root], [path], f"Modifié {show(path)} — {desc}", details,
        unified(before, data, show(path), git=git), data=data, mode=st.st_mode if st else None,
        before_sha=sha256(before),
    )


def _plain_file(guard: PathGuard, raw: str) -> tuple[Root, str, bytes]:
    root, path = guard.resolve(raw)
    _no_bare_repo(root, path, raw)
    if is_link(_unresolved(guard, raw)):
        raise FsError(f"lien symbolique : {raw} (move et delete ne s'appliquent qu'à un fichier)")
    data, _ = _existing(path, raw)
    if data is None:
        raise FsError(f"fichier introuvable : {raw}")
    return root, path, data


def plan_move(guard: PathGuard, source: str, target: str, git: str | None = None) -> Plan:
    src_root, src, data = _plain_file(guard, source)
    dst_root, dst = guard.resolve(target)
    _no_bare_repo(dst_root, dst, target)
    if os.path.lexists(dst) and not _same_file(src, dst):
        raise FsError(f"la cible existe : {target} (delete d'abord, ou une autre cible)")
    if os.path.isdir(dst):
        raise FsError(f"la cible est un dossier : {target} (donner le chemin du fichier)")
    created = _parents_to_create(guard, dst)
    details = [
        "Opération : move (déplacer ou renommer un fichier)",
        f"Fichier : {show(src)} ({_describe(data)})",
        f"Vers : {show(dst)}",
    ]
    if created:
        details.append("Dossiers créés : " + ", ".join(show(d) for d in created))
    return Plan(
        "move", [src_root, dst_root], [src, dst], f"Déplacé {show(src)} → {show(dst)}", details,
        f"renommé {show(src)} → {show(dst)}\n", created_dirs=created, before_sha=sha256(data),
    )


def plan_delete(guard: PathGuard, raw: str, git: str | None = None) -> Plan:
    root, path, data = _plain_file(guard, raw)
    details = [
        "Opération : delete (supprimer un fichier)",
        f"Fichier : {show(path)} ({_describe(data)})",
    ]
    return Plan("delete", [root], [path], f"Supprimé {show(path)}", details, unified(data, None, show(path), git=git),
                before_sha=sha256(data))


def message(plan: Plan) -> str:
    """Message autoportant de la question (C3) : ce que l'humain approuve."""
    diff = plan.diff
    if len(diff) > MESSAGE_DIFF_CAP:
        diff = diff[:MESSAGE_DIFF_CAP].rsplit("\n", 1)[0] + f"\n[diff coupé à {MESSAGE_DIFF_CAP} caractères]"
    head = "Les outils `local` demandent l'autorisation de modifier un fichier de l'ordinateur."
    # Un nom de fichier à saut de ligne ajoutait de fausses lignes (A5).
    parts = [head, *[visible_name(d) for d in plan.details]]
    if diff.strip() and plan.operation != "move":
        parts += ["Différences :", diff.rstrip("\n")]
    return "\n".join(parts)


__all__ = ["Plan", "plan_write", "plan_edit", "plan_move", "plan_delete", "message", "unified", "sha256"]
