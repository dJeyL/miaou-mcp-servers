"""Instantanés avant écriture, et leur restauration (lot AY-2, spec § 7 ;
AY-h, S3, Q3, Q8, R3, C7, C10).

Dans un dépôt : instantané de l'arbre de travail ENTIER par un index
temporaire (`read-tree HEAD`, `add -A`, `write-tree`, `commit-tree -p HEAD`,
`update-ref`), sans toucher à l'index, au stash ni à HEAD de l'utilisateur.
Ref `refs/miaou/checkpoints/<conversation>/<n>` dans `.git` (Q3).
Dédoublonné : un arbre identique au dernier instantané de la conversation
n'en crée pas de nouveau (S3-5). Filtres `clean` de l'utilisateur gardés,
`core.fsmonitor` neutralisé (Q8). Les ignorés n'y sont pas (S3-3) : un
fichier ignoré que l'outil va toucher est AUSSI copié hors du dépôt. [choix]

Hors dépôt (ou dépôt qui commence au-dessus des racines, qu'un instantané
entier déborderait) : copie de l'état antérieur des fichiers touchés sous
`<clone>/state/local/copies/<conversation>/<id>/` (l'inprocess ne connaît pas
le `state/` du proxy). [choix]

Ménage (R3) : refs et copies de plus de `checkpoint_days` jours (30) supprimées
au démarrage puis toutes les 24 h, et au plus `MAX_PER_CONVERSATION` (200)
instantanés par conversation et par dépôt, les plus anciens partant d'abord ;
les objets suivent le `gc` de l'utilisateur.

Jeton rendu à MIAOU (`_meta["miaou/local"]["checkpoint"]`, C7) : opaque,
`v1.` + base64url d'une liste d'éléments `{"git": dépôt, "ref": ref}` ou
`{"copy": "<conversation>/<id>"}`. `restore` le revalide entièrement (dépôt
dans une racine, ref sous `refs/miaou/checkpoints/`, chemins par la garde) :
c'est une entrée du client. [choix]
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .gitrun import GitFailed, run_git, text
from .paths import PathGuard, PathRefused, has_git_component, is_within, realpath, rel_within, show

REF_PREFIX = "refs/miaou/checkpoints/"
MAX_PER_CONVERSATION = 200
DEFAULT_DAYS = 30
PRUNE_PERIOD_S = 24 * 3600
SNAPSHOT_TIMEOUT_S = 120.0
# Identité des commits d'instantané : sans elle, `commit-tree` échoue chez un
# utilisateur sans user.name. Jamais visible sur une branche. [choix]
_IDENTITY = {
    "GIT_AUTHOR_NAME": "MIAOU",
    "GIT_AUTHOR_EMAIL": "miaou@localhost",
    "GIT_COMMITTER_NAME": "MIAOU",
    "GIT_COMMITTER_EMAIL": "miaou@localhost",
}
_REF_RE = re.compile(r"^refs/miaou/checkpoints/([A-Za-z0-9_-]{1,64})/([0-9]{1,9})$")
_COPY_RE = re.compile(r"^([A-Za-z0-9_-]{1,64})/([A-Za-z0-9_-]{1,64})$")


class CheckpointError(Exception):
    """Instantané ou restauration impossible ; message lisible."""


@dataclass
class Taken:
    """Instantanés pris pour un appel."""

    items: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def token(self) -> str | None:
        if not self.items:
            return None
        raw = json.dumps(self.items, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return "v1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_token(token: Any) -> list[dict[str, str]]:
    if not isinstance(token, str) or not token.startswith("v1.") or len(token) > 8192:
        raise CheckpointError("jeton d'instantané invalide")
    body = token[3:]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        items = json.loads(raw.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        raise CheckpointError("jeton d'instantané invalide") from None
    if not isinstance(items, list) or not items or len(items) > 8:
        raise CheckpointError("jeton d'instantané invalide")
    for item in items:
        ok = isinstance(item, dict) and (
            (set(item) == {"git", "ref"} and all(isinstance(v, str) for v in item.values()) and _REF_RE.match(item["ref"]))
            or (set(item) == {"copy"} and isinstance(item["copy"], str) and _COPY_RE.match(item["copy"]))
        )
        if not ok:
            raise CheckpointError("jeton d'instantané invalide")
    return items


def _atomic_write(path: str, data: bytes, mode: int | None) -> None:
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".miaou-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp, stat.S_IMODE(mode))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Checkpoints:
    def __init__(self, guard: PathGuard, git: str | None, state_dir: str, days: int = DEFAULT_DAYS) -> None:
        self.guard = guard
        self.git = git
        self.state_dir = state_dir
        self.copies_dir = os.path.join(state_dir, "copies")
        self.repos_file = os.path.join(state_dir, "repos.json")
        self.days = days
        self._lock = threading.Lock()  # numérotation des refs, liste des dépôts
        self._stop = threading.Event()

    # -- dépôt -----------------------------------------------------------------

    def repo_of(self, path: str) -> str | None:
        """Racine de travail du dépôt qui contient `path` (fichier existant ou
        non : on remonte au premier dossier existant), si elle est dans une
        racine ; None sinon."""
        if self.git is None:
            return None
        cwd = path
        while not os.path.isdir(cwd):
            parent = os.path.dirname(cwd)
            if parent == cwd:
                return None
            cwd = parent
        try:
            result = run_git(self.git, cwd, ["rev-parse", "--show-toplevel"], check=False, timeout=10)
        except GitFailed:
            return None
        if result.returncode != 0:
            return None
        top = realpath(text(result).strip())
        if not os.path.lexists(os.path.join(top, ".git")):
            return None  # pas un dépôt de l'utilisateur (cf. gitrun, safe.bareRepository)
        return top if self.guard.root_of(top) is not None else None

    def _excludes(self, top: str) -> list[str]:
        out = []
        for denied in self.guard.denied:
            # Casse ignorée comme la garde (seconde relecture, n° 8) : un `deny`
            # saisi dans une autre casse que le disque sortait du dépôt
            # (« outside repository ») et faisait échouer TOUT instantané.
            if (is_within(denied.path, top, self.guard.case_insensitive)
                    and not is_within(top, denied.path, self.guard.case_insensitive)):
                rel = rel_within(denied.path, top, self.guard.case_insensitive)
                out.append(f":(exclude,literal){rel}")
        return out

    def _git(self, top: str, args: list[str], **kw: Any):
        assert self.git is not None
        env = dict(_IDENTITY)
        env.update(kw.pop("extra_env", {}) or {})
        return run_git(
            self.git, top, args, literal=False, user_filters=True, timeout=SNAPSHOT_TIMEOUT_S, extra_env=env, **kw
        )

    def _tree(self, top: str, index: str) -> str:
        env = {"GIT_INDEX_FILE": index}
        head = self._git(top, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], check=False, extra_env=env)
        head_sha = text(head).strip() if head.returncode == 0 else None
        if head_sha:
            self._git(top, ["read-tree", head_sha], extra_env=env)
        try:
            self._git(top, ["add", "-A", "--", ".", *self._excludes(top)], extra_env=env)
        except GitFailed:
            # Dépôt imbriqué SANS commit : `add` ne sait pas l'indexer et
            # échoue en entier (« does not have a commit checked out »).
            # Exclu de l'instantané (un dépôt imbriqué n'y entre de toute
            # façon que comme lien de commit), puis nouvel essai. Cherché
            # seulement après l'échec : `ls-files -o` liste tout le non suivi.
            empty = self._empty_nested(top, env)
            if not empty:
                raise
            excludes = [f":(exclude,literal){rel}" for rel in empty]
            self._git(top, ["add", "-A", "--", ".", *self._excludes(top), *excludes], extra_env=env)
        tree = text(self._git(top, ["write-tree"], extra_env=env)).strip()
        return tree if not head_sha else tree + " " + head_sha

    def _empty_nested(self, top: str, env: dict[str, str]) -> list[str]:
        """Dépôts imbriqués non suivis sans commit (`ls-files -o` les rend en
        `chemin/`), relatifs à `top`."""
        listed = text(self._git(top, ["ls-files", "-o", "-z", "--exclude-standard"], extra_env=env)).split("\x00")
        out = []
        for rel in listed:
            if not rel.endswith("/"):
                continue
            inner = os.path.join(top, *rel.rstrip("/").split("/"))
            head = self._git(inner, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], check=False)
            if head.returncode != 0:
                out.append(rel.rstrip("/"))
        return out

    def _refs(self, top: str, conversation: str | None = None) -> list[tuple[str, int, int]]:
        """(ref, n, date) des instantanés d'une conversation, ou de toutes."""
        prefix = REF_PREFIX + (f"{conversation}/" if conversation else "")
        out = text(self._git(top, ["for-each-ref", "--format=%(refname)%00%(committerdate:unix)", prefix]))
        refs = []
        for line in out.split("\n"):
            name, _, date = line.partition("\x00")
            match = _REF_RE.match(name)
            if match:
                refs.append((name, int(match.group(2)), int(date or 0)))
        return refs

    def snapshot(self, top: str, conversation: str) -> str:
        """Ref de l'instantané de l'arbre entier de `top` (existant si l'arbre
        n'a pas bougé depuis le dernier de la conversation)."""
        fd, index = tempfile.mkstemp(prefix="miaou-index-")
        os.close(fd)
        os.unlink(index)  # git crée l'index ; un fichier vide serait « index corrompu »
        try:
            with self._lock:
                tree_head = self._tree(top, index)
                tree, _, head = tree_head.partition(" ")
                refs = sorted(self._refs(top, conversation), key=lambda r: r[1])
                if refs:
                    last = refs[-1][0]
                    last_tree = text(self._git(top, ["rev-parse", f"{last}^{{tree}}"])).strip()
                    if last_tree == tree:
                        return last
                n = (refs[-1][1] + 1) if refs else 1
                args = ["commit-tree", tree, "-m", f"miaou checkpoint {conversation} {n}"]
                if head:
                    args[2:2] = ["-p", head]
                commit = text(self._git(top, args)).strip()
                ref = f"{REF_PREFIX}{conversation}/{n}"
                self._git(top, ["update-ref", ref, commit, ""])
                for old, _, _ in refs[: max(0, len(refs) + 1 - MAX_PER_CONVERSATION)]:
                    self._git(top, ["update-ref", "-d", old], check=False)
                self._remember(top)
                return ref
        except GitFailed as e:
            raise CheckpointError(f"instantané impossible dans {show(top)} : {e}") from None
        finally:
            for leftover in (index, index + ".lock"):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass

    def is_ignored(self, top: str, path: str) -> bool:
        """Jugé aussi pour un chemin absent : un fichier ignoré que l'outil va
        CRÉER doit être dans la copie (« absent »), sans quoi la restauration
        le laisserait. Chemin relatif recasé sur le disque (n° 8 : racine
        saisie dans une autre casse, ignoré non copié)."""
        rel = rel_within(path, top, self.guard.case_insensitive)
        try:
            result = run_git(self.git, top, ["check-ignore", "-q", "--", rel], check=False, timeout=10, literal=False)  # type: ignore[arg-type]
        except GitFailed:
            return False
        return result.returncode == 0

    # -- copies hors dépôt ---------------------------------------------------------

    def copy(self, paths: list[str], conversation: str) -> str:
        """Copie l'état actuel de `paths` (absents compris) ; rend l'id."""
        ident = time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(4)
        directory = os.path.join(self.copies_dir, conversation, ident)
        # Relecture S2-7 : une copie d'ignoré (`.env` 0600) restait 0644 dans
        # un dossier 0755 pendant 30 jours. Dossiers 0700 (ceux qui
        # existaient déjà compris), fichier créé 0600 puis mis au mode de
        # l'original. Sans effet sous Windows (ACL héritée de state/).
        os.makedirs(directory, mode=0o700, exist_ok=False)
        for private in (self.copies_dir, os.path.dirname(directory), directory):
            os.chmod(private, 0o700)
        manifest = []
        for i, path in enumerate(paths):
            entry: dict[str, Any] = {"path": path, "existed": False}
            if os.path.isfile(path) and not os.path.islink(path):
                st = os.stat(path)
                target = os.path.join(directory, str(i))
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
                    shutil.copyfileobj(src, out)
                os.chmod(target, stat.S_IMODE(st.st_mode) & 0o777)
                entry.update(existed=True, mode=st.st_mode, file=str(i))
            manifest.append(entry)
        with open(os.path.join(directory, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        self._prune_copies(os.path.join(self.copies_dir, conversation))
        return f"{conversation}/{ident}"

    # -- prise avant une écriture ------------------------------------------------------

    def take(self, paths: list[str], conversation: str) -> Taken:
        """Instantanés de tout ce que toucheront `paths` (chemins résolus)."""
        taken = Taken()
        loose: list[str] = []
        repos: dict[str, None] = {}
        for path in paths:
            top = self.repo_of(path)
            if top is None:
                loose.append(path)
                continue
            repos.setdefault(top)
            if self.is_ignored(top, path):
                loose.append(path)
        for top in repos:
            taken.items.append({"git": top, "ref": self.snapshot(top, conversation)})
        if loose:
            taken.items.append({"copy": self.copy(loose, conversation)})
        return taken

    # -- restauration ------------------------------------------------------------------

    def copy_paths(self, ident: str) -> list[str]:
        """Chemins d'une copie (pour juger leurs racines avant de restaurer)."""
        if not _COPY_RE.match(ident):
            raise CheckpointError("jeton d'instantané invalide")
        try:
            with open(os.path.join(self.copies_dir, *ident.split("/"), "manifest.json"), encoding="utf-8") as fh:
                return [e["path"] for e in json.load(fh) if isinstance(e, dict) and isinstance(e.get("path"), str)]
        except (OSError, ValueError):
            raise CheckpointError(f"copie introuvable (supprimée par le ménage ?) : {ident}") from None

    def restore(self, token: str) -> dict[str, Any]:
        """Revient à l'état d'un instantané. Avant, un instantané de l'état
        présent (jeton `undo`) : la restauration se défait. [choix]"""
        items = decode_token(token)
        undo = Taken()
        plan: list[tuple[str, Any]] = []
        for item in items:
            if "git" in item:
                top = realpath(item["git"])
                if self.guard.root_of(top) is None or self.repo_of(top) != top:
                    raise CheckpointError(f"dépôt hors des racines ou introuvable : {item['git']}")
                conversation = _REF_RE.match(item["ref"]).group(1)  # type: ignore[union-attr]
                check = self._git(top, ["rev-parse", "--verify", "--quiet", item["ref"] + "^{tree}"], check=False)
                if check.returncode != 0:
                    raise CheckpointError(f"instantané introuvable (supprimé par le ménage ?) : {item['ref']}")
                plan.append(("git", (top, item["ref"], text(check).strip(), conversation)))
            else:
                directory = os.path.join(self.copies_dir, *item["copy"].split("/"))
                manifest_path = os.path.join(directory, "manifest.json")
                try:
                    with open(manifest_path, encoding="utf-8") as fh:
                        manifest = json.load(fh)
                except (OSError, ValueError):
                    raise CheckpointError(f"copie introuvable (supprimée par le ménage ?) : {item['copy']}") from None
                for entry in manifest:
                    try:
                        _, resolved = self.guard.resolve(entry["path"])
                    except PathRefused as e:
                        raise CheckpointError(str(e)) from None
                    if resolved != entry["path"]:
                        raise CheckpointError(f"chemin changé depuis la copie : {show(entry['path'])}")
                plan.append(("copy", (directory, manifest, item["copy"].split("/")[0])))
        restored: list[str] = []
        removed: list[str] = []
        for kind, data in plan:
            if kind == "git":
                top, ref, tree, conversation = data
                pre = self.snapshot(top, conversation)
                undo.items.append({"git": top, "ref": pre})
                r, d = self._restore_tree(top, tree, pre)
                restored += r
                removed += d
            else:
                directory, manifest, conversation = data
                undo.items.append({"copy": self.copy([e["path"] for e in manifest], conversation)})
                for entry in manifest:
                    path = entry["path"]
                    if entry.get("existed"):
                        with open(os.path.join(directory, entry["file"]), "rb") as fh:
                            data_bytes = fh.read()
                        os.makedirs(os.path.dirname(path), exist_ok=True)
                        _atomic_write(path, data_bytes, entry.get("mode"))
                        restored.append(show(path))
                    elif os.path.lexists(path):
                        os.unlink(path)
                        removed.append(show(path))
        return {"restored": restored, "removed": removed, "undo": undo.token()}

    def _restore_tree(self, top: str, tree: str, pre_ref: str) -> tuple[list[str], list[str]]:
        current = text(self._git(top, ["rev-parse", f"{pre_ref}^{{tree}}"])).strip()
        diff = self._git(top, ["diff-tree", "-r", "-z", "--name-status", "--no-renames", tree, current])
        added: list[str] = []
        changed: list[str] = []
        fields = text(diff).split("\x00")
        for status, rel in zip(fields[0::2], fields[1::2]):
            if not rel:
                continue
            (added if status == "A" else changed).append(rel)
        removed = []
        for rel in added:
            path = os.path.join(top, *rel.split("/"))
            if has_git_component(rel) or self.guard.denial(path) is not None:
                continue
            if os.path.lexists(path) and not os.path.isdir(path):
                os.unlink(path)
                removed.append(show(path))
        fd, index = tempfile.mkstemp(prefix="miaou-index-")
        os.close(fd)
        os.unlink(index)
        try:
            env = {"GIT_INDEX_FILE": index}
            self._git(top, ["read-tree", tree], extra_env=env)
            # Un interdit SUIVI est dans l'arbre (amorcé par `read-tree HEAD`,
            # exclu seulement de `add -A`) : sans ce retrait, `checkout-index`
            # le réécrivait à sa version committée, et sa valeur locale, que
            # l'instantané `undo` n'a pas prise, était perdue (relecture).
            listed = text(self._git(top, ["ls-files", "-z"], extra_env=env)).split("\x00")
            drop = [rel for rel in listed if rel and (
                has_git_component(rel) or self.guard.denial(os.path.join(top, *rel.split("/"))) is not None)]
            if drop:
                self._git(top, ["update-index", "--force-remove", "-z", "--stdin"], extra_env=env,
                          input_bytes=("\x00".join(drop) + "\x00").encode("utf-8", "surrogateescape"))
            self._git(top, ["checkout-index", "-a", "-f"], extra_env=env)
        except GitFailed as e:
            raise CheckpointError(f"restauration incomplète dans {show(top)} : {e}") from None
        finally:
            for leftover in (index, index + ".lock"):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
        restored = [show(os.path.join(top, *rel.split("/"))) for rel in changed]
        return restored, removed

    # -- ménage --------------------------------------------------------------------------

    def _remember(self, top: str) -> None:
        repos = self._known_repos()
        if top not in repos:
            repos.append(top)
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.repos_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(repos, fh, ensure_ascii=False)
            os.replace(tmp, self.repos_file)

    def _known_repos(self) -> list[str]:
        try:
            with open(self.repos_file, encoding="utf-8") as fh:
                repos = json.load(fh)
            return [r for r in repos if isinstance(r, str)]
        except (OSError, ValueError):
            return []

    def _prune_copies(self, conversation_dir: str, now: float | None = None) -> None:
        try:
            entries = sorted(os.listdir(conversation_dir))
        except OSError:
            return
        limit = (now if now is not None else time.time()) - self.days * 86400
        keep = []
        for name in entries:
            full = os.path.join(conversation_dir, name)
            try:
                if os.stat(full).st_mtime < limit:
                    shutil.rmtree(full, ignore_errors=True)
                    continue
            except OSError:
                continue
            keep.append(full)
        for full in keep[: max(0, len(keep) - MAX_PER_CONVERSATION)]:
            shutil.rmtree(full, ignore_errors=True)

    def prune(self, now: float | None = None) -> int:
        """Ménage par âge ; rend le nombre de refs supprimées."""
        now = now if now is not None else time.time()
        limit = now - self.days * 86400
        removed = 0
        for top in self._known_repos():
            if self.git is None or not os.path.isdir(top) or self.guard.root_of(top) is None:
                continue
            try:
                with self._lock:
                    for ref, _, date in self._refs(top):
                        if date < limit:
                            self._git(top, ["update-ref", "-d", ref], check=False)
                            removed += 1
            except GitFailed:
                continue
        try:
            conversations = os.listdir(self.copies_dir)
        except OSError:
            conversations = []
        for conv in conversations:
            self._prune_copies(os.path.join(self.copies_dir, conv), now)
        return removed

    def start_pruning(self) -> None:
        """Au démarrage puis toutes les 24 h, dans un fil à part (jamais sur le
        démarrage du proxy)."""

        def loop() -> None:
            while True:
                try:
                    self.prune()
                except Exception:  # le ménage ne doit jamais tuer le serveur
                    pass
                if self._stop.wait(PRUNE_PERIOD_S):
                    return

        threading.Thread(target=loop, name="miaou-local-prune", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
