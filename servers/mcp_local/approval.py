"""Approbation d'une écriture par élicitation (lot AY-2, spec § 4 ; C3, Q1).

Chaque outil d'écriture porte un paramètre `approval` rempli par un résolveur
(`Resolve`, SDK 2.x), invisible du modèle. Le résolveur décide selon le mode
(`modes.decide`) : refus (ToolError), geste libre (`Gate`), ou question
(`Elicit`). La question porte un message autoportant (lisible d'un client
générique, R9) et un `_meta["miaou/local"]` : le nonce et la carte
d'approbation de MIAOU. En 2026-07-28 le fil le retire (le schéma de
l'élicitation embarquée n'a pas de `_meta`) ; le proxy le remonte dans le
`_meta` de l'`InputRequiredResult`, rangé sous la clé de la question (B1,
`mcp_proxy.server.lift_question_meta`).

Deux dépendances à des PRIVÉS du SDK, couvertes par `test_sdk_private_render_and_digest_still_carry_the_meta`
(`tests/test_local_write.py`), qui casse si elles changent :

- `resolve._render_request` : le SDK ne pose aucun `_meta` sur la requête
  d'élicitation qu'il rend (`Elicit(message, schema)`). Il est enveloppé pour
  ajouter celui d'un `MetaElicit`, qui entre dans l'empreinte de la question. Sur le chemin legacy (requête en cours
  d'appel, `Context.elicit`), le rendu ne passe pas par lui : la question n'y
  porte que son message, autoportant. [choix]
- `resolve._request_digest` : empreinte de la question rendue, que le SDK
  inscrit dans le `requestState` (`asked`) et compare au rejeu.

Usage unique (Q1). Le SDK lie le state aux arguments et l'expire (600 s),
mais ne le consomme pas : un rejeu identique ré-exécutait l'outil (S1b). La
question porte donc un nonce (dans son `_meta`, jamais dans le message), tiré
au premier round et gardé en mémoire sous l'empreinte de la question. Au
round qui répond, le résolveur retrouve le nonce par l'empreinte `asked` de
l'état (déchiffré par le proxy), rend la MÊME question — la réponse est
prise — et retire le nonce : il est consommé. Un rejeu ne retrouve rien,
rend une question neuve, et le SDK jette la réponse rejouée (« the question
changed ») : la question est reposée, rien ne s'exécute. Registre non
persisté : un redémarrage invalide déjà tout (clé éphémère du proxy).
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any, Callable, Literal

from mcp.server.mcpserver import resolve as _resolve
from mcp.server.mcpserver.resolve import Elicit
from pydantic import BaseModel, Field

from .modes import META_KEY

try:
    from mcp_types.version import is_version_at_least
except ImportError:  # pragma: no cover - SDK sans ce module
    is_version_at_least = None  # type: ignore[assignment]

_INPUT_REQUIRED_VERSION = "2026-07-28"

# Durée de vie d'un nonce : celle du state scellé par le proxy (600 s), plus
# une marge ; au-delà, le state est refusé de toute façon.
NONCE_TTL_S = 660.0
MAX_PENDING = 2000


# Pas de docstring sur ces modèles : elle partirait dans le schéma de la
# question, vu par le client. Écriture de fichier ou geste vers un remote :
# une fois ou refuser (R2 : pas d'accord « toujours » pour fs, jamais pour
# push/clone). Écriture git locale : aussi « toujours dans la conversation ».
class ApproveOnce(BaseModel):

    decision: Literal["once", "refuse"] = Field(
        description="once : faire ce geste une fois ; refuse : ne pas le faire."
    )


class ApproveOrGrant(BaseModel):

    decision: Literal["once", "conversation", "refuse"] = Field(
        description=(
            "once : une fois ; conversation : cette opération git sans redemander "
            "dans la conversation ; refuse : ne pas le faire."
        )
    )


class ApproveCommand(BaseModel):

    decision: Literal["once", "conversation", "refuse"] = Field(
        description=(
            "once : une fois ; conversation : cette commande exacte, dans ce dossier, sans "
            "redemander dans la conversation ; refuse : ne pas la lancer."
        )
    )


class Gate(BaseModel):
    """Issue d'un résolveur qui ne demande rien : geste libre dans ce mode."""

    mode: str


