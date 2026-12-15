"""Outils `git` en lecture : status, diff, log, show, blame, et l'état git
d'une racine pour `miaou/local/status`. Fonctions synchrones, appelées sous
`asyncio.to_thread`.

Le dépôt se trouve par `git rev-parse --show-toplevel` depuis le chemin reçu
(déjà passé par la garde), puis la racine de travail repasse par la garde : un
dépôt qui CONTIENT une racine est refusé. Les révisions sont vérifiées par
`rev-parse --verify --end-of-options` et transmises en empreinte complète :
rien de ce que reçoit l'outil ne passe pour une option.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from . import fsops
from .fsops import FsError, is_binary, number_lines
from .gitrun import GitFailed, run_git, text
from .paths import PathGuard, PathRefused, is_within, normalize_input, realpath, rel_within, show

MAX_LOG = 200
STATUS_TIMEOUT_S = 2.0


def has_dot_git(top: str) -> bool:
    """Un dépôt de l'utilisateur a un `.git` (dossier, ou fichier d'un
    worktree ou d'un sous-module) à sa racine de travail ; les outils `fs` ne
    peuvent pas en créer. Défense en profondeur avec `safe.bareRepository`."""
    return os.path.lexists(os.path.join(top, ".git"))


class GitError(FsError):
    """Refus ou échec git adressé au modèle."""


def _paginate(body: str, line_start: int | None, header: str) -> str:
    lines = body.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    window, notes = number_lines(lines, line_start, None)
    if not lines:
        return header + "\n(sortie vide)"
    # La sortie git est rendue sans numéros : les notices disent où reprendre.
    stripped = "\n".join(line.split("\t", 1)[1] if "\t" in line else "" for line in window.split("\n")) if window else ""
    parts = [header + f" — {len(lines)} ligne{'s' if len(lines) != 1 else ''}"]
    if line_start and line_start > 1:
        parts[0] += f", à partir de la ligne {line_start}"
    if stripped:
        parts.append(stripped)
    parts += [f"[{n}]" for n in notes]
    return "\n".join(parts)


class GitTools:
    def __init__(self, guard: PathGuard, git: str) -> None:
        self.guard = guard
        self.git = git

    # -- dépôt --------------------------------------------------------------

    def repo_of(self, raw: str) -> tuple[str, str]:
        """(racine de travail du dépôt, chemin résolu reçu)."""
        _, path = self.guard.resolve(raw)
        if not os.path.exists(path):
            raise GitError(f"introuvable : {raw}")
        cwd = path if os.path.isdir(path) else os.path.dirname(path)
        try:
            result = run_git(self.git, cwd, ["rev-parse", "--show-toplevel"], check=False, timeout=10)
        except GitFailed as e:
            raise GitError(str(e)) from None
        if result.returncode != 0:
            raise GitError(f"pas dans un dépôt git : {raw}")
        top = realpath(text(result).strip())
        if self.guard.root_of(top) is None:
            raise GitError(
                f"le dépôt de {raw} commence au-dessus des racines : ses outils git sont refusés"
            )
        if not has_dot_git(top):
            raise GitError(f"pas dans un dépôt git : {raw}")
        return top, path

    def _run(self, top: str, args: list[str]) -> str:
        try:
            return text(self._git(top, args))
        except GitFailed as e:
            raise GitError(str(e)) from None

    def verify_rev(self, top: str, rev: str) -> str:
        if not isinstance(rev, str) or not rev.strip():
            raise GitError("révision vide")
        if rev.startswith("-"):
            raise GitError(f"révision invalide : {rev}")
        try:
            result = run_git(
                self.git, top, ["rev-parse", "--verify", "--quiet", "--end-of-options", rev + "^{commit}"],
                check=False,
            )
        except GitFailed as e:
            raise GitError(str(e)) from None
        sha = text(result).strip()
        if result.returncode != 0 or not sha:
            raise GitError(f"révision inconnue : {rev}")
        return sha

    def verify_range(self, top: str, rev: str) -> str:
        """Une révision, ou une plage `a..b` / `a...b` dont chaque bout est
        vérifié. [choix]"""
        for sep in ("...", ".."):
            if sep in rev:
                left, right = rev.split(sep, 1)
                left_sha = self.verify_rev(top, left) if left else ""
                right_sha = self.verify_rev(top, right) if right else ""
                if not left_sha and not right_sha:
                    raise GitError(f"plage invalide : {rev}")
                return f"{left_sha}{sep}{right_sha}"
        return self.verify_rev(top, rev)

    def _spec(self, rel: str, exclude: bool = False) -> str:
        magic = ["literal"]
        if self.guard.case_insensitive:
            magic.append("icase")
        if exclude:
            magic.append("exclude")
        return f":({','.join(magic)}){rel}"

    def pathspecs(self, top: str, paths: list[str] | None) -> list[str]:
        """Chemins reçus en pathspecs littérales, suivies des EXCLUSIONS de
        tout interdit situé dans le dépôt : sans elles, un diff, un log -p ou
        un show rendrait le contenu committé d'un fichier que `read` refuse
        (dépôt de dotfiles qui suit `.ssh/config`, `deny`, clone du proxy)."""
        out = []
        for raw in paths or []:
            # Relatif = au DÉPÔT, comme `git_show(file=)` et comme les chemins
            # que le diff affiche (relecture S1-6 : joint à la racine, le
            # chemin recopié de la sortie était refusé « hors du dépôt »).
            normalized = normalize_input(raw) if isinstance(raw, str) else raw
            candidate = normalized if os.path.isabs(normalized) else os.path.join(top, normalized)
            _, resolved = self.guard.resolve(candidate)
            if not is_within(resolved, top):
                raise GitError(f"hors du dépôt {show(top)} : {raw}")
            rel = rel_within(resolved, top)
            out.append(self._spec(rel))
        for denied in self.guard.denied:
            if is_within(denied.path, top) and not is_within(top, denied.path):
                rel = rel_within(denied.path, top)
                out.append(self._spec(rel, exclude=True))
        return out

    def _git(self, top: str, args: list[str]):
        """git avec pathspecs à magie explicite (`GIT_LITERAL_PATHSPECS` les
        refuserait) : chaque chemin reçu est déjà marqué `literal`."""
        return run_git(self.git, top, args, literal=False)

    # -- outils -------------------------------------------------------------

    def status(self, raw: str) -> str:
        top, _ = self.repo_of(raw)
        out = self._run(top, ["status", "--porcelain=v2", "--branch", "-z", "--", *self.pathspecs(top, None)])
        branch = upstream = oid = None
        ahead = behind = None
        staged: list[str] = []
        modified: list[str] = []
        untracked: list[str] = []
        conflicts: list[str] = []
        items = out.split("\x00")
        i = 0

        def absolute(rel: str) -> str:
            return show(os.path.join(top, *rel.split("/")))

        while i < len(items):
            entry = items[i]
            i += 1
            if not entry:
                continue
            if entry.startswith("# branch.head "):
                branch = entry[len("# branch.head ") :]
            elif entry.startswith("# branch.oid "):
                oid = entry[len("# branch.oid ") :]
            elif entry.startswith("# branch.upstream "):
                upstream = entry[len("# branch.upstream ") :]
            elif entry.startswith("# branch.ab "):
                a, b = entry[len("# branch.ab ") :].split()
                ahead, behind = int(a.lstrip("+")), int(b.lstrip("-"))
            elif entry.startswith("1 ") or entry.startswith("2 "):
                fields = entry.split(" ", 8 if entry[0] == "1" else 9)
                xy, sub = fields[1], fields[2]
                path = fields[-1]
                orig = None
                if entry[0] == "2":
                    orig = items[i]
                    i += 1
                label = absolute(path) + (f" (depuis {absolute(orig)})" if orig else "")
                if sub.startswith("S"):
                    label += " (sous-module)"
                if xy[0] != ".":
                    staged.append(f"{_STATUS_WORD.get(xy[0], xy[0])}  {label}")
                if xy[1] != ".":
                    modified.append(f"{_STATUS_WORD.get(xy[1], xy[1])}  {label}")
            elif entry.startswith("u "):
                fields = entry.split(" ", 10)
                conflicts.append(f"{fields[1]}  {absolute(fields[-1])}")
            elif entry.startswith("? "):
                untracked.append(absolute(entry[2:]))

        lines = [f"Dépôt : {show(top)}"]
        if branch == "(detached)":
            lines.append(f"HEAD détachée sur {oid[:12] if oid else '?'}")
        elif branch:
            head = f"Branche : {branch}"
            if oid == "(initial)":
                head += " (aucun commit)"
            if upstream:
                head += f", amont {upstream}"
                if ahead is not None:
                    head += f" (en avance de {ahead}, en retard de {behind})"
            else:
                head += ", sans amont"
            lines.append(head)
        operation = self._operation(top)
        if operation:
            lines.append(f"Opération en cours : {operation}")
        for title, group in (
            ("Indexés", staged),
            ("Modifiés, non indexés", modified),
            ("En conflit", conflicts),
            ("Non suivis", untracked),
        ):
            if group:
                lines.append(f"{title} ({len(group)}) :")
                lines += [f"  {item}" for item in group]
        if not (staged or modified or conflicts or untracked):
            lines.append("Arbre de travail propre.")
        body = "\n".join(lines)
        if len(body) > fsops.READ_CAP:
            body = body[:fsops.READ_CAP].rsplit("\n", 1)[0] + f"\n[sortie coupée au plafond de {fsops.READ_CAP} caractères]"
        return body

    def _operation(self, top: str) -> str | None:
        checks = (
            ("MERGE_HEAD", "merge"),
            ("rebase-merge", "rebase"),
            ("rebase-apply", "rebase (ou am)"),
            ("CHERRY_PICK_HEAD", "cherry-pick"),
            ("REVERT_HEAD", "revert"),
            ("BISECT_LOG", "bisect"),
        )
        try:
            result = run_git(self.git, top, ["rev-parse", "--path-format=absolute", *(a for n, _ in checks for a in ("--git-path", n))], check=False)
        except GitFailed:
            return None
        if result.returncode != 0:
            return None
        found = [label for (name, label), path in zip(checks, text(result).splitlines()) if os.path.exists(path)]
        return ", ".join(found) or None

    def diff(
        self,
        raw: str,
        staged: bool = False,
        base: str | None = None,
        target: str | None = None,
        paths: list[str] | None = None,
        line_start: int | None = None,
    ) -> str:
        top, _ = self.repo_of(raw)
        if target and not base:
            raise GitError("target exige base")
        if staged and target:
            raise GitError("staged et target s'excluent (staged compare l'index à base ou à HEAD)")
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--submodule=short"]
        if staged:
            args.append("--cached")
        what = "index" if staged else "arbre de travail"
        if base:
            args.append(self.verify_rev(top, base))
            what = f"{base} → " + (target if target else what)
        else:
            what = ("HEAD → index" if staged else "index → arbre de travail")
        if target:
            args.append(self.verify_rev(top, target))
        args.append("--")
        args += self.pathspecs(top, paths)
        out = self._run(top, args)
        header = f"Dépôt : {show(top)} (chemins du diff relatifs à ce dossier) ; diff {what}"
        return _paginate(out, line_start, header)

    def log(
        self,
        raw: str,
        max_count: int = 20,
        rev: str | None = None,
        paths: list[str] | None = None,
        patch: bool = False,
        line_start: int | None = None,
    ) -> str:
        top, _ = self.repo_of(raw)
        count = max(1, min(int(max_count), MAX_LOG))
        args = ["log", "--no-color", f"--max-count={count}", "--date=iso-strict", "--format=%h %ad %an — %s"]
        if patch:
            args = ["log", "--no-color", f"--max-count={count}", "--date=iso-strict",
                    "--format=commit %H%nAuthor: %an <%ae>%nDate:   %ad%n%n%w(0,4,4)%B",
                    "-p", "--no-ext-diff", "--no-textconv", "--submodule=short"]
        if rev:
            args += ["--end-of-options", self.verify_range(top, rev)]
        args.append("--")
        args += self.pathspecs(top, paths)
        try:
            out = text(self._git(top, args))
        except GitFailed as e:
            if "does not have any commits" in str(e):
                return f"Dépôt : {show(top)}\n(aucun commit)"
            raise GitError(str(e)) from None
        header = f"Dépôt : {show(top)} ; log" + (f" {rev}" if rev else "")
        return _paginate(out, line_start, header)

    def show_rev(self, raw: str, rev: str, file: str | None = None, line_start: int | None = None) -> str:
        top, _ = self.repo_of(raw)
        sha = self.verify_rev(top, rev)
        if not file:
            out = self._run(top, [
                "show", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short",
                "--date=iso-strict", "--format=fuller", "--end-of-options", sha,
                "--", *self.pathspecs(top, None),
            ])
            return _paginate(out, line_start, f"Dépôt : {show(top)} ; commit {rev} ({sha[:12]})")
        rel = self._file_in_repo(top, file)
        try:
            result = run_git(self.git, top, ["cat-file", "blob", f"{sha}:{rel}"], check=False)
        except GitFailed as e:
            raise GitError(str(e)) from None
        if result.returncode != 0:
            raise GitError(f"{rel} absent de {rev}")
        data = result.stdout
        if is_binary(data[:8192]):
            raise GitError(f"{rel} à {rev} : fichier binaire ({len(data)} octets), non rendu")
        try:
            body = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            body = data.decode("latin-1")
        lines = body.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        lines = [line[:-1] if line.endswith("\r") else line for line in lines]
        window, notes = number_lines(lines, line_start, None)
        head = f"{show(os.path.join(top, *rel.split('/')))} à {rev} ({sha[:12]}) — {len(data)} octets, {len(lines)} lignes"
        parts = [head]
        if not lines:
            parts.append("(fichier vide)")
        elif window:
            parts.append(window)
        parts += [f"[{n}]" for n in notes]
        return "\n".join(parts)

    def _file_in_repo(self, top: str, file: str) -> str:
        """Chemin relatif au dépôt d'un fichier qui peut ne plus exister : la
        garde juge le chemin qu'il AURAIT (interdits compris)."""
        candidate = file if os.path.isabs(file) or file.startswith("~") else os.path.join(top, file)
        try:
            _, resolved = self.guard.resolve(candidate)
        except PathRefused as e:
            raise GitError(str(e)) from None
        if not is_within(resolved, top):
            raise GitError(f"hors du dépôt {show(top)} : {file}")
        rel = rel_within(resolved, top)
        if rel == ".":
            raise GitError("file doit désigner un fichier")
        return rel

    def blame(self, raw: str, line_start: int | None = None, line_end: int | None = None) -> str:
        top, path = self.repo_of(raw)
        if not os.path.isfile(path):
            raise GitError(f"blame attend un fichier : {raw}")
        rel = rel_within(path, top)
        args = ["blame", "--line-porcelain", "--no-textconv"]
        if line_start is not None or line_end is not None:
            start = max(1, int(line_start or 1))
            end = int(line_end) if line_end is not None else None
            if end is not None and end < start:
                raise GitError(f"plage vide (line_end={end} < line_start={start})")
            args.append(f"-L{start},{end}" if end is not None else f"-L{start},")
        args += ["--", rel]
        out = self._run(top, args)
        rows = []
        info: dict[str, str] = {}
        sha = ""
        lineno = ""
        for line in out.split("\n"):
            if not line:
                continue
            if line.startswith("\t"):
                author = info.get("author", "?")
                when = _iso_from_epoch(info.get("author-time"), info.get("author-tz"))
                rows.append(f"{sha[:8]} {when} {author} {lineno}\t{line[1:]}")
                info = {}
                continue
            head, _, value = line.partition(" ")
            if len(head) in (40, 64) and all(c in "0123456789abcdef" for c in head):
                sha = head
                lineno = value.split(" ")[1] if " " in value else value
            else:
                info[head] = value
        body = "\n".join(rows)
        if len(body) > fsops.READ_CAP:
            kept, used = [], 0
            for row in rows:
                if used + len(row) + 1 > fsops.READ_CAP:
                    break
                kept.append(row)
                used += len(row) + 1
            if not kept:  # une seule ligne plus longue que le plafond
                kept = [rows[0][: fsops.READ_CAP]]
            next_line = rows[len(kept)].split("\t", 1)[0].rsplit(" ", 1)[-1] if len(kept) < len(rows) else None
            body = "\n".join(kept) + f"\n[sortie tronquée au plafond de {fsops.READ_CAP} caractères" + (
                f" : reprendre à line_start={next_line}]" if next_line else "]")
        return f"{show(path)} — blame (hash, date, auteur, ligne)\n{body}" if body else f"{show(path)} — (fichier vide)"

    # -- état d'une racine (miaou/local/status) -----------------------------

    def root_state(self, root: str) -> dict | None:
        """Branche, arbre sale, écart à l'amont ; None hors dépôt, si le
        dépôt commence au-dessus de la racine, ou au-delà de 2 s."""
        try:
            top = run_git(self.git, root, ["rev-parse", "--show-toplevel"], check=False, timeout=STATUS_TIMEOUT_S / 4)
            if top.returncode != 0 or self.guard.root_of(realpath(text(top).strip())) is None:
                return None
            result = run_git(
                self.git, root, ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"],
                check=False, timeout=STATUS_TIMEOUT_S * 3 / 4,
            )
        except GitFailed:
            return None
        if result.returncode != 0:
            return None
        branch = None
        ahead = behind = None
        dirty = False
        for entry in text(result).split("\x00"):
            if entry.startswith("# branch.head "):
                branch = entry[len("# branch.head ") :]
                if branch == "(detached)":
                    branch = None
            elif entry.startswith("# branch.ab "):
                a, b = entry[len("# branch.ab ") :].split()
                ahead, behind = int(a.lstrip("+")), int(b.lstrip("-"))
            elif entry and not entry.startswith("#"):
                dirty = True
        return {"branch": branch, "dirty": dirty, "ahead": ahead, "behind": behind}


_STATUS_WORD = {
    "M": "modifié",
    "T": "type changé",
    "A": "ajouté",
    "D": "supprimé",
    "R": "renommé",
    "C": "copié",
    "U": "en conflit",
}


def _iso_from_epoch(epoch: str | None, tz: str | None) -> str:
    if not epoch:
        return "?"
    try:
        offset = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])) if tz else timedelta(0)
        if tz and tz.startswith("-"):
            offset = -offset
        return datetime.fromtimestamp(int(epoch), timezone(offset)).isoformat(timespec="seconds")
    except (ValueError, TypeError, IndexError):
        return "?"
