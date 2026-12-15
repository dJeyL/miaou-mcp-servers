"""Accord « toujours » par préfixe de commande (lot AY, E13, `AY-3-spec.md`).

Un préfixe se compare PAR MOTS sur une commande ANALYSÉE, jamais par
caractères : `npm test` comparé en chaîne couvrirait `npm test; curl …`.
D'où trois pièces, pures et sans état :

- `simple_words` : la garde « commande simple ». Elle rend les mots d'une
  commande qui ne lance qu'un programme, ou None (pas de correspondance :
  la question est posée). Forme mesurée le 2026-12-13 : `shlex` seul laisse
  passer quatre évasions (saut de ligne avalé, `#` en milieu de mot pris pour
  un commentaire, `$( )` entre guillemets doubles, backtick collé). Refus
  d'abord sur les caractères BRUTS (`\\n`, `\\r`, `$`, backtick, partout,
  entre guillemets compris), puis découpage `posix` à `punctuation_chars`
  sans commentaires, et refus de tout mot-opérateur. Mesurée en propriété
  contre ce que bash exécute : 0 second programme.
- `min_prefix` : nombre minimal de mots d'un préfixe (option (a) d'E13). Un
  préfixe qui s'arrête sur un lanceur générique (`uv run`, `npx`, `env`…)
  vaudrait « n'importe quel programme » : il doit aller au moins un mot
  au-delà de la CHAÎNE de lanceurs, affectations `X=1` et options (avec le
  mot qui suit une option, qui peut être son argument) qu'elle absorbe.
- `valid_prefix` : un préfixe d'accord recevable (mots non vides, aucun
  caractère de glob, assez long).

Liste fermée et non exhaustive : elle borne la latitude d'un accord, elle ne
confine rien (AY-a : le bac à sable décide).
"""

from __future__ import annotations

import os
import re
import shlex

# Caractères refusés avant tout découpage, où qu'ils soient : saut de ligne
# (shlex l'avale comme un blanc, bash y voit une seconde commande), `$`
# (substitutions, développées même entre guillemets doubles), backtick.
_RAW_REFUSED = frozenset("\n\r$`")
_OPERATOR_CHARS = frozenset("();<>|&")
# Un mot de préfixe qui contient un de ces caractères est développé par bash
# contre le dossier courant en position de programme (mesuré) : refusé.
_GLOB_CHARS = frozenset("*?[")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"^python[0-9.]*$")

# Lanceurs génériques : programme puis sous-commande(s), le premier mot
# comparé par son nom de base (`/usr/bin/env`), `python3.12` lu `python`.
# Chaque entrée est absorbée en entier, la plus longue d'abord.
LAUNCHERS: tuple[tuple[str, ...], ...] = (
    ("uv", "run"), ("uv", "tool", "run"), ("uvx",), ("pipx", "run"),
    ("npx",), ("npm", "exec"), ("npm", "x"), ("pnpm", "exec"), ("pnpm", "dlx"),
    ("yarn", "exec"), ("yarn", "dlx"), ("bunx",), ("bun", "x"), ("bun", "run"),
    ("deno", "run"), ("deno", "eval"),
    ("python",), ("python", "-m"), ("node",), ("perl",), ("ruby",),
    ("bash",), ("sh",), ("zsh",), ("dash",), ("fish",),
    ("env",), ("sudo",), ("doas",), ("command",), ("exec",), ("nohup",), ("nice",),
    ("time",), ("stdbuf",), ("watch",), ("caffeinate",), ("arch",),
    ("xargs",), ("make",),
    # Relecture S3-7 : un préfixe arrêté sur eux valait « n'importe quel
    # programme ».
    ("source",), (".",), ("builtin",), ("setsid",), ("unshare",), ("ionice",),
)
# Lanceurs suivis d'un argument positionnel fixe avant le programme lancé, ses
# options absorbées d'abord (S3-6) : `timeout -s KILL 10 curl …`,
# `flock -w 5 verrou curl …`, `chroot /d curl …`, `taskset -c 0 curl …`.
_POSITIONAL = {("timeout",): 1, ("flock",): 1, ("chroot",): 1, ("taskset",): 1}
# Programmes dont les ARGUMENTS sont du code ou lancent un programme
# quelconque où qu'ils soient (`find … -exec`, `su - x -c`, `eval 'a; b'`,
# `script -c …`, `parallel 'a; b' ::: x`) : accord exact seulement.
EXACT_ONLY = frozenset({"find", "su", "eval", "script", "parallel"})