class MetaElicit(Elicit[Any]):
    """`Elicit` dont la requête rendue porte un `_meta`."""

    def __init__(self, message: str, schema: type[BaseModel], meta: dict[str, Any]) -> None:
        super().__init__(message, schema)
        self.meta = meta


_original_render = _resolve._render_request


def _render_with_meta(marker: Any) -> Any:
    request = _original_render(marker)
    if isinstance(marker, MetaElicit) and request.params is not None:
        # Revalidé plutôt que `model_copy(update=…)` : un champ posé par
        # `update` n'entre pas dans `model_fields_set`, et une sérialisation en
        # `exclude_unset` (celle du relais) le perdait (mesuré).
        wire = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        wire["params"]["_meta"] = marker.meta
        request = type(request).model_validate(wire)
    return request


def install() -> None:
    """Pose l'enveloppe une fois par processus (idempotent). Sans effet sur un
    `Elicit` ordinaire : les autres serveurs du processus n'y voient rien."""
    if getattr(_resolve._render_request, "__name__", "") != _render_with_meta.__name__:
        _resolve._render_request = _render_with_meta


def question_digest(marker: Elicit[Any]) -> str:
    return _resolve._request_digest(_resolve._render_request(marker))


def uses_input_required(context: Any) -> bool:
    version = getattr(context, "protocol_version", None)
    if version is None or is_version_at_least is None:
        return False
    return is_version_at_least(version, _INPUT_REQUIRED_VERSION)


def _asked_digests(request_state: str | None) -> list[str]:
    """Empreintes `asked` de l'état déchiffré (format v3 du SDK) ; [] sinon."""
    if not request_state:
        return []
    try:
        state = json.loads(request_state)
    except ValueError:
        return []
    asked = state.get("asked") if isinstance(state, dict) else None
    if not isinstance(asked, dict):
        return []
    return [q for q in asked.values() if isinstance(q, str)]


class Nonces:
    """Registre des questions émises et non encore répondues."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._issued: dict[str, tuple[str, float]] = {}
        self._clock = clock

    def __len__(self) -> int:
        return len(self._issued)

    def _purge(self) -> None:
        now = self._clock()
        for q in [q for q, (_, exp) in self._issued.items() if exp <= now]:
            del self._issued[q]
        while len(self._issued) > MAX_PENDING:
            self._issued.pop(next(iter(self._issued)))

    def question(self, context: Any, build: Callable[[str], MetaElicit]) -> MetaElicit:
        """La question à rendre ce round. Appelée sur la boucle d'événements
        (résolveur async) : pas de verrou nécessaire."""
        self._purge()
        if not uses_input_required(context):
            # Legacy : `_gate` refuse avant d'arriver ici (relecture A8) ; gardé
            # pour un appelant direct. Rien n'est retenu.
            return build(secrets.token_urlsafe(12))
        answering = bool(getattr(context, "input_responses", None))
        for q0 in _asked_digests(getattr(context, "request_state", None)):
            entry = self._issued.get(q0)
            if entry is None:
                continue
            marker = build(entry[0])
            if question_digest(marker) != q0:
                continue  # le geste a changé (fichier modifié) : question neuve
            if answering:
                del self._issued[q0]  # consommé : un rejeu ne le retrouvera pas
            return marker
        marker = build(secrets.token_urlsafe(12))
        self._issued[question_digest(marker)] = (marker.meta[META_KEY]["approval"], self._clock() + NONCE_TTL_S)
        return marker


def question_meta(nonce: str, **fields: Any) -> dict[str, Any]:
    return {META_KEY: {"approval": nonce, **fields}}
