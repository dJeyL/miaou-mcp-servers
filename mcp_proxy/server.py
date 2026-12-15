"""Le serveur MCP proxy lui-même.

`build_proxy_server` monte un `mcp.server.Server` bas niveau qui route chaque
appel préfixé (`bench__echo`) vers son upstream, avec le catalogue d'outils, le
rapport de statut et l'agrégation des `instructions`.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types
from mcp.server import Server
from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST

from mcp_base import SKILLS_EXTENSION_ID

from .contract import (
    AUTHORIZATION_REQUIRED,
    SECRET_REQUIRED,
    AuthorizationRequired,
    authorize_path,
)
from .local_ext import guard_local_client, is_local_upstream
from .pairing import closed_check
from .logging import _error, _log
from .skills import READ_SKILL_TOOL_NAME, call_read_skill, read_skill_tool
from .upstream import (
    HttpUpstream,
    InProcessUpstream,
    ToolCrashed,
    Upstream,
    _unwrap_exception_group,
)


UNAUTHORIZED_UPSTREAMS_META_KEY = "miaou/unauthorized_upstreams"
"""Clé du `_meta` de `tools/list` énumérant les upstreams non autorisés.

Surface adressée au CLIENT, là où la description marquée
(`format_stale_description`) et le rapport `status` s'adressent au modèle : sans
elle, un client ne peut pas savoir qu'un upstream est dégradé sans faire appeler
un outil par un modèle, ce qui condamne l'utilisateur à découvrir le besoin
d'autorisation par un échec.

Valeur : une liste d'objets `{"name": …, "authorize_path": …}`. Une liste dès la
première version — N upstreams d'un même proxy peuvent être non autorisés
simultanément, et un objet singulier serait à refaire. Clé absente, jamais liste
vide, quand il n'y a rien à signaler.

Le préfixe `miaou/` est délibéré : `_meta` est un espace partagé, une clé nue
collisionnerait avec une extension future du SDK ou d'un autre agrégateur.
"""


class ToolCatalogCache:
    """Se souvient des outils d'un upstream, pour les servir quand il ne répond
    plus.

    Sans ce cache, un upstream non autorisé serait muet : `tools/list` répond
    401 avant de rien dire, donc on ne saurait pas quels outils annoncer, et le
    troisième état (« connu mais pas autorisé ») n'aurait rien à montrer. Il
    couvre du même geste le redémarrage du proxy, où rien n'est encore connu.

    Sur disque, à côté du fichier de jetons : ce n'est pas un secret, mais ça
    partage sa durée de vie.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._unreadable = False

    def _read(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            _log(f"Cache d'outils illisible ({e}) — ignoré.")
            self._unreadable = True
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Sans `sort_keys` : l'ordre des clés d'un schéma est celui que
            # l'upstream publie (ordre de la signature), et un outil rappelé
            # doit sortir à l'OCTET près comme le live — un upstream à secret
            # volatil est resservi d'ici sans notice, pour que le cache KV du
            # modèle ne bouge pas à la saisie (lot AU). Trié, `url` et
            # `max_bytes` s'inversaient.
            text = json.dumps(data, indent=2)
            try:
                if not self._unreadable and self._path.read_text() == text:
                    return
            except OSError:
                pass
            if self._unreadable:
                # Le fichier illisible est sur le point d'être remplacé par un
                # contenu qui ne reprend QUE l'upstream en cours : garder
                # l'original à côté, pour qu'une réparation à la main reste
                # possible.
                self._unreadable = False
                try:
                    os.replace(self._path, self._path.with_name(self._path.name + ".corrupt"))
                    _log(f"Cache d'outils illisible conservé dans {self._path.name}.corrupt.")
                except OSError:
                    pass
            # Fichier temporaire puis remplacement : une coupure en cours
            # d'écriture ne laisse jamais un JSON tronqué à la place du cache.
            partial = self._path.with_name(self._path.name + ".partial")
            try:
                partial.write_text(text)
                os.replace(partial, self._path)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
        except OSError as e:
            # Un cache non écrit dégrade, il ne casse pas : le proxy sert
            # toujours l'upstream, il l'oubliera seulement au redémarrage.
            _log(f"Cache d'outils non écrit ({e}).")

    def remember(self, upstream_name: str, tools: list[types.Tool]) -> None:
        data = self._read()
        previous = data.get(upstream_name)
        data[upstream_name] = {
            "known_at": time.time(),
            # `_meta` mémorisé avec le reste : un upstream non autorisé
            # resservi depuis le cache garde sa déclaration de skill exigée.
            # Clé absente quand l'outil n'en a pas, comme sur le fil.
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.input_schema,
                    **({"_meta": dict(t.meta)} if t.meta else {}),
                }
                for t in tools
            ],
        }
        if isinstance(previous, dict):
            for key in ("instructions", "skills"):
                if key in previous:
                    data[upstream_name][key] = previous[key]
        self._write(data)

    def remember_skills(self, upstream_name: str, entries: list[Any]) -> None:
        """Entrées de skills d'un upstream à secret volatil, telles que
        l'upstream les rend (URI d'ORIGINE : le préfixage reste au listage, sur
        un seul chemin). Resservies pendant qu'il attend, à l'octet près comme
        ses outils : MIAOU lie l'approbation d'une skill à son manifeste."""
        data = self._read()
        entry = data.get(upstream_name)
        entry = dict(entry) if isinstance(entry, dict) else {"known_at": time.time(), "tools": []}
        entry["skills"] = list(entries)
        data[upstream_name] = entry
        self._write(data)

    def recall_skills(self, upstream_name: str) -> list[Any]:
        """Les entrées mémorisées, [] si aucune. Non filtrées : le listage
        écarte ce qu'il ne sait pas préfixer, comme pour une entrée vivante."""
        entry = self._read().get(upstream_name)
        skills = entry.get("skills") if isinstance(entry, dict) else None
        return skills if isinstance(skills, list) else []

    def remember_instructions(self, upstream_name: str, instructions: str | None) -> None:
        """Consigne de portée serveur d'un upstream à secret volatil, gardée
        pour être publiée pendant qu'il attend (lot AU, Q1) : non construit, il
        n'en a pas, et sa section apparaîtrait à chaque saisie — le message
        système du client changerait à chaque redémarrage du proxy."""
        data = self._read()
        entry = data.get(upstream_name)
        entry = dict(entry) if isinstance(entry, dict) else {"known_at": time.time(), "tools": []}
        if instructions:
            entry["instructions"] = instructions
        else:
            entry.pop("instructions", None)
        data[upstream_name] = entry
        self._write(data)

    def recall_instructions(self, upstream_name: str) -> str | None:
        entry = self._read().get(upstream_name)
        text = entry.get("instructions") if isinstance(entry, dict) else None
        return text if isinstance(text, str) and text else None

    def recall(self, upstream_name: str) -> tuple[list[types.Tool], float | None]:
        entry = self._read().get(upstream_name)
        if not isinstance(entry, dict):
            return [], None
        raw_tools = entry.get("tools", [])
        if not isinstance(raw_tools, list):
            return [], None
        # Une entrée d'un autre schéma (éditée à la main, version future) ne
        # doit pas faire échouer `tools/list` : ce qui n'est pas lisible est
        # ignoré, comme un fichier illisible.
        known_at = entry.get("known_at")
        if isinstance(known_at, bool) or not isinstance(known_at, (int, float)):
            known_at = None
        tools = []
        for raw in raw_tools:
            try:
                # Lecture tolérante : un cache écrit avant que le `_meta` y
                # soit mémorisé n'a pas la clé, et un `_meta` qui n'est pas un
                # objet est ignoré plutôt que de faire perdre l'outil.
                meta = raw.get("_meta")
                tools.append(
                    types.Tool(
                        name=raw["name"],
                        description=raw.get("description"),
                        input_schema=_object_schema(raw.get("inputSchema")),
                        **({"_meta": meta} if isinstance(meta, dict) and meta else {}),
                    )
                )
            except Exception:
                continue
        return tools, known_at


