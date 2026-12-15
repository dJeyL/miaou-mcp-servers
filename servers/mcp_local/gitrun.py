"""Lancement de git sans rien exécuter de la config de l'utilisateur.

Chaque appel neutralise ce qui pourrait lancer un programme ou réécrire le
dépôt (AY-1-spec § 7) : fsmonitor, pager, diff externe, hooks, signature
affichée par `log` ; `GIT_OPTIONAL_LOCKS=0` (un `status` ne réécrit pas
l'index) ; `GIT_LITERAL_PATHSPECS=1` (un chemin n'est jamais une « magic
pathspec ») ; environnement reconstruit en liste blanche, sans aucune clef
d'API du proxy. Délai borné, processus tué au-delà.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

GIT_TIMEOUT_S = 30.0
FULL_STDERR_CAP = 4000

# Variables transmises à git, et elles seules.
_ENV_WHITELIST = (
    "PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMROOT", "SystemRoot",
    "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "XDG_CONFIG_HOME",
)

# `core.hooksPath` pointé sur le périphérique nul plutôt que laissé vide : une
# valeur vide se lirait comme un chemin relatif à l'arbre de travail. [choix]
BASE_CONFIG = (
    "core.fsmonitor=false",
    "core.pager=cat",
    "diff.external=",
    f"core.hooksPath={os.devnull}",
    "core.quotePath=false",
    "color.ui=false",
    "log.showSignature=false",
    "status.submoduleSummary=false",
    # Aucun dépôt « bare » découvert implicitement : le modèle peut écrire dans
    # une racine un dossier HEAD + config + objects/ + refs/ que git prend pour
    # un dépôt, avec un `filter.<x>.clean` de son choix ; un instantané y
    # exécutait la commande (relecture d'AY-2, vérifié). Seuls les dépôts à
    # `.git` (dossier ou fichier, que les outils `fs` ne peuvent pas créer)
    # sont trouvés.
    "safe.bareRepository=explicit",
)


def filter_overrides(git: str, cwd: str) -> tuple[str, ...]:
    """Neutralise chaque pilote de filtre configuré (`filter.<nom>.clean`,
    `smudge`, `process`) : git n'a pas d'interrupteur global, et un `status`
    ou un `diff` lance le `clean` d'un fichier dont l'état a bougé (git-lfs
    compris). Valeur vide = pas de filtre (mesuré). Lire la config n'exécute
    rien. Prix : un fichier LFS modifié se compare sur ses octets bruts."""
    try:
        proc = subprocess.run(
            [git, "config", "--null", "--name-only", "--get-regexp", r"^filter\."],
            cwd=cwd, env=git_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        # Relecture S1-7 : seule défense contre `filter.<x>.clean` ; fermée
        # sur erreur, la commande ne tourne pas sans elle.
        raise GitFailed("lecture des filtres de la config git trop longue (10 s) : commande non lancée") from None
    except OSError as e:
        raise GitFailed(f"lecture des filtres de la config git impossible ({e.strerror or e}) : commande non lancée") from None
    names = set()
    for key in proc.stdout.decode("utf-8", errors="replace").split("\x00"):
        if key.startswith("filter.") and key.count(".") >= 2:
            names.add(key[len("filter."):].rsplit(".", 1)[0])
    out: list[str] = []
    for name in sorted(names):
        out += [f"filter.{name}.clean=", f"filter.{name}.smudge=", f"filter.{name}.process=",
                f"filter.{name}.required=false"]
    return tuple(out)


class GitFailed(Exception):
    """git a échoué (code non nul, délai, binaire absent). Message lisible."""


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: bytes
    stderr: str


# Variables ajoutées pour un geste vers un remote (push, clone) : l'agent SSH
# et la commande SSH de l'utilisateur, ses identifiants étant la voie prévue
# (AY-f). [choix]
REMOTE_ENV = ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "GIT_SSH", "GIT_SSH_COMMAND")


def git_env(literal: bool = True, remote: bool = False) -> dict[str, str]:
    keys = _ENV_WHITELIST + (REMOTE_ENV if remote else ())
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if literal:
        # `check-ignore` le refuse (« pathspec magic not supported ») : il
        # prend des chemins, pas des pathspecs.
        env["GIT_LITERAL_PATHSPECS"] = "1"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    return env


def run_git(
    git: str,
    cwd: str,
    args: list[str],
    *,
    timeout: float = GIT_TIMEOUT_S,
    check: bool = True,
    literal: bool = True,
    user_filters: bool = False,
    hooks: bool = False,
    remote: bool = False,
    extra_env: dict[str, str] | None = None,
    extra_config: tuple[str, ...] = (),
    input_bytes: bytes | None = None,
    full_stderr: bool = False,
    wrap: "Callable[[list[str], dict[str, str]], tuple[list[str], dict[str, str], tuple[int, ...], Callable[[], None]]] | None" = None,
) -> GitResult:
    """`user_filters` : garder les filtres `clean`/`smudge` configurés par
    l'utilisateur (git-lfs), pour une écriture dont ils font la fidélité
    (instantané, Q8 ; add, switch, restore, commit : AY-2). `hooks` : laisser
    `core.hooksPath` à l'utilisateur (commit, AY-i). `remote` : agent SSH
    transmis. `wrap` : lancement confiné (commit à hooks sous bac à sable,
    AY-3 § 9) — rend (argv, environnement, fds à transmettre, nettoyage)."""
    cmd = [git, "--no-pager"]
    # Avec hooks : ni `core.hooksPath`, ni `diff.external=`. Les `-c` passent
    # aux hooks par GIT_CONFIG_PARAMETERS, et `diff.external` vide fait mourir
    # tout `git diff` d'un hook (« external diff died ») : un hook qui lit la
    # diff indexée (TODO, secrets) ne voyait plus rien et laissait passer
    # (mesuré le 2026-12-12, banc W8). Les diffs de `local` lui-même passent
    # `--no-ext-diff`.
    config = BASE_CONFIG if not hooks else tuple(
        c for c in BASE_CONFIG if not c.startswith(("core.hooksPath=", "diff.external=")))
    for item in config + (() if user_filters else filter_overrides(git, cwd)) + extra_config:
        cmd += ["-c", item]
    cmd += args
    env = git_env(literal, remote)
    if extra_env:
        env.update(extra_env)
    pass_fds: tuple[int, ...] = ()
    cleanup: Callable[[], None] = lambda: None
    if wrap is not None:
        cmd, env, pass_fds, cleanup = wrap(cmd, env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            **({"input": input_bytes} if input_bytes is not None else {"stdin": subprocess.DEVNULL}),
            capture_output=True,
            timeout=timeout,
            pass_fds=pass_fds,
        )
    except subprocess.TimeoutExpired:
        raise GitFailed(f"git {args[0]} : délai de {timeout:g} s dépassé, processus tué") from None
    except OSError as e:
        raise GitFailed(f"git introuvable ou non exécutable ({e.strerror or e})") from None
    except ValueError:  # caractère nul dans un argument (relecture d'AY-2)
        raise GitFailed(f"git {args[0]} : caractère nul refusé dans un argument") from None
    finally:
        cleanup()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if check and proc.returncode != 0:
        if full_stderr and stderr:
            # Sortie d'un hook (lint, tests) : le modèle en a besoin pour
            # corriger ; la fin, bornée. [choix]
            tail = stderr[-FULL_STDERR_CAP:]
            cut = "[début coupé]\n" if len(stderr) > FULL_STDERR_CAP else ""
            raise GitFailed(f"git {args[0]} a échoué (code {proc.returncode}) :\n{cut}{tail}")
        raise GitFailed(f"git {args[0]} : {cause(stderr) or f'code {proc.returncode}'}")
    return GitResult(proc.returncode, proc.stdout, stderr)


def cause(stderr: str) -> str:
    """Ligne de stderr qui dit POURQUOI git a échoué (relecture S2-6) : la
    première qui commence par `fatal:`, `error:` ou ` ! ` (référence refusée
    d'un push), sinon la dernière non vide. La première ligne est souvent de
    l'information (« Cloning into… », « To <url> ») : la garder perdait la
    cause, que le modèle lit au pied de la lettre."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("fatal:", "error:", " ! ")):
            return line.strip()
    return lines[-1].strip() if lines else ""


def text(result: GitResult) -> str:
    return result.stdout.decode("utf-8", errors="replace")