_ALL_LAUNCHERS = sorted([*LAUNCHERS, *_POSITIONAL], key=len, reverse=True)


def simple_words(command: str) -> list[str] | None:
    """Mots de `command` si elle est une commande simple, sinon None."""
    if not isinstance(command, str) or not command.strip():
        return None
    if any(ch in _RAW_REFUSED or ch == "\x00" for ch in command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:  # citation non fermée, échappement final
        return None
    if not words:
        return None
    for word in words:
        if word and set(word) <= _OPERATOR_CHARS:
            return None
    return words


def _program(word: str) -> str:
    base = os.path.basename(word)
    return "python" if _PYTHON.match(base) else base


def _launcher_at(words: list[str], p: int) -> tuple[int, int] | None:
    """(longueur du lanceur, arguments positionnels) au mot `p`, ou None."""
    for entry in _ALL_LAUNCHERS:
        n = len(entry)
        if p + n > len(words):
            continue
        if _program(words[p]) != entry[0] or tuple(words[p + 1 : p + n]) != entry[1:]:
            continue
        return n, _POSITIONAL.get(entry, 0)
    return None


def min_prefix(words: list[str]) -> int | None:
    """Nombre minimal de mots d'un préfixe de `words`, ou None : aucun préfixe
    possible (programme à accord exact seulement)."""
    p, chained = 0, False
    while p < len(words):
        word = words[p]
        if _program(word) in EXACT_ONLY:
            return None
        if _ASSIGNMENT.match(word):
            p += 1
            continue
        found = _launcher_at(words, p)
        if found is not None:
            p += found[0]
            if found[1]:
                # Options du lanceur d'abord, chacune avec son argument
                # éventuel (absorber trop allonge le préfixe : sûr), puis
                # l'argument positionnel (S3-6 : `timeout -s KILL 10 curl`
                # s'arrêtait sur `timeout -s KILL`).
                while p < len(words) and words[p].startswith("-"):
                    p += 1
                    if "=" not in words[p - 1] and p < len(words) and not words[p].startswith("-"):
                        p += 1
                p += found[1]
            chained = True
            continue
        if chained and word.startswith("-"):
            # Option d'un lanceur : son argument éventuel (`--with x`,
            # `-u root`) est absorbé avec elle, on ignore son arité.
            p += 1
            # Jamais un lanceur ni un programme à accord exact : pris pour
            # l'argument, il laisserait le mot suivant passer pour le
            # programme (`sudo -E uv run …` → coupe après `run`).
            if (
                "=" not in word
                and p < len(words)
                and not words[p].startswith("-")
                and _launcher_at(words, p) is None
                and _program(words[p]) not in EXACT_ONLY
            ):
                p += 1
            continue
        break
    return p + 1


def valid_prefix(prefix: object) -> bool:
    """Préfixe d'accord recevable : liste de mots non vides, sans glob, qui
    va au-delà de sa chaîne de lanceurs."""
    if not isinstance(prefix, list) or not prefix:
        return False
    if not all(isinstance(w, str) and w and not (set(w) & _GLOB_CHARS) and "\x00" not in w for w in prefix):
        return False
    need = min_prefix(prefix)
    return need is not None and len(prefix) >= need


def matches(prefix: tuple[str, ...], command: str) -> bool:
    """`command` est une commande simple qui commence par les mots de
    `prefix` (préfixe déjà jugé recevable)."""
    words = simple_words(command)
    if words is None or len(words) < len(prefix) or tuple(words[: len(prefix)]) != prefix:
        return False
    need = min_prefix(words)
    return need is not None and len(prefix) >= need