def format_stale_description(description: str | None, known_at: float | None) -> str:
    """Marque une description d'outil resservie depuis le cache.

    Le modèle appelant doit pouvoir distinguer un outil vivant d'un outil dont
    on se souvient : présenter une liste périmée comme vivante serait lui
    mentir, et il n'a aucun autre moyen de le savoir. La date est absolue (pas
    « il y a 3 h ») — un texte qui change à chaque tour casserait le cache KV
    du modèle.
    """
    base = (description or "").strip()
    when = ""
    if known_at:
        when = " (dernière liste connue : " + time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(known_at)
        ) + ")"
    notice = (
        f"[Serveur non autorisé — cet outil n'est PAS appelable pour l'instant{when}. "
        f"L'appeler renvoie une erreur {AUTHORIZATION_REQUIRED} indiquant comment "
        f"l'utilisateur peut l'autoriser.]"
    )
    return f"{notice} {base}".strip()


def _resolve_via_prefix(
    name: str, upstreams: dict[str, Upstream]
) -> tuple[str, str] | None:
    """Fallback quand `name` n'est pas (encore) dans tool_map : un client qui
    rappelle tools/call après reconnexion (cache local, sans repasser par
    tools/list) sinon reçoit "Outil inconnu" à tort. tool_map reste l'autorité
    pour tout nom qui contient lui-même "__" au-delà du premier segment."""
    if "__" not in name:
        return None
    prefix, orig_name = name.split("__", 1)
    if prefix in upstreams:
        return prefix, orig_name
    return None


class UpstreamNotAuthorized(MCPError):
    """Appel d'un outil dont l'upstream n'est pas (encore) autorisé.

    Une `MCPError`, levée telle quelle depuis `handle_call_tool` : le `Server`
    bas niveau du SDK 2.x la rend en erreur JSON-RPC, `code`/`message`/`data`
    intacts. C'est ce que le contrat AUTHORIZATION_REQUIRED demande — un champ
    machine que le client teste par égalité de constante, ce qu'un `isError`
    textuel ne porte pas. (En 1.x, le décorateur du SDK avalait toute exception
    d'outil en `isError` : il fallait un sentinel dans le texte et un wrapper qui
    le repêchait après coup. Les deux ont disparu avec la migration.)
    """

    def __init__(self, upstream_name: str) -> None:
        # Le message nomme QUI peut agir, et ne donne pas d'adresse à suivre :
        # il est lu par un modèle, qui ne peut ni ouvrir un lien ni résoudre un
        # chemin relatif contre l'origine du proxy. Le chemin y figure en
        # diagnostic — pour que le modèle puisse le citer à l'utilisateur, seul
        # capable de l'ouvrir. L'affordance cliquable, elle, passe par le
        # `_meta` de `tools/list`, adressé au client.
        message = (
            f"Le serveur '{upstream_name}' exige une "
            f"autorisation OAuth qui n'a pas encore été accordée. Seul "
            f"l'utilisateur peut l'accorder, depuis son client MCP "
            f"(chemin {authorize_path(upstream_name)} sur ce proxy)."
        )
        super().__init__(
            INVALID_REQUEST,
            message,
            # Slot applicatif : `code` au niveau de l'erreur reste l'entier
            # protocolaire. Le client teste data.code par ÉGALITÉ de
            # constante, jamais par sous-chaîne du message.
            #
            # `authorization_url` porte un CHEMIN RELATIF (cf. authorize_path),
            # là où il a un temps porté une URL absolue : celle d'un parcours
            # avorté, qui menait à un callback orphelin. Le nom du champ est
            # conservé — c'est le contrat publié à MIAOU.
            data={
                "code": AUTHORIZATION_REQUIRED,
                "upstream": upstream_name,
                "authorization_url": authorize_path(upstream_name),
            },
        )
        self.upstream_name = upstream_name
        self.authorization_path = authorize_path(upstream_name)


