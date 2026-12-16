"""Outils `git` en écriture : git_init, git_add, git_commit, git_switch,
git_restore, git_push, git_clone (lot AY-2, spec § 6 ; C8, R1, AY-i, Q2, Q8).
Fonctions synchrones, appelées sous `asyncio.to_thread`.

Même découpage que `fswrite` : `plan_*` (vérifications, commande exacte,
message d'approbation, sans rien écrire), puis `GitPlan.run` (après
l'instantané). Environnement en liste blanche et neutralisations d'AY-1
(`gitrun`), SAUF :

- `core.hooksPath`, laissé à l'utilisateur pour un commit (AY-i) : ses hooks
  s'exécutent, listés dans la question. Là où le bac à sable existe (AY-3,
  § 9, E12), le commit entier tourne confiné au mode de la conversation,
  `.git` du dépôt écrivable pour ce seul processus (`GitPlan.wrap`, posé par
  le serveur) ; ailleurs (Windows), NON confinés, couverts par
  l'approbation du commit (B2).
- les filtres `clean`/`smudge` de l'utilisateur (git-lfs), gardés pour
  add/commit/switch/restore/clone : les neutraliser committerait les octets
  bruts d'un fichier LFS, ou poserait des pointeurs dans l'arbre. Même
  raisonnement que Q8 pour l'instantané (le modèle ne peut définir aucun
  pilote : `.git/config` et `~/.gitconfig` lui sont inaccessibles). [choix]
- push et clone reçoivent l'agent SSH de l'utilisateur (`gitrun.REMOTE_ENV`).

R1 (commit) : empreintes de `.git/config`, `hooks/`, `info/` et des refs
`refs/miaou/` avant et après ; tout écart est remis en l'état et rendu en
refus (« un hook a modifié … »), le commit lui-même restant fait.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from dataclasses import dataclass, field
from typing import Any, Callable

from .fsops import FsError
from .gitops import GitError, GitTools
from .gitrun import GitFailed, run_git, text
from .paths import PathGuard, Root, is_link, is_within, normalize_input, realpath, rel_within, show
from .visible import capped, crlf_lines, visible_line

COMMIT_TIMEOUT_S = 300.0  # hooks (tests, lint) compris [choix]
REMOTE_TIMEOUT_S = 120.0  # [choix]
MESSAGE_LIST_CAP = 40  # lignes de liste citées dans un message d'approbation [choix]
MESSAGE_DIFF_CAP = 4_000
CARD_DIFF_CAP = 64_000  # comme le diff du résultat d'une écriture fs


def _cap_text(value: str, cap: int) -> str:
    if len(value) <= cap:
        return value
    return value[:cap].rsplit("\n", 1)[0] + f"\n[diff coupé à {cap} caractères]"

# Un commit lance bien plus que pre-commit/commit-msg (reference-transaction à
# chaque ref, post-index-change…) : tout fichier du dossier de hooks compte,
# sauf les modèles `*.sample` de git (relecture d'AY-2).

# URL de clone acceptées : https, http, ssh, git, ou la forme scp `utilisateur@hôte:chemin`.
# Refusées : `file://`, chemin local, `ext::`/`fd::` (lancent une commande), tout
# ce qui commence par `-`. [choix]
_URL_SCHEMES = re.compile(r"^(https?|ssh|git)://[^\s]+$", re.IGNORECASE)
_SCP_LIKE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+$")
# Protocoles autorisés au transport : ferme `ext::` et consorts même par
# redirection ou sous-module. [choix]
_PROTOCOLS = (
    "protocol.allow=never",
    "protocol.https.allow=always",
    "protocol.http.allow=always",
    "protocol.ssh.allow=always",
    "protocol.git.allow=always",
)
_USERINFO = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", re.IGNORECASE)


def mask_url(url: str) -> str:
    """URL sans identifiants (`https://user:jeton@hôte/…` → `https://***@hôte/…`)."""
    return _USERINFO.sub(r"\1***@", url)


def display(argv: list[str]) -> str:
    return "git " + " ".join(shlex.quote(a) for a in argv)


# Config globale copiée pour un commit confiné (O2) : clés retirées, parce
# qu'un hook confiné en rendrait la valeur au modèle (sortie d'un hook en
# échec) ou au réseau quand il est ouvert. `include*` : déjà résolus. [choix]
_CONFIG_DROPPED_PREFIXES = ("http.", "credential.", "url.", "include.", "includeif.")
# `auth` sans `author` : `author.name`/`author.email` sont l'identité d'un
# commit, pas un secret (relecture).
_CONFIG_DROPPED_WORDS = re.compile(r"pass|token|secret|auth(?!or)|cookie")


def _config_quote(value: str) -> str:
    out = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return '"' + out.replace("\b", "\\b") + '"'


def filtered_global_config(raw: bytes) -> str:
    """Texte d'un fichier de config git tiré de `git config --list -z`
    (entrées `clé\\nvaleur\\0`, ou `clé\\0` pour un booléen implicite), sans
    les clés qui portent ou désignent un secret. Ordre et valeurs multiples
    gardés."""
    lines: list[str] = []
    current: tuple[str, str | None] | None = None
    for entry in raw.decode("utf-8", "surrogateescape").split("\x00"):
        if not entry:
            continue
        key, sep, value = entry.partition("\n")
        lowered = key.lower()
        if lowered.startswith(_CONFIG_DROPPED_PREFIXES) or _CONFIG_DROPPED_WORDS.search(lowered):
            continue
        if key.count(".") < 1:
            continue
        section, _, rest = key.partition(".")
        subsection, name = (rest.rsplit(".", 1) if "." in rest else (None, rest))
        header = (section, subsection)
        if header != current:
            if subsection is None:
                lines.append(f"[{section}]")
            else:
                escaped = subsection.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'[{section} "{escaped}"]')
            current = header
        lines.append(f"\t{name} = {_config_quote(value)}" if sep else f"\t{name}")
    return "\n".join(lines) + ("\n" if lines else "")


@dataclass
class GitPlan:
    operation: str  # nom de l'outil
    roots: list[Root]
    top: str | None  # dépôt touché (None : clone, init hors dépôt)
    argv: list[str]  # sans le binaire, pour l'affichage et l'exécution
    details: list[str]
    summary: str
    snapshot_paths: list[str] = field(default_factory=list)
    hooks: list[str] = field(default_factory=list)
    runner: Callable[[], str] | None = None
    # Données structurées de la carte d'approbation de MIAOU (B1), propres à
    # l'opération ; s'ajoutent à `meta()`. Déterministes : elles entrent
    # dans l'empreinte de la question, recalculée à chaque round.
    card: dict[str, Any] = field(default_factory=dict)
    # Lancement confiné du commit (E12), posé par le serveur avant `run`.
    wrap: Any = None
    hooks_dir: str | None = None

    def meta(self) -> dict[str, Any]:
        return {"operation": self.operation, "command": ["git", *self.argv], "repository": show(self.top) if self.top else None}

    def run(self) -> str:
        assert self.runner is not None
        return self.runner()


def message(plan: GitPlan) -> str:
    head = "Les outils `local` demandent l'autorisation d'agir sur un dépôt git de l'ordinateur."
    argv = plan.argv
    if plan.operation == "git_commit":
        # Le message (multi-lignes) est cité plus bas, indenté : dans la ligne
        # de commande, ses retours à la ligne imiteraient les lignes du serveur.
        argv = ["commit", "-m", "<message ci-dessous>"]
    # Chaque ligne rendue visible (A5) : un saut de ligne dans un nom de
    # fichier ou une branche n'ajoute pas de fausse ligne, un caractère de
    # contrôle ou de direction est marqué.
    return "\n".join([head, visible_line(f"Commande : {display(argv)}"), *[visible_line(d) for d in plan.details]])


def _cap_lines(lines: list[str], cap: int = MESSAGE_LIST_CAP) -> list[str]:
    if len(lines) <= cap:
        return lines
    return lines[:cap] + [f"… et {len(lines) - cap} de plus"]


def _branch_label(writer: "GitWriter", top: str) -> str:
    """Branche courante (y compris d'un dépôt sans commit), ou « HEAD
    détachée »."""
    result = run_git(writer.git, top, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    return text(result).strip() if result.returncode == 0 else "HEAD détachée"


class GitWriter:
    def __init__(self, guard: PathGuard, git: str, tools: GitTools, hooks_sandboxed: bool = False) -> None:
        self.guard = guard
        self.git = git
        self.tools = tools
        # Bac à sable disponible : un commit à hooks tourne confiné (E12).
        self.hooks_sandboxed = hooks_sandboxed

    # -- utilitaires ----------------------------------------------------------

    def _repo(self, raw: str) -> tuple[Root, str]:
        top, _ = self.tools.repo_of(raw)
        root = self.guard.root_of(top)
        assert root is not None  # repo_of l'a vérifié
        return root, top

    def _git(self, top: str, args: list[str], **kw: Any) -> str:
        kw.setdefault("literal", False)
        try:
            return text(run_git(self.git, top, args, **kw))
        except GitFailed as e:
            raise GitError(str(e)) from None

    def _refuse_denied(self, top: str, rels: list[str], what: str) -> None:
        bad = [rel for rel in rels if self.guard.denial(os.path.join(top, *rel.split("/"))) is not None]
        if bad:
            raise GitError(f"interdit {what} : " + ", ".join(sorted(bad)[:10]))

    def _branch_name(self, top: str, name: str) -> str:
        if not isinstance(name, str) or not name or name.startswith("-"):
            raise GitError(f"nom de branche invalide : {name!r}")
        result = run_git(self.git, top, ["check-ref-format", "--branch", name], check=False)
        if result.returncode != 0:
            raise GitError(f"nom de branche invalide : {name}")
        return name

    def _pathspecs(self, top: str, paths: list[str]) -> tuple[list[str], list[str]]:
        """(pathspecs littérales suivies des exclusions des interdits, chemins
        affichés). Un chemin relatif l'est au dépôt."""
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            raise GitError("paths : au moins un chemin (chaîne non vide) attendu")
        specs: list[str] = []
        shown: list[str] = []
        for p in paths:
            normalized = normalize_input(p)  # `/c/…`, `~` : avant de juger « absolu »
            candidate = normalized if os.path.isabs(normalized) else os.path.join(top, normalized)
            if is_link(candidate):
                # Un lien s'indexe comme lien (git en stocke la cible en
                # texte) : jugé sur son dossier résolu et son propre nom, pas
                # sur sa cible (relecture d'AY-2).
                _, parent = self.guard.resolve(os.path.dirname(os.path.abspath(candidate)))
                resolved = os.path.join(parent, os.path.basename(candidate))
                reason = self.guard.denial(resolved)
                if reason is not None:
                    raise GitError(f"interdit ({reason}) : {p}")
            else:
                _, resolved = self.guard.resolve(candidate)
            if not is_within(resolved, top):
                raise GitError(f"hors du dépôt {show(top)} : {p}")
            specs.append(self.tools._spec(rel_within(resolved, top)))
            shown.append(show(resolved))
        specs += self.tools.pathspecs(top, None)  # exclusions des interdits
        return specs, shown

    def sandbox_inputs(self, top: str) -> tuple[list[str], str]:
        """Pour un commit confiné : dossiers git écrivables (dossier git du
        worktree et dossier commun), et COPIE FILTRÉE de la config globale de
        l'utilisateur (O2), évaluée dans le dépôt (`include`/`includeIf`
        résolus) : le hook la lit à la place de `~/.gitconfig`, qui reste
        fermé."""
        git_dir = realpath(self._git(top, ["rev-parse", "--absolute-git-dir"]).strip())
        common = realpath(self._git(top, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).strip())
        listing = run_git(self.git, top, ["config", "--global", "--list", "--includes", "-z"],
                          check=False, literal=False, user_filters=True)
        return list(dict.fromkeys([git_dir, common])), filtered_global_config(listing.stdout)

    def hooks_dir(self, top: str) -> str | None:
        """Dossier des hooks, selon `core.hooksPath` s'il est posé (husky),
        `.git/hooks` sinon."""
        try:
            out = run_git(
                self.git, top, ["rev-parse", "--path-format=absolute", "--git-path", "hooks"],
                hooks=True, check=False,
            )
        except GitFailed:
            return None
        return realpath(text(out).strip()) if out.returncode == 0 else None

    def hooks(self, top: str) -> list[str]:
        """Hooks qui peuvent s'exécuter : tout fichier du dossier de hooks
        (exécutable sous POSIX), sauf `*.sample`. Chemins absolus, triés."""
        directory = self.hooks_dir(top)
        if directory is None or not os.path.isdir(directory):
            return []
        found = []
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if name.endswith(".sample") or not os.path.isfile(path):
                continue
            if os.name == "nt" or os.access(path, os.X_OK):
                found.append(show(path))
        return found

    # -- outils ------------------------------------------------------------------

    def plan_init(self, raw: str) -> GitPlan:
        root, path = self.guard.resolve(raw)
        if not os.path.isdir(path):
            raise GitError(f"pas un dossier : {raw} (le créer d'abord)")
        probe = run_git(self.git, path, ["rev-parse", "--show-toplevel"], check=False, timeout=10)
        if probe.returncode == 0 and realpath(text(probe).strip()) == path:
            raise GitError(f"déjà un dépôt git : {raw}")
        argv = ["init", "--", path]
        details = [f"Dossier : {show(path)}"]
        if probe.returncode == 0:
            details.append(f"Dans le dépôt {show(realpath(text(probe).strip()))} : dépôt imbriqué")

        def runner() -> str:
            self._git(path, argv)
            return f"Dépôt créé : {show(path)}"

        nested = realpath(text(probe).strip()) if probe.returncode == 0 else None
        card = {"path": show(path), "nested_in": show(nested) if nested else None}
        return GitPlan("git_init", [root], None, argv, details, "", [], runner=runner, card=card)

    def plan_add(self, raw: str, paths: list[str]) -> GitPlan:
        root, top = self._repo(raw)
        specs, shown = self._pathspecs(top, paths)
        argv = ["add", "--", *specs]
        preview = self._git(top, ["add", "--dry-run", "--ignore-missing", "--", *specs], user_filters=True)
        # Lettre d'état comme la carte d'un commit : D pour un `remove '…'`
        # (fichier supprimé du disque), M pour un fichier déjà dans l'index,
        # A sinon. Une ligne d'une autre forme passe telle quelle, sans lettre.
        indexed = set(self._git(top, ["ls-files", "-z", "--cached", "--", *specs]).split("\x00"))
        pairs: list[tuple[str, str]] = []
        for line in preview.split("\n"):
            if line.startswith("add '") and line.endswith("'") and len(line) > len("add ''"):
                rel = line[len("add '"):-1]
                pairs.append(("M" if rel in indexed else "A", rel))
            elif line.startswith("remove '") and line.endswith("'") and len(line) > len("remove ''"):
                pairs.append(("D", line[len("remove '"):-1]))
            elif line:
                pairs.append(("", line))
        files = [rel for _, rel in pairs]
        lines = [f"{status}  {rel}" if status else rel for status, rel in pairs]
        details = [f"Dépôt : {show(top)}", "Chemins demandés : " + ", ".join(shown)]
        details += ["Fichiers indexés :"] + [f"  {f}" for f in _cap_lines(lines)] if lines else ["Rien à indexer (déjà à jour)."]

        def runner() -> str:
            self._git(top, argv, user_filters=True)
            return f"Indexé dans {show(top)} : {len(files)} fichier(s)"

        return GitPlan("git_add", [root], top, argv, details, "", [top], runner=runner,
                       card={"requested": shown, "files": [{"status": status, "path": rel} for status, rel in pairs]})

    def plan_commit(self, raw: str, message_: str) -> GitPlan:
        root, top = self._repo(raw)
        if not isinstance(message_, str) or not message_.strip():
            raise GitError("message de commit vide")
        staged = self._git(top, ["diff", "--cached", "-z", "--name-status", "--no-renames", "--no-ext-diff",
                                 "--no-textconv"])
        fields = staged.split("\x00")
        pairs = [(status, rel) for status, rel in zip(fields[0::2], fields[1::2]) if rel]
        if not pairs:
            raise GitError(f"rien d'indexé dans {show(top)} : git_add d'abord")
        self._refuse_denied(top, [rel for _, rel in pairs], "indexé")
        branch = _branch_label(self, top)
        # Seconde relecture, n° 7 : le CONTENU indexé, pas seulement les noms.
        # Un fichier de même nom ré-indexé entre la question et la réponse
        # entrait dans le commit ; l'arbre de l'index entre dans la carte, donc
        # dans l'empreinte comparée par `_check_approved`. `write-tree` n'écrit
        # que des objets (ni index, ni ref).
        tree = self._git(top, ["write-tree"]).strip()
        argv = ["commit", "-m", message_]
        hooks = self.hooks(top)
        hooks_dir = self.hooks_dir(top)
        lines = [f"{status}  {rel}" for status, rel in pairs]
        details = [
            f"Dépôt : {show(top)} (branche {branch})",
            "Message :",
            *[f"  {line}" for line in capped(message_.strip().split("\n"), 20)],
            "Fichiers du commit :",
            *[f"  {line}" for line in _cap_lines(lines)],
            f"Arbre indexé : {tree}",
        ]
        if hooks and self.hooks_sandboxed:
            details.append(
                "Hooks exécutés dans le bac à sable du mode de la conversation (réseau coupé sauf "
                "réglage, HOME = dossier de travail de la conversation) : " + ", ".join(hooks)
            )
        elif hooks:
            details.append("Hooks exécutés, sans bac à sable : " + ", ".join(hooks))
        if hooks:
            if hooks_dir is not None and self.guard.root_of(hooks_dir) is not None:
                details.append(
                    "Ces hooks sont dans l'arbre de travail : leur code, comme les fichiers de "
                    "configuration qu'ils lisent, peut avoir été écrit dans cette conversation."
                )
        else:
            details.append("Aucun hook.")

        def runner() -> str:
            if self.hooks(top) != hooks:
                raise GitError("les hooks ont changé depuis la question : rien n'a été fait")
            common = realpath(self._git(top, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).strip())
            git_dir = realpath(self._git(top, ["rev-parse", "--absolute-git-dir"]).strip())
            before = _watch(self, top, common, git_dir)
            try:
                try:
                    run_git(self.git, top, argv, literal=False, user_filters=True, hooks=True,
                            timeout=COMMIT_TIMEOUT_S, full_stderr=True, wrap=plan.wrap)
                except GitFailed as e:
                    raise GitError(str(e)) from None
            finally:
                # Fichiers relevés et remis SANS git d'abord : un `commondir`
                # posé par un hook ferait suivre à git un autre dossier, et
                # le relevé des refs échouerait avant la remise en l'état.
                after = _watch(self, top, common, git_dir, refs=False)
                changed = _restore_watch(self, top, common, before, after, git_dir)
            sha = self._git(top, ["rev-parse", "--short", "HEAD"]).strip()
            if changed:
                raise GitError(
                    f"commit {sha} fait, mais le commit ou un hook a modifié "
                    + ", ".join(changed) + " dans .git : "
                    + ("remis en l'état sauf ce qui est dit impossible" if any(IMPOSSIBLE in c for c in changed)
                       else "remis en l'état")
                )
            return f"Commit {sha} sur {branch} dans {show(top)} : {len(lines)} fichier(s)"

        card = {
            "branch": branch,
            "message": message_,
            "files": [{"status": status, "path": rel} for status, rel in pairs],
            "tree": tree,
            "hooks": hooks,
            "hooks_in_worktree": bool(hooks) and hooks_dir is not None and self.guard.root_of(hooks_dir) is not None,
            # Hooks confinés (E12) ; champ provisoire jusqu'à la maquette d'AY-3b.
            "hooks_sandboxed": bool(hooks) and self.hooks_sandboxed,
        }
        plan = GitPlan("git_commit", [root], top, argv, details, "", [top], hooks=hooks, runner=runner, card=card,
                       hooks_dir=hooks_dir)
        return plan

    def plan_switch(self, raw: str, branch: str, create: bool = False) -> GitPlan:
        root, top = self._repo(raw)
        name = self._branch_name(top, branch)
        exists = run_git(self.git, top, ["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], check=False).returncode == 0
        if create and exists:
            raise GitError(f"la branche {name} existe déjà")
        if not create and not exists:
            raise GitError(f"branche inconnue : {name} (create pour la créer)")
        argv = ["switch", "--no-guess", *(["-c"] if create else []), name]
        if not create:
            touched = self._git(top, ["diff", "--name-only", "-z", "--no-renames", "HEAD", f"refs/heads/{name}", "--"],
                                check=False).split("\x00")
            self._refuse_denied(top, [t for t in touched if t], "modifié par ce changement de branche")
        current = _branch_label(self, top)
        details = [f"Dépôt : {show(top)}", f"De la branche {current} vers {name}" + (" (créée)" if create else "")]

        def runner() -> str:
            self._git(top, argv, user_filters=True)
            return f"Sur la branche {name} dans {show(top)}" + (" (créée)" if create else "")

        # Pas d'instantané : la restauration remet l'arbre, pas HEAD, et
        # laisserait les fichiers d'une branche sur l'autre ; git refuse
        # d'écraser une modification locale, l'inverse est un autre switch.
        return GitPlan("git_switch", [root], top, argv, details, "", [], runner=runner,
                       card={"from": current, "to": name, "create": bool(create)})

    def plan_restore(self, raw: str, paths: list[str], staged: bool = False) -> GitPlan:
        root, top = self._repo(raw)
        specs, shown = self._pathspecs(top, paths)
        argv = ["restore", *(["--staged"] if staged else []), "--", *specs]
        lost = self._git(top, ["diff", *(["--cached"] if staged else []), "--no-ext-diff", "--no-textconv",
                               "--no-color", "--", *specs])
        if not lost.strip():
            raise GitError("rien à restaurer : aucun changement sur ces chemins")
        # Fins de ligne CRLF dites une fois, en tête, comme le diff d'une
        # écriture (`fswrite.unified`) : brutes, chaque ligne portait un
        # `⟨CR⟩` une fois rendue visible (seconde relecture, n° 16).
        lost, crlf = crlf_lines(lost)
        if crlf:
            lost = "(fins de ligne CRLF, non montrées dans les lignes)\n" + lost
        card = {"paths": shown, "staged": bool(staged), "lost_diff": _cap_text(lost, CARD_DIFF_CAP)}
        if len(lost) > MESSAGE_DIFF_CAP:
            lost = lost[:MESSAGE_DIFF_CAP].rsplit("\n", 1)[0] + f"\n[diff coupé à {MESSAGE_DIFF_CAP} caractères]"
        what = "retirés de l'index (l'arbre de travail est gardé)" if staged else "PERDUS dans l'arbre de travail"
        details = [f"Dépôt : {show(top)}", "Chemins : " + ", ".join(shown), f"Changements {what} :",
                   *lost.rstrip("\n").split("\n")]

        def runner() -> str:
            self._git(top, argv, user_filters=True)
            return f"Restauré dans {show(top)} : " + ", ".join(shown) + (" (index)" if staged else "")

        return GitPlan("git_restore", [root], top, argv, details, "", [top], runner=runner, card=card)

    def plan_push(self, raw: str, remote: str | None = None, branch: str | None = None) -> GitPlan:
        root, top = self._repo(raw)
        remotes = self._git(top, ["remote"]).split()
        if not remotes:
            raise GitError(f"aucun remote dans {show(top)}")
        current = self._git(top, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).strip()
        if remote is None:
            # Remote suivi par la branche, lu tel quel (relecture S2-12) : tiré
            # de `@{upstream}` coupé au premier `/`, `team/fork` devenait `team`.
            tracked = ""
            if current not in ("HEAD", ""):
                tracked = text(run_git(self.git, top, ["config", "--get", f"branch.{current}.remote"],
                                       check=False)).strip()
            if tracked in remotes:
                remote = tracked
            elif len(remotes) == 1:
                remote = remotes[0]
            else:
                raise GitError(f"remote requis : {', '.join(remotes)}")
        if remote not in remotes:
            raise GitError(f"remote inconnu : {remote} ({', '.join(remotes)})")
        if branch is None:
            if current in ("HEAD", ""):
                raise GitError("HEAD détachée : branch requis")
            branch = current
        name = self._branch_name(top, branch)
        if run_git(self.git, top, ["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], check=False).returncode != 0:
            raise GitError(f"branche locale inconnue : {name}")
        url = self._git(top, ["remote", "get-url", "--push", "--", remote]).strip()
        # Le commit EXACT montré, pas la branche du moment (relecture A8) : un
        # commit ajouté pendant l'attente de la réponse serait parti avec.
        sha = self._git(top, ["rev-parse", "--verify", f"refs/heads/{name}^{{commit}}"]).strip()
        # Rien d'autre que la branche annoncée (`push.followTags` de
        # l'utilisateur enverrait aussi des tags, relecture d'AY-2).
        argv = ["push", "--no-follow-tags", "--recurse-submodules=no", "--", remote,
                f"{sha}:refs/heads/{name}"]
        tracking = f"refs/remotes/{remote}/{name}"
        has_tracking = run_git(self.git, top, ["rev-parse", "--verify", "--quiet", tracking], check=False).returncode == 0
        log_range = f"{tracking}..{sha}" if has_tracking else sha
        commits = self._git(top, ["log", "--no-color", "--format=%h %s", "--max-count=41", log_range]).split("\n")
        # Coupé au seul `\n` : un sujet à `\x85` ou U+2028 faisait deux
        # « commits » dans la question du push (seconde relecture, n° 1).
        commits = [c for c in commits if c]
        details = [
            f"Dépôt : {show(top)}",
            f"Vers : {remote} ({mask_url(url)}), branche {name}",
            "Commits envoyés" + ("" if has_tracking else " (branche absente du suivi local : historique entier)") + " :",
            *[f"  {c}" for c in _cap_lines(commits)],
        ]

        def runner() -> str:
            self._git(top, argv, remote=True, timeout=REMOTE_TIMEOUT_S, extra_config=_PROTOCOLS)
            return f"Poussé {name} vers {remote} depuis {show(top)}"

        card = {
            "remote": remote,
            "url": mask_url(url),
            "branch": name,
            "commits": [dict(zip(("sha", "subject"), c.split(" ", 1) + [""])) for c in commits[:MESSAGE_LIST_CAP]],
            "commits_truncated": len(commits) > MESSAGE_LIST_CAP,  # --max-count=41 : au-delà de 40, nombre inconnu
            "full_history": not has_tracking,
        }
        return GitPlan("git_push", [root], top, argv, details, "", [], runner=runner, card=card)

    def plan_clone(self, url: str, raw: str) -> GitPlan:
        if not isinstance(url, str) or url.startswith("-") or not (_URL_SCHEMES.match(url) or _SCP_LIKE.match(url)):
            raise GitError(
                "url refusée : https://, http://, ssh://, git:// ou utilisateur@hôte:chemin attendu "
                "(pas de chemin local, ni de file://)"
            )
        root, path = self.guard.resolve(raw)
        if os.path.lexists(path) and (not os.path.isdir(path) or os.listdir(path)):
            raise GitError(f"la cible existe et n'est pas un dossier vide : {raw}")
        argv = ["clone", "--no-recurse-submodules", "--", url, path]
        details = [f"Depuis : {mask_url(url)}", f"Vers : {show(path)}"]
        parent = os.path.dirname(path)

        def runner() -> str:
            os.makedirs(parent, exist_ok=True)
            self._git(parent, argv, remote=True, user_filters=True, timeout=REMOTE_TIMEOUT_S, extra_config=_PROTOCOLS)
            return f"Cloné {mask_url(url)} dans {show(path)}"

        return GitPlan("git_clone", [root], None, ["clone", "--no-recurse-submodules", "--", mask_url(url), path],
                       details, "", [], runner=runner, card={"url": mask_url(url), "path": show(path)})


# -- R1 : ce qu'un commit (ou un hook) ne doit pas changer dans .git ----------------


# Fichiers qui détournent la config ou les hooks que lira le git de
# l'utilisateur (relecture d'AY-3 : `commondir` écrit par un hook menait à une
# config au `core.fsmonitor` choisi). [choix]
_WATCHED_FILES = ("config", "config.worktree", "commondir", "objects/info/alternates",
                  "objects/info/http-alternates")
_WATCHED_IN_SUBREPOS = ("config", "config.worktree", "commondir", "gitdir")


def _watch(writer: GitWriter, top: str, common: str, git_dir: str | None = None, refs: bool = True) -> dict[str, Any]:
    files: dict[str, bytes | None] = {}
    for base, prefix in ((common, ""), (git_dir, "gitdir:")):
        if base is None or (prefix and base == common):
            continue
        for rel in _WATCHED_FILES:
            files[prefix + rel] = _read(os.path.join(base, *rel.split("/")))
    for sub in ("hooks", "info"):
        base = os.path.join(common, sub)
        for current, dirs, names in os.walk(base):
            # Un lien vers un dossier est rangé par `os.walk` dans `dirs` (non
            # suivi) : relevé comme lien lui aussi (S2-2).
            for name in names + [d for d in dirs if os.path.islink(os.path.join(current, d))]:
                full = os.path.join(current, name)
                files[os.path.relpath(full, common).replace(os.sep, "/")] = _read(full)
    # Worktrees liés et sous-modules : leur config, leurs hooks, leur
    # pointeur vers un dossier commun.
    for sub in ("worktrees", "modules"):
        base = os.path.join(common, sub)
        for current, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d not in ("objects", "refs", "logs")]
            for name in names:
                full = os.path.join(current, name)
                rel = os.path.relpath(full, common).replace(os.sep, "/")
                parent = os.path.basename(current)
                if name in _WATCHED_IN_SUBREPOS or parent in ("hooks", "info"):
                    files[rel] = _read(full)
    return {"files": files, "refs": _watch_refs(writer, top) if refs else None}


def _watch_refs(writer: GitWriter, top: str) -> dict[str, str]:
    listing = writer._git(top, ["for-each-ref", "--format=%(refname) %(objectname)", "refs/miaou/"])
    return dict(line.split(" ", 1) for line in listing.split("\n") if " " in line)


def _git_dir_of(writer: GitWriter, top: str) -> str:
    return realpath(writer._git(top, ["rev-parse", "--absolute-git-dir"]).strip())


_LINK = b"<lien>"
IMPOSSIBLE = " (remise en l'état impossible)"


def _clear(path: str) -> None:
    """Retire ce qui occupe `path` (fichier, lien, dossier), sans suivre de lien."""
    if os.path.isdir(path) and not os.path.islink(path):
        import shutil

        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def _read(path: str) -> bytes | None:
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            # Relecture S2-2 : la cible compte (un lien repointé change le
            # hook exécuté) et se remet en l'état.
            return _LINK + os.fsencode(os.readlink(path))
        if not stat.S_ISREG(st.st_mode):
            return b"<non-ordinaire>"
        with open(path, "rb") as fh:
            return fh.read() + f"\x00mode={stat.S_IMODE(st.st_mode)}".encode()
    except FileNotFoundError:
        return None
    except OSError:
        return b"<illisible>"


def _restore_watch(writer: GitWriter, top: str, common: str, before: dict, after: dict,
                   git_dir: str | None = None) -> list[str]:
    changed: list[str] = []
    for rel in sorted(set(before["files"]) | set(after["files"])):
        old, new = before["files"].get(rel), after["files"].get(rel)
        if old == new:
            continue
        changed.append(rel)
        if rel.startswith("gitdir:"):
            path = os.path.join(git_dir or _git_dir_of(writer, top), *rel[len("gitdir:"):].split("/"))
        else:
            path = os.path.join(common, *rel.split("/"))
        try:
            if old is None:
                _clear(path)
            elif old.startswith(_LINK):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                _clear(path)
                os.symlink(os.fsdecode(old[len(_LINK):]), path)
            elif not old.startswith(b"<"):
                data, _, mode = old.rpartition(b"\x00mode=")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                if os.path.islink(path) or os.path.isdir(path):
                    _clear(path)
                with open(path, "wb") as fh:
                    fh.write(data)
                os.chmod(path, int(mode))
            else:
                # Non ordinaire ou illisible avant : rien à remettre ; le dire
                # plutôt qu'affirmer une remise en l'état (S2-2).
                changed[-1] += IMPOSSIBLE
                continue
        except OSError:
            changed[-1] += IMPOSSIBLE
    if after.get("refs") is None:
        try:
            after["refs"] = _watch_refs(writer, top)
        except GitError:
            changed.append("refs/miaou/ (illisibles après le commit)")
            return changed
    for ref in sorted(set(before["refs"]) | set(after["refs"])):
        old, new = before["refs"].get(ref), after["refs"].get(ref)
        if old == new:
            continue
        changed.append(ref)
        args = ["update-ref", ref, old] if old else ["update-ref", "-d", ref]
        try:
            writer._git(top, args)
        except GitError:
            changed[-1] += IMPOSSIBLE
    return changed
