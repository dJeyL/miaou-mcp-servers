"""Appairage de MIAOU avec le proxy, pour le serveur `local` (relecture croisée
d'AY, A1).

**Pourquoi.** Le mode d'une conversation, ses accords et les réponses aux
questions d'approbation viennent du client. La garde B3 (`origin_guard.local_client`)
tenait les pages web à l'écart, pas un programme de la machine : une commande
`bash` à réseau ouvert joignait le proxy en loopback, sans `Origin`, s'envoyait
`local__bash` en `unrestricted` et sortait de son bac à sable (relecture S3-1).
Le serveur `local` ne sert donc plus que MIAOU, APPAIRÉ : le proxy exige une
clef que seul MIAOU détient.

**Parcours.** Au démarrage, quand un serveur `local` est servi, le proxy
journalise un CODE (10 caractères, ~49 bits) dans son terminal. L'utilisateur
le saisit une fois dans MIAOU, qui l'échange par `miaou/local/pair` contre une
CLEF (`token_urlsafe(32)`) gardée avec la carte du serveur et renvoyée dans
l'en-tête `Miaou-Local-Key` de chaque requête. Le proxy ne garde que
l'empreinte SHA-256 des clefs, sous `state/local-pairing.json` (0600 ;
Windows : étiquette Medium `NO_READ_UP`, une commande tourne en Low). Jamais
« le premier client gagne » : `miaou/lifecycle/restart` permettrait à une
commande de provoquer la course et de la gagner.

Un code réussi est remplacé par un nouveau (un second navigateur s'appaire avec
lui) ; un code faux coûte une seconde, sous verrou : la force brute est
impraticable. Le code n'est ni écrit sur disque ni rendu par une méthode.

**Surfaces verrouillées** (et elles seules) : `tools/call` d'un upstream `local`
(rounds MRTR compris : ce sont des `tools/call`), `miaou/local/status`,
`miaou/local/restore`, et `miaou/lifecycle/restart` quand un `local` est servi.
Une requête sans HTTP (transport en mémoire, même processus) passe.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any, Callable

import mcp.types as types
from mcp.shared.exceptions import MCPError

from .logging import _log, highlight

HEADER = "miaou-local-key"
PAIR_METHOD = "miaou/local/pair"
FILE_NAME = "local-pairing.json"

REQUIRED = "LOCAL_PAIRING_REQUIRED"
CODE_REFUSED = "LOCAL_PAIRING_CODE_REFUSED"
CONFINED_PEER = "LOCAL_CONFINED_PEER"

# Sans 0/O, 1/I/L, U : lisible et dictable. 30 symboles, 10 caractères.
ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
CODE_LENGTH = 10
FAILURE_DELAY_S = 1.0


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def show_code(code: str) -> str:
    half = len(code) // 2
    return f"{code[:half]}-{code[half:]}"


def normalize_code(raw: Any) -> str:
    """Saisie de l'utilisateur : casse, espaces et tirets ignorés."""
    if not isinstance(raw, str):
        return ""
    return "".join(ch for ch in raw.upper() if ch not in " -\t")


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


class PairParams(types.RequestParams):
    code: str


class PairResult(types.Result):
    key: str


def _refusal(code: str, message: str) -> MCPError:
    return MCPError(types.INVALID_REQUEST, message, data={"code": code})