class UpstreamSecretRequired(MCPError):
    """Appel d'un outil, ou lecture d'une skill (`skill_uri`), dont l'upstream
    attend son secret volatil (lot AU).

    Même forme qu'`UpstreamNotAuthorized` : erreur JSON-RPC, `data.code`
    testé par égalité. `data` ne porte que l'upstream, pas la clef : un appel
    d'outil n'est pas gardé par l'origine, et les noms des clefs ne se lisent
    que par l'extension `miaou/volatile-secrets`, qui l'est."""

    def __init__(self, upstream_name: str, skill_uri: str | None = None) -> None:
        # Lu par un modèle : il dit qui peut agir (l'utilisateur), où (dans
        # MIAOU), et que l'échec n'est pas définitif. Une lecture de skill
        # refusée se nomme comme telle : ses skills restent listées pendant
        # l'attente, et « ses outils refusent » n'en dirait rien.
        refused = (
            f"La skill {skill_uri} ne se lit pas en attendant ; une fois la "
            f"saisie acceptée, la même lecture fonctionnera."
            if skill_uri is not None
            else "Ses outils refusent tout appel en attendant ; une fois la "
            "saisie acceptée, le même appel fonctionnera."
        )
        message = (
            f"Le serveur '{upstream_name}' attend un mot de passe (ou une clef) "
            f"que seul l'utilisateur peut saisir, dans MIAOU (carte de ce "
            f"serveur MCP). {refused}"
        )
        super().__init__(
            INVALID_REQUEST,
            message,
            data={"code": SECRET_REQUIRED, "upstream": upstream_name},
        )
        self.upstream_name = upstream_name


def _error_result(text: str) -> types.CallToolResult:
    """Un échec d'outil tel que le modèle doit le lire : `isError` et le texte."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], is_error=True
    )


def _object_schema(schema: Any) -> dict[str, Any]:
    """Schéma d'entrée tel que la spec l'exige : un objet JSON de `type` object.

    Le SDK 2.x valide les résultats de handler contre le schéma du protocole
    AVANT de les émettre : un seul outil dont l'`inputSchema` n'a pas
    `"type": "object"` fait rejeter le `tools/list` ENTIER en INTERNAL_ERROR —
    tous les upstreams avec lui. La 1.x laissait passer. Le cas se présente au
    moins pour le catalogue en cache (schéma absent → `{}`), et peut venir d'un
    upstream tiers peu rigoureux : on complète plutôt que de laisser un outil
    malformé éteindre les autres.
    """
    if not isinstance(schema, dict):
        return {"type": "object"}
    if schema.get("type") == "object":
        return schema
    return {**schema, "type": "object"}


# Mots-clés de JSON Schema dont la valeur est une table nom → sous-schéma : les
# NOMS y sont des données (une propriété peut s'appeler comme un mot-clé), seuls
# les sous-schémas se parcourent. Et ceux dont la valeur est une donnée, jamais
# parcourue.
_SCHEMA_MAP_KEYWORDS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_SCHEMA_DATA_KEYWORDS = ("enum", "const", "default", "examples")


def _strip_param_headers(schema: Any) -> Any:
    """Schéma d'entrée sans annotation `x-mcp-header`, à toute profondeur.

    L'annotation demande au CLIENT de recopier un argument dans un en-tête
    `Mcp-Param-*`, et le serveur moderne qui la publie refuse (`-32020`) un
    appel qui ne le fait pas. Republiée par le proxy, c'est le serveur DU PROXY
    qui l'exige de son client, quelle que soit l'ère de l'upstream — alors que
    l'en-tête vers un upstream moderne est émis par le SDK du proxy lui-même,
    depuis sa propre liste. Un upstream legacy n'en a pas l'usage."""
    from mcp.shared.inbound import X_MCP_HEADER_KEY

    if isinstance(schema, list):
        return [_strip_param_headers(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    stripped: dict[str, Any] = {}
    for key, value in schema.items():
        if key == X_MCP_HEADER_KEY:
            continue
        if key in _SCHEMA_DATA_KEYWORDS:
            stripped[key] = value
        elif key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            stripped[key] = {name: _strip_param_headers(sub) for name, sub in value.items()}
        else:
            stripped[key] = _strip_param_headers(value)
    return stripped


def relay_tool_meta(upstream_name: str, meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """`_meta` d'un outil d'upstream tel que le proxy le republie.

    Relayé en entier, sauf `miaou/requiresSkill`, dont l'URI est relative au
    serveur qui liste l'outil : elle reçoit le préfixe d'upstream, comme les
    URI de `skills/list`. Une valeur que le préfixage ne sait pas traiter (pas
    une chaîne `skill://`) est RETIRÉE : relayée telle quelle, elle désignerait
    une skill du proxy qui n'existe pas."""
    from mcp_base import REQUIRES_SKILL_META_KEY

    from .skills import prefix_skill_uri

    if not meta:
        return None
    relayed = dict(meta)
    required = relayed.get(REQUIRES_SKILL_META_KEY)
    if required is not None:
        try:
            relayed[REQUIRES_SKILL_META_KEY] = prefix_skill_uri(upstream_name, required)
        except (TypeError, ValueError, AttributeError):
            del relayed[REQUIRES_SKILL_META_KEY]
    return relayed or None


