"""Extension `miaou/local` (lot AY, AY-j partie lecture) : ce que MIAOU doit
savoir des serveurs `local` pour afficher leur carte (racines, plafonds,
familles, bac à sable, modes appliqués, état git de chaque racine).

Extension du PROXY et non du serveur (décision P4 d'AY-1) : le proxy ne relaie
aucune extension d'upstream hors Skills. Chaque serveur `local` inprocess
expose `miaou_local_status(mcp_server)`, fonction Python que le proxy appelle
sans passer par MCP ; la réponse les agrège par nom d'upstream (= préfixe
d'outil), plusieurs instances étant possibles (`build(config)`).

Deux méthodes, absentes de `tools/list` : le modèle n'y a pas accès.
Déclarées seulement si un serveur `local` a démarré.

- `miaou/local/status`, sans paramètre ni écriture, sous la garde
  `origin_guard.local_client` (B3 : MIAOU sous `/app/`, ou un processus local
  sans `Origin`) puis la clef d'appairage, comme les outils `local__*` au
  relais (`server.py`). État
  git recalculé à chaque appel, borné à 2 s par racine.
- `miaou/local/restore` (AY-2, C10, qui amende AY-j « sans méthode
  d'écriture ») : `{server, checkpoint}` → revient à l'état d'un instantané
  (jeton du `_meta` d'un résultat d'écriture). Garde `loopback_same_origin`,
  comme les secrets volatils, plus un pair loopback : une page web d'une autre
  origine, ou une machine du réseau, est refusée. Un PROCESSUS local pose
  les en-têtes qu'il veut et passe cette garde ; c'est la clef d'appairage qui
  l'arrête (une commande `bash` en est un, qui n'a pas les droits de
  l'utilisateur sur le disque). Le jeton n'authentifie rien (chemin et ref,
  prévisibles) : il désigne.
- `miaou/local/pair` (relecture A1) : `{code}` → `{key}`, l'appairage de
  MIAOU (`pairing.py`). Sous la garde `local_client`, sans clef évidemment.

Les deux premières, comme les outils `local__*`, exigent en plus la clef
d'appairage (`Pairing.check`) : un programme de la machine pose les en-têtes
qu'il veut, et une commande `bash` à réseau ouvert en est un (relecture S3-1).
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import mcp.types as types
from mcp.server import Server

from mcp.shared.exceptions import MCPError

from .logging import _warn
from .origin_guard import local_client, loopback_same_origin
from .pairing import PAIR_METHOD, PairParams, PairResult, closed_check, required_error
from .upstream import InProcessUpstream, Upstream

EXTENSION_ID = "miaou/local"
STATUS_METHOD = "miaou/local/status"
RESTORE_METHOD = "miaou/local/restore"
STATUS_HOOK = "miaou_local_status"
RESTORE_HOOK = "miaou_local_restore"
CLOSE_PORT_HOOK = "miaou_local_close_port"
PEER_HOOK = "miaou_local_peer_confined"

ORIGIN_REFUSED = "LOCAL_ORIGIN_REFUSED"
UNKNOWN_SERVER = "LOCAL_UNKNOWN_SERVER"
RESTORE_FAILED = "LOCAL_RESTORE_FAILED"


class StatusParams(types.RequestParams):
    pass


class StatusResult(types.Result):
    servers: dict[str, Any]


class RestoreParams(types.RequestParams):
    server: str
    checkpoint: str


class RestoreResult(types.Result):
    restored: list[str]
    removed: list[str]
    undo: str | None


def _refusal(code: str, message: str, level: int = types.INVALID_REQUEST) -> MCPError:
    return MCPError(level, message, data={"code": code})


WINDOWS = sys.platform == "win32"


def release_orphan_labels() -> None:
    """Relecture S4-9 : sous Windows, aucun serveur `local` démarré = les
    étiquettes d'intégrité qu'un démarrage précédent a posées (inventaire
    `state/local/labels.json`) sont retirées ; sans quoi une entrée mise à
    `disabled` laissait ses racines en Low pour toujours. Une entrée `local`
    qui démarre fait ce ménage elle-même (`LabelBook`)."""
    if not WINDOWS:
        return
    try:
        import mcp_local
    except Exception as e:  # pragma: no cover - module absent du clone
        _warn(f"étiquettes de `local` non retirées : {e}")
        return
    mcp_local.remove_orphan_labels()


def is_local_upstream(upstream: Any) -> bool:
    """Un upstream inprocess dont le module expose le crochet d'état EST un
    serveur `local`."""
    return isinstance(upstream, InProcessUpstream) and getattr(upstream._module, STATUS_HOOK, None) is not None


def origin_refused(port: int | None) -> MCPError:
    where = f"http://127.0.0.1:{port}/app/" if port else "/app/ de ce proxy"
    return _refusal(
        ORIGIN_REFUSED,
        f"Outils `local` : seul MIAOU servi par ce proxy ({where}) peut les appeler ; "
        f"pas une autre page web, ni MIAOU ouvert en file://.",
    )


def guard_local_client(ctx: Any, port: int | None) -> None:
    """B3 : refuse tout ce qui n'est ni MIAOU sous `/app/` ni un processus
    local sans `Origin` (`origin_guard.local_client`). Ce dernier passe ici,
    pas la clef d'appairage qui suit (`Pairing.check`)."""
    if not local_client(getattr(ctx, "request", None), port):
        raise origin_refused(port)