def _protect_windows(path: Path) -> None:  # pragma: no cover - Windows
    """Étiquette Medium explicite `NO_WRITE_UP | NO_READ_UP` : une commande en
    Low IL ne lit pas le fichier (l'étiquette implicite n'interdit que
    l'écriture)."""
    import ctypes
    from ctypes import wintypes as W

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    P = ctypes.c_void_p
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [W.LPCWSTR, W.DWORD, ctypes.POINTER(P), P]
    adv.GetSecurityDescriptorSacl.argtypes = [P, ctypes.POINTER(W.BOOL), ctypes.POINTER(P), ctypes.POINTER(W.BOOL)]
    adv.SetNamedSecurityInfoW.argtypes = [W.LPWSTR, ctypes.c_int, W.DWORD, P, P, P, P]
    adv.SetNamedSecurityInfoW.restype = W.DWORD
    k32.LocalFree.argtypes = [P]
    sd = P()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW("S:(ML;;NWNR;;;ME)", 1, ctypes.byref(sd), None):
        raise OSError(ctypes.get_last_error(), "descripteur d'étiquette invalide")
    try:
        present, defaulted, sacl = W.BOOL(), W.BOOL(), P()
        if not adv.GetSecurityDescriptorSacl(sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorSacl")
        # SE_FILE_OBJECT = 1, LABEL_SECURITY_INFORMATION = 0x10
        rc = adv.SetNamedSecurityInfoW(str(path), 1, 0x10, None, None, None, sacl)
        if rc:
            raise OSError(rc, f"étiquette impossible à poser : {path}")
    finally:
        k32.LocalFree(sd)


class Pairing:
    """`path` : fichier des empreintes ; None = en mémoire (tests)."""

    def __init__(self, path: Path | None, *, log: Callable[[str], None] = _log) -> None:
        self.path = Path(path) if path is not None else None
        self._log = log
        self._digests: set[str] = self._load()
        self.code = new_code()
        self._lock = asyncio.Lock()
        # Crochet posé par le lifespan (Windows) : le pair de la requête
        # est-il une commande confinée ? (`(request) -> bool`)
        self.peer_confined: Callable[[Any], bool] | None = None
        # Un serveur `local` est-il servi ? Posé par le lifespan ; ne
        # verrouille `miaou/lifecycle/restart` que dans ce cas.
        self.active = False

    # -- état ------------------------------------------------------------------

    def _load(self) -> set[str]:
        if self.path is None or not self.path.exists():
            return set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # Illisible : aucune clef reconnue (fermé), et dit.
            self._log(f"Appairage : {self.path} illisible ({e}) ; MIAOU devra être appairé de nouveau.")
            return set()
        keys = data.get("keys") if isinstance(data, dict) else None
        return {k for k in keys if isinstance(k, str) and len(k) == 64} if isinstance(keys, list) else set()

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"keys": sorted(self._digests)}, f)
        os.replace(tmp, self.path)
        if sys.platform == "win32":  # pragma: no cover - Windows
            _protect_windows(self.path)

    @property
    def paired_count(self) -> int:
        return len(self._digests)

    def add_key(self, key: str) -> None:
        """Enregistre une clef (tests, et `pair`)."""
        self._digests.add(_digest(key))
        self._save()

    def announce(self) -> None:
        state = (f"{self.paired_count} navigateur(s) déjà appairé(s)" if self._digests
                 else "aucun navigateur appairé")
        self._log(
            f"Appairage de MIAOU (serveur local) : code {highlight(show_code(self.code))} — à saisir dans MIAOU "
            f"quand il le demande ({state})."
        )

    # -- garde -----------------------------------------------------------------

    def paired(self, request: Any) -> bool:
        if request is None:
            return True  # transport en mémoire : même processus
        headers = getattr(request, "headers", None)
        key = headers.get(HEADER) if headers is not None else None
        if not isinstance(key, str) or not key:
            return False
        digest = _digest(key.strip())
        return any(hmac.compare_digest(digest, known) for known in self._digests)

    def _refuse_confined(self, request: Any) -> None:
        if request is not None and self.peer_confined is not None and self.peer_confined(request):
            raise _refusal(
                CONFINED_PEER,
                "Refusé : la requête vient d'une commande lancée par le serveur `local`.",
            )

    def check(self, ctx: Any) -> None:
        """Lève `LOCAL_PAIRING_REQUIRED` si la requête ne porte pas une clef
        connue."""
        request = getattr(ctx, "request", None)
        self._refuse_confined(request)
        if not self.paired(request):
            raise required_error()

    # -- méthode ---------------------------------------------------------------

    async def pair(self, raw_code: Any) -> str:
        # Seconde relecture, n° 10 : la pause d'un échec se prenait SOUS le
        # verrou ; N faux codes concurrents faisaient attendre N pauses au
        # vrai. Comparaison et rotation sous verrou, pause hors verrou. La
        # pause ne borne plus le débit d'essais concurrents : c'est la taille
        # du code (50 bits) qui rend la force brute impraticable.
        async with self._lock:
            given = normalize_code(raw_code)
            accepted = bool(given) and hmac.compare_digest(given.encode(), self.code.encode())
            if accepted:
                key = secrets.token_urlsafe(32)
                self.add_key(key)
                self.code = new_code()
                self._log("Appairage : un navigateur appairé.")
                self.announce()
                return key
        await _failure_pause()
        raise _refusal(
            CODE_REFUSED,
            "Code d'appairage refusé : saisir celui que le terminal du proxy affiche.",
        )


async def _failure_pause() -> None:
    await asyncio.sleep(FAILURE_DELAY_S)


def required_error() -> MCPError:
    return _refusal(
        REQUIRED,
        "Serveur `local` : MIAOU doit être appairé avec ce proxy. Saisir dans MIAOU le code "
        "d'appairage que le terminal du proxy affiche.",
    )


def closed_check(ctx: Any) -> None:
    """Garde sans appairage configuré : tout ce qui arrive par HTTP est refusé
    (un oubli de câblage ne rouvre rien)."""
    if getattr(ctx, "request", None) is not None:
        raise required_error()