def published_tools(upstream: Upstream, tools: list[types.Tool]) -> list[types.Tool]:
    """Les outils d'un upstream que le proxy republie : tous, sauf l'outil de
    repli de skills d'un upstream dont le proxy relaie les skills.

    La marque `miaou/skillsFallback` dit « un client qui lit les skills
    lui-même me masque » : pour ses upstreams, ce client, c'est le proxy. Son
    propre `read_skill` lit les mêmes fichiers sous les URI qu'il publie, là
    que celui de l'upstream attendrait les URI de l'upstream."""
    from .skills import SKILLS_FALLBACK_META_KEY

    if not getattr(upstream, "serves_skills", False):
        return tools
    return [t for t in tools if (t.meta or {}).get(SKILLS_FALLBACK_META_KEY) is not True]


STATUS_TOOL_NAME = "status"
"""Nom NU, sans préfixe de serveur.

MIAOU préfixe déjà par le nom de la carte serveur : `proxy__status` deviendrait
`miaou-proxy__proxy__status`. Conséquence à ne pas rater — la table de routage
résout tout par préfixe (`_resolve_via_prefix`), donc un nom sans `__` est un
cas particulier explicite dans handle_call_tool, sinon l'appel part chercher un
upstream nommé « status ».
"""


def _status_tool() -> types.Tool:
    return types.Tool(
        name=STATUS_TOOL_NAME,
        description=(
            "État des serveurs agrégés par ce proxy : type, disponibilité, "
            "nombre d'outils, et — pour un serveur exigeant une autorisation "
            "OAuth non encore accordée — le lien à ouvrir pour l'accorder."
        ),
        input_schema={"type": "object", "properties": {}},
    )


def build_status_report(
    upstreams: dict[str, Upstream],
    authorizers: dict[str, Any] | None = None,
    catalog: Any = None,
) -> str:
    """Rapport lisible par le modèle. Pur : ni réseau, ni I/O."""
    authorizers = authorizers or {}
    lines: list[str] = []
    for name, upstream in sorted(upstreams.items()):
        kind = type(upstream).__name__.replace("Upstream", "").lower()
        if _secret_pending(upstream):
            lines.append(
                f"- {name} ({kind}) : EN ATTENTE d'un mot de passe que seul "
                f"l'utilisateur peut saisir, dans MIAOU. Ses outils refusent à "
                f"l'appel avec {SECRET_REQUIRED}."
            )
            continue
        authorizer = authorizers.get(name)
        if authorizer is not None and not upstream_is_live(upstream, authorizer):
            lines.append(
                f"- {name} ({kind}) : NON AUTORISÉ. Ses outils sont listés mais "
                f"refusent à l'appel avec {AUTHORIZATION_REQUIRED}."
            )
            # Ce rapport est lu par un MODÈLE : il ne peut ouvrir aucun lien, et
            # un chemin relatif ne se résout pas sans l'origine du proxy, que le
            # proxy lui-même ne connaît pas. On nomme donc qui peut agir, et on
            # cite le chemin pour que le modèle puisse le transmettre.
            lines.append(
                f"  À autoriser par l'utilisateur depuis son client MCP "
                f"(chemin {authorize_path(name)} sur ce proxy)."
            )
            failure = getattr(authorizer, "last_error", None)
            if failure:
                lines.append(f"  Dernière tentative en échec : {failure}")
                # « 403 » isolé seulement : un état OAuth aléatoire (base64 URL,
                # donc [\w-]) peut le contenir, et n'est pas un statut HTTP.
                if re.search(r"(?<![\w-])403(?![\w-])", failure):
                    # Un 403 n'est PAS une autorisation manquante : le jeton a
                    # été obtenu, le serveur le refuse pour scope insuffisant.
                    # Relancer le parcours ne répare rien — c'est la config qui
                    # est en cause, et le dire évite un cycle de reclics.
                    lines.append(
                        "  (403 : le jeton a bien été obtenu mais ses scopes sont "
                        "insuffisants. Relancer l'autorisation n'y changera rien — "
                        "vérifier 'required_scopes' côté serveur et les scopes que "
                        "son émetteur sait accorder.)"
                    )
            if catalog is not None:
                known, known_at = catalog.recall(name)
                if known:
                    when = (
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(known_at))
                        if known_at
                        else "date inconnue"
                    )
                    lines.append(
                        f"  {len(known)} outil(s) connus, liste du {when}."
                    )
            continue
        lines.append(f"- {name} ({kind}) : disponible.")
    if not lines:
        return "Aucun serveur agrégé."
    return "Serveurs agrégés par ce proxy :\n" + "\n".join(lines)


def _secret_pending(upstream: Any) -> bool:
    """Upstream en attente de son secret volatil (lot AU). `is True` : un
    double de test (MagicMock) répond à tout attribut par un objet vrai."""
    return getattr(upstream, "secret_pending", False) is True