class LocalStatus:
    def __init__(self, upstreams: dict[str, Upstream], port: int | None = None, pairing: Any = None) -> None:
        self.upstreams = upstreams
        self.port = port
        # None : rien de servi par HTTP (`pairing.closed_check`).
        self.pairing = pairing

    def tell_port(self) -> None:
        """Donne le port d'écoute à chaque serveur `local` : fermé aux
        commandes (crochet `miaou_local_close_port`, relecture A1)."""
        if not self.port:
            return
        for _, _, server, module in self._with_modules():
            hook = getattr(module, CLOSE_PORT_HOOK, None)
            if hook is not None:
                hook(server, self.port)

    def peer_confined(self, request: Any) -> bool:
        """Le pair de `request` est-il un processus d'une commande en cours
        (Windows, crochet `miaou_local_peer_confined`) ?"""
        client = getattr(request, "client", None)
        host, port = getattr(client, "host", None), getattr(client, "port", None)
        for _, _, server, module in self._with_modules():
            hook = getattr(module, PEER_HOOK, None)
            if hook is not None and hook(server, host, port, self.port):
                return True
        return False

    def _check_paired(self, ctx: Any) -> None:
        (self.pairing.check if self.pairing is not None else closed_check)(ctx)

    def _local_servers(self) -> list[tuple[str, Any, Any]]:
        """(nom, fonction d'état, instance) des serveurs `local` construits,
        lus à chaque appel : la table de routage peut perdre un upstream."""
        found = []
        for name, upstream in self.upstreams.items():
            if not isinstance(upstream, InProcessUpstream):
                continue
            server = upstream._server
            hook = getattr(upstream._module, STATUS_HOOK, None)
            if server is None or hook is None:
                continue
            found.append((name, hook, server))
        return found

    @property
    def active(self) -> bool:
        """Un module qui expose le crochet EST un serveur `local` : pas besoin
        de calculer son état (git) pour le savoir."""
        return bool(self._local_servers())

    async def handle_status(self, ctx: Any, params: StatusParams | None) -> StatusResult:
        guard_local_client(ctx, self.port)
        self._check_paired(ctx)
        servers: dict[str, Any] = {}
        for name, hook, server in self._local_servers():
            state = await asyncio.to_thread(hook, server)
            if state is not None:
                servers[name] = state
        return StatusResult(servers=servers)

    async def handle_restore(self, ctx: Any, params: RestoreParams) -> RestoreResult:
        request = getattr(ctx, "request", None)
        client = getattr(getattr(request, "client", None), "host", None)
        if client not in ("127.0.0.1", "::1") or not loopback_same_origin(getattr(request, "headers", None), self.port):
            where = f"http://127.0.0.1:{self.port}/app/" if self.port else "/app/ de ce proxy"
            raise _refusal(
                ORIGIN_REFUSED,
                f"Restauration : seul MIAOU servi par ce proxy peut la demander. Ouvrir MIAOU à {where}.",
            )
        self._check_paired(ctx)
        found = {name: (server, module) for name, _, server, module in self._with_modules()}
        if params.server not in found:
            raise _refusal(UNKNOWN_SERVER, f"Serveur `local` inconnu : {params.server!r}.", types.INVALID_PARAMS)
        server, module = found[params.server]
        hook = getattr(module, RESTORE_HOOK, None)
        if hook is None:
            raise _refusal(UNKNOWN_SERVER, f"Le serveur {params.server!r} ne sait pas restaurer.", types.INVALID_PARAMS)
        try:
            outcome = await asyncio.to_thread(hook, server, params.checkpoint)
        except ValueError as e:  # refus lisible du serveur (jeton, plafond, dépôt)
            raise _refusal(RESTORE_FAILED, f"Restauration impossible : {e}") from None
        return RestoreResult(**outcome)

    def _with_modules(self) -> list[tuple[str, Any, Any, Any]]:
        out = []
        for name, upstream in self.upstreams.items():
            if not isinstance(upstream, InProcessUpstream):
                continue
            hook = getattr(upstream._module, STATUS_HOOK, None)
            if upstream._server is None or hook is None:
                continue
            out.append((name, hook, upstream._server, upstream._module))
        return out

    async def handle_pair(self, ctx: Any, params: PairParams) -> PairResult:
        guard_local_client(ctx, self.port)
        if self.pairing is None:
            raise required_error()
        self.pairing._refuse_confined(getattr(ctx, "request", None))
        return PairResult(key=await self.pairing.pair(params.code))

    def install(self, server: Server) -> None:
        server.add_request_handler(STATUS_METHOD, StatusParams, self.handle_status)
        server.add_request_handler(RESTORE_METHOD, RestoreParams, self.handle_restore)
        server.add_request_handler(PAIR_METHOD, PairParams, self.handle_pair)
        server.extensions[EXTENSION_ID] = {}

