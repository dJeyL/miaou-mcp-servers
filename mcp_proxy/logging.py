"""Log au format uvicorn, partagé par tout le paquet.

Module volontairement sans dépendance interne : `_log` est appelé depuis le
serveur, l'auth entrante et l'auth sortante, et le poser plus haut créerait un
cycle d'imports entre ces modules.

Quatre écrivains se partagent la console : le proxy (`_emit`), uvicorn
(`uvicorn_log_config`), les bibliothèques qui journalisent à la racine
(`log_libraries`) et les traces de `--debug-auth` (`DebugFormatter`). Tous
suivent ici les mêmes couleurs et le même horodatage.
"""

from __future__ import annotations

import copy
import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import AccessFormatter, DefaultFormatter

# Couleurs d'uvicorn.logging.ColourizedFormatter : vert pour INFO, jaune pour
# WARNING, rouge pour ERROR (réservé à une panne : un avertissement rouge se
# lirait en panne).
_COLOURS = {"DEBUG": "36", "INFO": "32", "WARNING": "33", "ERROR": "31"}
_DIM = "2"

#: Horodatage des lignes (`--log-timestamps`, clef `log_timestamps`). Lu à
#: chaque ligne, jamais à la construction d'un formateur : `--debug-auth` pose
#: le sien avant que la config ne soit lue.
_timestamps = False


def set_timestamps(enabled: bool) -> None:
    global _timestamps
    _timestamps = enabled


def _use_colour(stream: Any) -> bool:
    """Sur un terminal seulement (ni fichier, ni tube, ni `docker logs`), et
    pas si $NO_COLOR est posée et non vide (no-color.org)."""
    return stream.isatty() and not os.environ.get("NO_COLOR")


def _paint(text: str, code: str, colour: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if colour else text


def highlight(text: str) -> str:
    """Ce que l'opérateur doit repérer et recopier d'une ligne du journal, en
    gras et vidéo inverse : lisible sur fond clair comme sombre, et distinct des
    teintes de niveau. Tel quel sans couleurs."""
    return _paint(f" {text} ", "1;7", True) if _use_colour(sys.stderr) else text


def _stamp(created: float, colour: bool) -> str:
    """Date en tête de ligne, espace compris, ou rien. Heure locale, au format
    par défaut du module `logging`."""
    if not _timestamps:
        return ""
    date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
    return _paint(f"{date},{int(created * 1000) % 1000:03d}", _DIM, colour) + " "


# Journal coupé le temps d'un `muted()` : la validation d'une config modifiée
# (lot AV) rejoue les fonctions du démarrage, qui journalisent ce qu'elles
# construisent. Ces lignes décriraient un démarrage qui n'a pas lieu. Une
# variable de contexte et non un drapeau global : `asyncio.to_thread` la
# recopie, et une requête servie pendant ce temps journalise normalement.
_muted: ContextVar[bool] = ContextVar("miaou_proxy_log_muted", default=False)


@contextmanager
def muted() -> Iterator[None]:
    token = _muted.set(True)
    try:
        yield
    finally:
        _muted.reset(token)


def _emit(level: str, message: str) -> None:
    if _muted.get():
        return
    colour = _use_colour(sys.stderr)
    # Comme uvicorn.logging.ColourizedFormatter : seul le levelname est
    # colorisé, le ':' et le séparateur restent neutres.
    levelname = _paint(level, _COLOURS[level], colour)
    # uvicorn : séparateur de (8 - len(levelname)) espaces dans levelprefix,
    # plus l'espace du format "%(levelprefix)s %(message)s" — soit 5 pour INFO,
    # 2 pour WARNING, 4 pour ERROR.
    separator = " " * (8 - len(level)) + " "
    print(f"{_stamp(time.time(), colour)}{levelname}:{separator}{message}", file=sys.stderr)


def _log(message: str) -> None:
    """Ligne de log au format uvicorn (préfixe `INFO:` vert), sur stderr.

    Couleur seulement si stderr est un TTY : redirigé vers un fichier ou un
    pipe, on ne veut pas d'échappements ANSI dans le log.
    """
    _emit("INFO", message)


def _warn(message: str) -> None:
    """Comme `_log`, au niveau `WARNING:` (jaune si TTY) : ce que l'opérateur
    doit corriger, sans que le démarrage en soit empêché."""
    _emit("WARNING", message)


def _error(message: str) -> None:
    """Comme `_log`, au niveau `ERROR:` (rouge si TTY) : une panne. Un message
    multi-lignes (trace Python) part tel quel, ses lignes suivantes sans
    préfixe, comme les traces qu'uvicorn imprime lui-même."""
    _emit("ERROR", message)


def log_server_line(level: str, message: str) -> None:
    """Puits de `mcp_base.server_log`, posé par `main()` : les lignes d'un
    serveur inprocess prennent le format du journal du proxy."""
    _emit(level, message)


class ProxyDefaultFormatter(DefaultFormatter):
    """Lignes générales d'uvicorn, horodatées sur demande."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        return _stamp(record.created, self.use_colors) + super().formatMessage(record)


class ProxyAccessFormatter(AccessFormatter):
    """Lignes d'accès d'uvicorn, horodatées sur demande, adresse du client
    estompée. Ne touche pas au record, partagé entre les handlers."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        shown = copy.copy(record)
        client, *rest = record.args  # type: ignore[misc]
        shown.args = (_paint(str(client), _DIM, self.use_colors), *rest)
        return _stamp(record.created, self.use_colors) + super().formatMessage(shown)


class DebugFormatter(logging.Formatter):
    """Traces de `--debug-auth` (stderr) : `DEBUG:` quel que soit le niveau
    d'origine, nom du logger estompé."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        colour = _use_colour(sys.stderr)
        return (
            f"{_stamp(record.created, colour)}{_paint('DEBUG', _COLOURS['DEBUG'], colour)}:    "
            f"{_paint(record.name, _DIM, colour)} {record.message}"
        )


def uvicorn_log_config() -> dict[str, Any]:
    """La config de log d'uvicorn, avec nos formateurs. Les couleurs se jugent
    par flux (l'accès sort sur stdout, le reste sur stderr), comme uvicorn, qui
    ignore $NO_COLOR."""
    config = copy.deepcopy(LOGGING_CONFIG)
    config["formatters"]["default"].update(
        {"()": ProxyDefaultFormatter, "use_colors": _use_colour(sys.stderr)}
    )
    config["formatters"]["access"].update(
        {"()": ProxyAccessFormatter, "use_colors": _use_colour(sys.stdout)}
    )
    return config


def log_libraries() -> None:
    """Les lignes des bibliothèques qui remontent à la racine du logging (SDK
    MCP, httpx2), au format du journal. À appeler avant le premier `MCPServer` :
    son constructeur pose sinon un handler qui écrit le message nu. Même niveau
    que lui, donc les mêmes lignes ; sans effet si la racine en a déjà un."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        ProxyDefaultFormatter("%(levelprefix)s %(message)s", use_colors=_use_colour(sys.stderr))
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler])