def upstream_is_live(upstream: Upstream, authorizer: Any = None) -> bool:
    """« Cet upstream honorerait-il un appel d'outil maintenant ? »

    Prédicat UNIQUE, partagé par la liste, le refus d'appel et le rapport de
    status : trois endroits qui doivent répondre la même chose, sous peine
    d'annoncer un outil qu'on refuse ensuite pour une raison qu'on ne rapporte
    pas.

    DEUX conditions, et il faut les deux — la seconde a manqué jusqu'au
    2026-09-07. « Transport ouvert » ne vaut pas « autorisé » : un upstream
    OAuth peut accepter `initialize` ET `tools/list` sans jeton, et n'exiger
    l'autorisation qu'au premier `tools/call` (cas d'un Jira d'entreprise,
    observé en production). Le juger sur la seule session le déclarait vivant,
    donc ses outils listés sans réserve, son `_meta` vide, et son premier appel
    parti pour de bon vers un 401 — au lieu d'être refusé avant émission.

    L'`authorizer` est facultatif : les appelants qui n'en ont pas (un upstream
    sans OAuth, un test) obtiennent le comportement d'avant, à l'octet près.
    """
    if _secret_pending(upstream):
        return False
    if authorizer is not None and getattr(authorizer, "authorization_pending", False):
        return False
    if isinstance(upstream, HttpUpstream):
        return upstream._session is not None
    return True


def _describe_failure(exc: BaseException) -> str:
    """Une panne d'upstream en une ligne de journal : type et message de la
    cause réelle, déballée du task group qui l'enveloppe peut-être."""
    cause = _unwrap_exception_group(exc)
    # `TimeoutError()` nu a un message vide : sans cette garde, « TimeoutError: ».
    return f"{type(cause).__name__}: {cause}" if str(cause) else type(cause).__name__


def _unreachable_message(upstream_name: str, upstream: Upstream) -> str:
    """Texte rendu au modèle pour l'appel d'un outil dont l'upstream, sans
    authorizer, n'a plus de session. Le proxy ne se reconnecte pas tout seul :
    le dire évite au modèle de réessayer en boucle."""
    failure = getattr(upstream, "_failure", None)
    cause = f" ({_describe_failure(failure)})" if failure is not None else ""
    return (
        f"Le serveur '{upstream_name}' est injoignable : sa session s'est "
        f"fermée{cause}. Le proxy ne s'y reconnecte qu'à son redémarrage."
    )


_INSTRUCTIONS_PREAMBLE = (
    "Ce serveur agrège plusieurs serveurs MCP. Les outils sont préfixés par le "
    "nom de leur serveur d'origine (`<serveur>__<outil>`). Les sections "
    "ci-dessous portent les consignes propres à chaque serveur d'origine, "
    "titrées par ce même nom."
)


def prefix_free_text_skill_uris(prefix: str, upstream: Upstream, text: str) -> str:
    """Texte libre d'un upstream, ses URI `skill://` passées dans l'espace de
    noms du proxy — seulement si ses skills sont relayées.

    La spec autorise un serveur à citer l'URI d'une skill dans ses
    `instructions` ; republiée telle quelle, elle désignerait une skill du
    proxy qui n'existe pas (premier segment pris pour un nom d'upstream). Un
    proxy pris comme upstream en est le cas courant : son bloc généré cite ses
    propres URI. Insertion du préfixe au début de chaque URI, sans analyse de
    bornes : la ponctuation qui suit reste juste. Jamais pour un upstream dont
    les skills ne sont pas relayées (legacy, constaté ou forcé) : ce que le
    proxy publie pour lui ne bouge pas."""
    from .skills import SKILL_SCHEME

    if not getattr(upstream, "serves_skills", False):
        return text
    return text.replace(SKILL_SCHEME, f"{SKILL_SCHEME}{prefix}/")


def aggregate_instructions(
    upstreams: dict[str, Upstream], skills_blocks: dict[str, str] | None = None
) -> str | None:
    """Compose le champ `instructions` du proxy à partir de celui de chaque
    upstream (spec MCP : `InitializeResult.instructions`, destiné au system
    prompt du modèle).

    Le champ est unique en sortie et multiple en entrée, d'où le besoin de
    préserver le lien texte ↔ outils : les outils sont préfixés
    (`bench__echo`), et rien ne dirait au modèle qu'un paragraphe couvre
    `docs__read` mais pas `web__fetch_url`. Chaque section est donc titrée par
    le préfixe d'outil lui-même — la portée se déduit du titre, sans convention
    supplémentaire à faire connaître au modèle.

    Le préambule énonce la forme `<serveur>__<outil>`, littéralement vraie pour
    un client parlant à ce proxy en direct. Un client qui agrège LUI-MÊME
    plusieurs serveurs re-préfixe (MIAOU expose `miaou-proxy__bench__echo`) :
    la forme est alors fausse d'un cran, et c'est à ce client de la réécrire —
    il est seul à connaître le slug sous lequel il publie ce proxy. Le mettre
    en config ici dupliquerait une information qui vit chez le client, avec
    dérive garantie au premier renommage de carte serveur.

    Publie la section de TOUT upstream qui déclare des instructions, y compris
    non autorisé : c'est de la documentation, pas une capability. Une section
    décrivant un outil temporairement absent coûte moins qu'une section
    manquante, puisqu'un client déjà connecté ne refait pas son handshake après
    une autorisation obtenue en cours de route. Le lifespan rappelle cette
    fonction après chaque `authorize()` réussi (`app.publish_surface`) : un
    upstream non autorisé au démarrage gagne sa section à la connexion
    suivante.

    Le texte libre d'un upstream dont les skills sont relayées voit ses URI
    `skill://` préfixées (`prefix_free_text_skill_uris`), comme celles de ses
    entrées.

    La consigne posée par la config du proxy (`config_instructions`) suit
    celle de l'upstream, et a une section à elle seule s'il n'en déclare pas.
    Ses URI `skill://` ne sont PAS préfixées : écrite par l'opérateur du proxy,
    elle est réputée viser déjà l'espace de noms publié.

    `skills_blocks` (cf. `skills.build_skills_blocks`) : bloc généré qui
    TERMINE la section de l'upstream, après son texte libre ; un upstream qui
    sert des skills sans déclarer d'instructions a une section pour son bloc
    seul.

    Renvoie None si aucun upstream n'a d'instructions ni de skills —
    l'InitializeResult est alors identique à celui d'avant ce lot, à l'octet
    près.
    """
    skills_blocks = skills_blocks or {}
    sections = []
    for prefix, upstream in upstreams.items():
        parts = []
        if upstream.instructions and upstream.instructions.strip():
            parts.append(prefix_free_text_skill_uris(prefix, upstream, upstream.instructions.strip()))
        if upstream.config_instructions and upstream.config_instructions.strip():
            parts.append(upstream.config_instructions.strip())
        if skills_blocks.get(prefix):
            parts.append(skills_blocks[prefix])
        if parts:
            sections.append(f"## {prefix}\n\n" + "\n\n".join(parts))
    if not sections:
        return None
    return "\n\n".join([_INSTRUCTIONS_PREAMBLE, *sections])


class InFlight:
    """Compte les appels d'outils en cours, tous clients confondus.

    Lu par la mise à jour du proxy (lot AT) : un redémarrage couperait ces
    appels, chez tous les clients du proxy, et seul le proxy les voit tous.
    Lu depuis un thread (`before_merge`) : une lecture d'entier suffit."""

    def __init__(self) -> None:
        self.count = 0

    def __enter__(self) -> InFlight:
        self.count += 1
        return self

    def __exit__(self, *exc: Any) -> None:
        self.count -= 1


def lift_question_meta(result: Any) -> Any:
    """Remonte le `_meta` de chaque question d'un `InputRequiredResult` dans
    celui du résultat (B1, lot AY) : `{espace: {"questions": {clé: valeur}}}`.

    Le schéma 2026-07-28 de la question embarquée n'a pas de `_meta`, et le
    SDK le retire à la sérialisation ; dans le processus, l'objet rendu par
    un upstream inprocess le porte encore. Générique : le proxy ne sait rien
    de ce que l'upstream y range (la carte d'approbation de `local`). Les
    questions elles-mêmes ne sont pas touchées : leur empreinte, déjà
    inscrite dans le `requestState`, reste celle de l'upstream.

    Revalidé plutôt que `model_copy(update=…)`, qui laisse le champ hors de
    `model_fields_set` et le perd à une sérialisation `exclude_unset`."""
    if not isinstance(result, types.InputRequiredResult) or not result.input_requests:
        return result
    lifted: dict[str, Any] = {}
    for key, request in result.input_requests.items():
        meta = getattr(getattr(request, "params", None), "meta", None)
        if meta is None:
            continue
        if hasattr(meta, "model_dump"):
            meta = meta.model_dump(mode="json", by_alias=True, exclude_none=True)
        for namespace, value in dict(meta).items():
            if namespace.startswith("io.modelcontextprotocol/"):
                continue  # clés réservées du protocole : pas une donnée d'upstream
            lifted.setdefault(namespace, {"questions": {}})["questions"][key] = value
    if not lifted:
        return result
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    merged = dict(wire.get("_meta") or {})
    for namespace, value in lifted.items():
        current = merged.get(namespace)
        merged[namespace] = {**current, **value} if isinstance(current, dict) else value
    wire["_meta"] = merged
    return type(result).model_validate(wire)


def build_proxy_server(
    upstreams: dict[str, Upstream],
    tool_map: dict[str, tuple[str, str]],
    authorizers: dict[str, Any] | None = None,
    catalog: Any = None,
    in_flight: InFlight | None = None,
    port: int | None = None,
    pairing: Any = None,
) -> Server:
    """Construit le Server MCP avec les handlers list_tools / call_tool.

    `port` : port d'écoute, pour la garde des outils `local` (B3, lot AY) ;
    inconnu, `Host` est jugé sur son nom seul.

    `pairing` : l'appairage de MIAOU (`pairing.Pairing`, relecture A1), exigé
    par les outils `local`. None = aucun appel `local` reçu par HTTP n'est
    servi (`pairing.closed_check`) : un oubli de câblage ne rouvre rien.

    `authorizers`/`catalog` (lot AB-2.5) : non fournis → comportement d'avant le
    lot, à l'octet près. Fournis, ils ouvrent le troisième état d'upstream
    (« connu mais pas autorisé ») et l'outil `status`.
    """
    authorizers = authorizers or {}
    in_flight = in_flight if in_flight is not None else InFlight()

    async def handle_list_tools(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        tools: list[types.Tool] = []
        unauthorized: list[dict[str, str]] = []
        for prefix, upstream in upstreams.items():
            live = upstream_is_live(upstream, authorizers.get(prefix))
            if not live and prefix in authorizers:
                # Un upstream non vivant SANS authorizer est injoignable, pas
                # non autorisé : il n'a aucun parcours à proposer, et le
                # publier enverrait le client sur un /authorize/{name} qui
                # répond 404. Même prédicat d'appartenance que
                # build_status_report, et il passe par upstream_is_live, seul
                # juge de « cet upstream répond-il ? ».
                unauthorized.append(
                    {"name": prefix, "authorize_path": authorize_path(prefix)}
                )
            if live:
                # Isolé : un upstream qui meurt en cours de vie (subprocess
                # stdio tué, serveur distant arrêté) fait échouer SON listage,
                # pas celui des autres. Sans cette garde, un seul stdio mort
                # rendait tout `tools/list` du proxy en erreur, à chaque appel :
                # rien ne le retire de la table, et `upstream_is_live` ne voit
                # pas la mort d'un subprocess.
                try:
                    upstream_tools = await upstream.list_tools()
                except Exception as e:
                    _log(f"Outils de '{prefix}' non listés ({_describe_failure(e)}).")
                    continue
                if catalog is not None and getattr(upstream, "cache_forbidden", False) is not True:
                    try:
                        catalog.remember(prefix, upstream_tools)
                    except Exception as e:
                        # Un schéma hostile (imbriqué sans fin) ne se sérialise
                        # pas : le cache l'oublie, la liste vivante reste servie.
                        _log(f"Outils de '{prefix}' non mémorisés ({_describe_failure(e)}).")
                stale_since = None
            elif catalog is not None and _secret_pending(upstream):
                # En attente de son secret (lot AU) : resservi depuis le cache
                # SANS notice, à l'octet près comme le live, pour que la liste
                # ne change pas à la saisie (cache KV du modèle). Le modèle
                # apprend l'attente à l'appel, par SECRET_REQUIRED. Au tout
                # premier démarrage, le cache est vide : aucun outil.
                upstream_tools, stale_since = catalog.recall(prefix)
                stale_since = None
            elif catalog is not None and prefix in authorizers:
                # Non autorisé : tools/list répondrait 401 avant de rien dire.
                # On ressert ce qu'on sait, marqué comme tel. Réservé à un
                # upstream qui A un parcours d'autorisation : un upstream sans
                # authorizer et sans session est injoignable, et ses outils
                # resservis porteraient une mention « non autorisé » fausse.
                upstream_tools, stale_since = catalog.recall(prefix)
            else:
                upstream_tools, stale_since = [], None

            if live:
                upstream_tools = published_tools(upstream, upstream_tools)
            for tool in upstream_tools:
                prefixed = f"{prefix}__{tool.name}"
                description = tool.description
                if not live and not _secret_pending(upstream):
                    description = format_stale_description(description, stale_since)
                meta = relay_tool_meta(prefix, tool.meta)
                try:
                    built = types.Tool(
                        name=prefixed,
                        description=description,
                        input_schema=_object_schema(_strip_param_headers(tool.input_schema)),
                        **({"_meta": meta} if meta else {}),
                    )
                except Exception as e:
                    # Un seul outil dont le schéma ne se traite pas (imbrication
                    # sans fin d'un upstream tiers) est omis et signalé : il ne
                    # fait pas échouer le listage de tous les upstreams.
                    _log(f"Outil '{prefixed}' omis ({_describe_failure(e)}).")
                    continue
                tool_map[prefixed] = (prefix, tool.name)
                tools.append(built)
        if authorizers:
            tools.append(_status_tool())
        # Le repli n'existe que si l'extension est servie : `install_skills` la
        # pose au lifespan, APRÈS cette construction — d'où la lecture à
        # l'appel, sur le serveur lui-même, seule source de vérité.
        if _skills_served():
            tools.append(read_skill_tool())

        # `**{"_meta": ...}` : le SDK 2.x accepte aussi `meta=` (les deux sortent
        # en `_meta`), mais la propriété qui compte est que la clé arrive sur le
        # fil en `_meta`. Un test le vérifie
        # sur la CHAÎNE JSON émise, pas sur l'objet Python — `result.meta` rend
        # la même chose quelle que soit la clé sérialisée, donc un test sur
        # l'objet passerait aussi bien sur une sortie invalide.
        #
        # Clé ABSENTE quand il n'y a rien à signaler, plutôt qu'un tableau
        # vide : un client lit pareil dans les deux cas, et un proxy sain n'a
        # pas à publier un `_meta` à chaque tools/list.
        if not unauthorized:
            return types.ListToolsResult(tools=tools)
        return types.ListToolsResult(
            tools=tools,
            **{"_meta": {UNAUTHORIZED_UPSTREAMS_META_KEY: unauthorized}},
        )

    async def handle_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        # `status` et `read_skill` compris : tout appel en cours en est un.
        # Entre deux rounds d'une élicitation (`InputRequiredResult` rendu,
        # rejeu à venir), rien n'est en vol : un redémarrage n'attend pas
        # l'humain, et la question est reposée au rejeu (state invalide).
        with in_flight:
            return await route_call_tool(ctx, params)

    async def route_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        """Route l'appel et rend ce que le CLIENT doit voir de son issue.

        Le `Server` bas niveau du SDK 2.x n'enveloppe plus rien : une exception
        qui sort d'ici devient une erreur JSON-RPC (code 0 si ce n'est pas une
        `MCPError`). La 1.x, elle, rendait TOUTE exception en `isError` portant
        `str(e)` — c'est ce que le modèle lisait, et ce que ce handler
        reproduit. Ne sortent en erreur JSON-RPC que les refus voulus comme
        tels : AUTHORIZATION_REQUIRED, et une `MCPError` levée délibérément par
        un outil inprocess (REF_UNKNOWN de mcp_docs).
        """
        name = params.name
        arguments = params.arguments or {}
        # Nom NU : traité AVANT la résolution par préfixe, qui partirait sinon
        # chercher un upstream appelé « status ».
        if name == STATUS_TOOL_NAME and authorizers:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=build_status_report(upstreams, authorizers, catalog),
                    )
                ]
            )

        if name == READ_SKILL_TOOL_NAME and _skills_served():
            return await call_read_skill(upstreams, authorizers, arguments)

        if name in tool_map:
            upstream_name, orig_name = tool_map[name]
        else:
            resolved = _resolve_via_prefix(name, upstreams)
            if resolved is None:
                return _error_result(f"Outil inconnu : '{name}'")
            upstream_name, orig_name = resolved

        upstream = upstreams[upstream_name]
        if is_local_upstream(upstream):
            # B3 (lot AY) : CORS `*` laisserait toute page web lire et écrire
            # dans les racines ; refus en erreur JSON-RPC, adressé au client.
            guard_local_client(ctx, port)
            # Appairage (relecture A1) : le mode, les accords et les réponses
            # aux questions viennent du client ; seul MIAOU appairé en est un.
            (pairing.check if pairing is not None else closed_check)(ctx)
        if not upstream_is_live(upstream, authorizers.get(upstream_name)):
            if _secret_pending(upstream):
                raise UpstreamSecretRequired(upstream_name)
            if upstream_name not in authorizers:
                # Sans parcours d'autorisation, un upstream non vivant est
                # injoignable : le refuser en AUTHORIZATION_REQUIRED enverrait
                # l'utilisateur autoriser un serveur qui n'a pas d'OAuth.
                return _error_result(_unreachable_message(upstream_name, upstream))
            # Refus AVANT l'appel : l'upstream n'a rien à dire tant qu'il n'est
            # pas autorisé.
            raise UpstreamNotAuthorized(upstream_name)
        bound = getattr(upstream, "call_timeout", None)
        bound = bound if isinstance(bound, (int, float)) and not isinstance(bound, bool) else None
        try:
            with anyio.move_on_after(bound) as scope:
                if isinstance(upstream, InProcessUpstream):
                    # Relais MRTR (lot AY-2) : inprocess seulement ; un outil
                    # stdio/http qui élicite reste en échec (sonde S1g).
                    result = lift_question_meta(
                        await upstream.call_tool(orig_name, arguments, (ctx, params))
                    )
                else:
                    result = await upstream.call_tool(orig_name, arguments)
            if scope.cancelled_caught:
                # L'appel est abandonné (et le compte InFlight libéré par la
                # sortie du `with` de l'appelant) : sans borne, un upstream
                # muet retiendrait indéfiniment la mise à jour du proxy.
                return _error_result(
                    f"Le serveur '{upstream_name}' n'a pas répondu à '{orig_name}' "
                    f"sous {bound:g} s ; appel abandonné (clé `call_timeout` de "
                    f"son entrée de config)."
                )
            return result
        except ToolCrashed as e:
            # Plantage d'un outil inprocess : la cause (trace complète, masquée
            # si l'upstream détient un secret volatil) au journal, et au modèle
            # un texte générique — une exception peut citer un chemin, une
            # config, un secret. Un refus VOLONTAIRE (`ToolError`) ne passe pas
            # ici : son texte est adressé au modèle, et traverse plus bas.
            _error(
                f"Outil '{name}' (serveur '{upstream_name}') : exception imprévue, "
                f"rendue au modèle sans sa cause.\n{e.report.rstrip()}"
            )
            return _error_result(
                f"Erreur interne de l'outil '{name}' : sa cause est au journal du proxy."
            )
        except MCPError as e:
            # Erreur protocolaire voulue par l'outil (REF_UNKNOWN) : elle
            # traverse, `data` intact. Seulement d'un upstream inprocess — celle
            # d'un upstream DISTANT est sa réponse d'erreur à lui, que la 1.x
            # aplatissait en isError, comme on continue de le faire.
            if isinstance(upstream, InProcessUpstream):
                raise
            return _error_result(str(e))
        except Exception as e:
            # L'AS peut ne réclamer l'autorisation qu'ICI : un upstream qui
            # accepte `initialize` et `tools/list` sans jeton n'a encore rien
            # révélé, et le refus n'a donc pas pu être posé plus tôt. Le
            # parcours OAuth du SDK client démarre alors au milieu de CET
            # appel, `_on_redirect` le trouve non interactif et lève.
            #
            # `_unwrap_exception_group` : anyio empaquette ce qui traverse un
            # task group, la cause réelle n'est pas toujours au premier plan.
            if isinstance(_unwrap_exception_group(e), AuthorizationRequired):
                raise UpstreamNotAuthorized(upstream_name) from e
            return _error_result(str(e) or _describe_failure(e))

    def _skills_served() -> bool:
        return SKILLS_EXTENSION_ID in server.extensions

    server = Server(
        "miaou-proxy",
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )
    # Scellement du `requestState` d'un outil inprocess qui élicite (lot AY-2,
    # sonde S1f). `MCPServer` pose ce middleware lui-même, mais celui de
    # l'upstream est court-circuité par l'appel direct de `call_tool` : sans
    # lui, le state sort en JSON clair, et un client y inscrit une acceptation
    # pour d'autres arguments. Il lie aussi le state au nom PRÉFIXÉ et aux
    # arguments reçus par le proxy. Clé éphémère : un redémarrage invalide les
    # questions en attente (-32602 au rejeu, le client la repose).
    server.middleware.append(
        RequestStateBoundary(RequestStateSecurity.ephemeral(), default_audience=server.name)
    )
    return server
