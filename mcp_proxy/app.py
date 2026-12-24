"""Fabrique de l'application Starlette servie par uvicorn."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Mount

from .auth_in import build_token_verifier
from .auth_out import (
    AuthorizationRequired,
    UpstreamAuthorizer,
    _refresh_poll_interval,
    build_authorize_route,
    build_callback_route,
)
from .llm_relay import PREFIX as LLM_PREFIX
from .local_ext import LocalStatus, release_orphan_labels
from .pairing import closed_check
from .logging import _log
from .server import aggregate_instructions, authorize_path, published_tools
from .skills import build_skills_blocks, install_skills
from .upstream import HttpUpstream, InProcessUpstream, Upstream
from .webapp import build_miaou_routes


def build_app(
    mcp_server: Server,
    upstreams: dict[str, Upstream],
    auth: dict[str, Any] | None = None,
    token_verifier: Any = None,
    authorizers: dict[str, UpstreamAuthorizer] | None = None,
    miaou_dist: Path | None = None,
    updater: Any = None,
    catalog: Any = None,
    secrets: Any = None,
    lifecycle: Any = None,
    llm_relay: Any = None,
    port: int | None = None,
    pairing: Any = None,
) -> Any:
    """`auth` : sortie de resolve_auth_config(), ou None (auth désactivée —
    comportement d'avant le lot AB-1, à l'octet près).

    `token_verifier` : implémentation du protocol mcp.server.auth.provider.
    TokenVerifier. Injectable pour les tests ; None → construit depuis `auth`.

    `authorizers` : sortie de build_upstream_authorizers() (auth SORTANTE, lot
    AB-2). Non vide → la route /callback est servie. Rien à voir avec `auth`,
    qui gouverne l'auth entrante : un proxy peut faire l'une, l'autre, les deux
    ou aucune.

    `miaou_dist` : sortie de resolve_miaou_dist(), ou None (rien d'autre que
    `/mcp` et les routes OAuth n'est servi). Sinon MIAOU est servi sous `/app/`
    et `/` y redirige — cf. webapp.py.

    `updater` : un `SelfUpdater` (lot AT), ou None (`self_update` à false :
    ni méthode, ni extension, ni boucle de sonde — surface d'avant le lot).

    `catalog` : le `ToolCatalogCache`, où un upstream en attente de son secret
    volatil (lot AU) retrouve ses `instructions`, et ses skills avec le bloc
    qui les annonce.

    `secrets` : un `VolatileSecrets` (lot AU), ou None (aucun upstream à
    secret volatil : ni méthode, ni extension). L'extension n'est publiée que
    s'il reste un consommateur après le démarrage.

    `lifecycle` : un `Lifecycle` (lot AV), ou None (`lifecycle` à false, et
    tests) : ni méthode, ni extension `miaou/lifecycle`.

    `llm_relay` : un `LlmRelay`, ou None (clef `llm` sans backend actif) :
    rien n'est servi sous `/llm/`. Aiguillé par le wrapper ASGI final, AVANT
    l'app Starlette, donc hors de l'auth entrante et du CORS — cf.
    llm_relay.py. Son client HTTP est refermé à l'extinction.
    """
    from contextlib import asynccontextmanager

    # Plafond de corps et expiration des sessions : mêmes valeurs que les
    # serveurs autonomes (mcp_base), et pour les mêmes raisons — le SDK 2.x
    # refuserait sinon en 413 tout document de plus de 3 Mo environ envoyé en
    # `content_b64`, et tuerait une session restée 30 min sans requête.
    # `security_settings` reste absent : None vaut, dans le manager, protection
    # DNS-rebinding DÉSACTIVÉE (l'`Origin: null` de MIAOU en file:// passe).
    from mcp_base import MAX_REQUEST_BODY_BYTES, SESSION_IDLE_TIMEOUT_S

    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        event_store=None,
        json_response=False,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        session_idle_timeout=SESSION_IDLE_TIMEOUT_S,
    )

    async def publish_surface() -> None:
        """Calcule ce que le proxy publie d'après l'état de ses upstreams :
        `instructions` (texte libre et bloc des skills) et extension Skills.

        Au lifespan, après le démarrage des upstreams ; et de nouveau après
        chaque `authorize()` réussi, qui redémarre un upstream avec son jeton —
        sans quoi un upstream non autorisé au démarrage n'aurait ni section
        d'instructions ni skills relayées avant le redémarrage du proxy. Visible
        à la prochaine connexion d'un client : les `instructions` se lisent au
        handshake. L'enregistrement des handlers de skills est idempotent.

        Écriture différée, et non un paramètre de construction :
        build_proxy_server() s'exécute AVANT start(), donc avant que le moindre
        upstream ait été interrogé — les instructions y seraient vides pour tout
        le monde, en silence. Le SDK relit `Server.instructions` à chaque
        create_initialization_options() (lowlevel/server.py), si bien qu'une
        écriture postérieure à la construction est vue par tout `initialize`
        client. Les capacités étant calculées à chaque server/discover, un
        enregistrement tardif des skills l'est aussi. Une erreur ici prive le
        proxy de skills, pas d'outils."""
        try:
            skills_blocks = await build_skills_blocks(upstreams, authorizers, catalog)
        except Exception as e:
            skills_blocks = {}
            _log(f"Bloc des skills non généré ({type(e).__name__}: {e}).")
        mcp_server.instructions = aggregate_instructions(upstreams, skills_blocks)
        try:
            if await install_skills(mcp_server, upstreams, authorizers, catalog):
                _log("Extension Skills servie.")
        except Exception as e:
            _log(f"Extension Skills non servie ({type(e).__name__}: {e}).")

    @asynccontextmanager
    async def lifespan(app: Starlette):
        import anyio

        async def _start_upstreams(started: list[Upstream]) -> None:
            _log(f"Upstream servers ({len(upstreams)}):")
            # Un upstream qui refuse de démarrer (clef d'API absente, module
            # introuvable, subprocess qui ne répond pas) ne doit pas empêcher le
            # proxy de servir les autres : on le signale, on le retire de la table
            # de routage, et on continue. Retrait indispensable — un upstream resté
            # dans la table serait visible de _resolve_via_prefix et un appel
            # d'outil échouerait de façon obscure au lieu d'être simplement absent
            # de tools/list.
            #
            # UNE exception, et une seule : « pas encore autorisé » n'est pas une
            # panne. Ça ne se répare pas par un redémarrage mais par un clic, et
            # le retirer rendrait son propre parcours d'autorisation
            # inatteignable (/authorize/{name} ne le trouverait plus). Il reste
            # donc dans la table, sans session — cf. AuthorizationRequired.
            # Ce qu'on sait AVANT d'appeler quoi que ce soit : un upstream
            # OAuth dont le stockage ne porte pas de jeton utilisable exigera
            # une autorisation. Purement local (lecture de fichier), donc
            # gratuit et sans requête sortante — le boot n'est pas retardé.
            #
            # Sans cet amorçage, le seul événement qui révèle l'autorisation
            # manquante est un `_on_redirect`, lequel n'a lieu qu'au premier
            # appel réellement émis : un upstream qui accepte `initialize` ET
            # `tools/list` sans jeton (Jira d'entreprise, observé en
            # production) resterait donc annoncé sans réserve jusqu'à ce que
            # l'utilisateur se prenne l'échec. C'est précisément ce que la
            # surface `_meta` existe pour éviter.
            for name, authorizer in (authorizers or {}).items():
                storage = getattr(authorizer, "_storage", None)
                probe = getattr(storage, "has_usable_token", None)
                if probe is None:
                    continue
                try:
                    if not await probe():
                        authorizer.authorization_pending = True
                        continue
                    # Le stockage dit « utilisable », ce qui inclut UN JETON
                    # EXPIRÉ porteur d'un refresh token : utilisable au sens
                    # où il se renouvelle sans l'utilisateur, pas au sens où
                    # il partirait tel quel. Tenter le renouvellement ICI
                    # plutôt que d'attendre le premier appel ou le premier
                    # réveil de la boucle (plusieurs minutes), sans quoi le
                    # proxy démarre en annonçant un upstream disponible dont
                    # le tout premier appel d'outil échouera — mesuré sur le
                    # terrain le 2026-09-08.
                    #
                    # Ne renouvelle QUE si l'échéance est proche
                    # (`refresh_if_due` sort sans requête sinon) : un
                    # démarrage avec des jetons frais ne coûte rien.
                    refresher = getattr(authorizer, "refresh_if_due", None)
                    if refresher is not None:
                        await refresher()
                except Exception as e:
                    # Une surface facultative ne doit jamais empêcher un
                    # démarrage : au pire on ne signale pas, et le refus à
                    # l'appel reste le filet.
                    _log(f"  {name:<12} état d'autorisation indéterminé ({e})")

            # Les distants (stdio, http) partent EN PREMIER et ENSEMBLE : un
            # subprocess qui charge ses dépendances ou un serveur injoignable
            # coûte jusqu'à sa borne (20 s, 30 s), et ces bornes ne doivent pas
            # s'additionner. Les inprocess, rapides, se démarrent ensuite dans
            # la tâche du lifespan, pendant que les distants avancent. Chaque
            # `start()` tourne dans une tâche fille : les contextes du SDK d'un
            # distant vivent dans SA tâche de service (cf. StdioUpstream et
            # HttpUpstream), ce qui rend ce lancement depuis n'importe quelle
            # tâche sans danger pour les cancel scopes.
            #
            # Journal : chaque upstream rédige ses lignes dans `lines`, et
            # `flush` les écrit dans l'ORDRE DE LA CONFIG dès que tous les
            # précédents sont écrits — déterministe, et le plus tôt possible.
            failed: list[str] = []
            order = list(upstreams.items())
            lines: dict[str, list[str]] = {}
            written = 0

            def flush() -> None:
                nonlocal written
                while written < len(order) and order[written][0] in lines:
                    for line in lines[order[written][0]]:
                        _log(line)
                    written += 1

            async def start_one(name: str, upstream: Upstream) -> None:
                lines[name] = await _start_one(name, upstream)
                flush()

            async def _start_one(name: str, upstream: Upstream) -> list[str]:
                try:
                    await upstream.start()
                except AuthorizationRequired as e:
                    return [
                        f"  {name:<12} unauthorized — {e}",
                        f"  {'':<12} autoriser : {authorize_path(name)}",
                    ]
                except Exception as e:
                    failed.append(name)
                    return [f"  {name:<12} unavailable — {e}"]
                if getattr(upstream, "secret_pending", False) is True:
                    # Dans la table, non construit (lot AU) : ses outils et ses
                    # instructions viennent du cache, ses appels sont refusés
                    # en SECRET_REQUIRED jusqu'à la saisie dans MIAOU.
                    known = 0
                    if catalog is not None:
                        upstream.instructions = catalog.recall_instructions(name)
                        known = len(catalog.recall(name)[0])
                    return [
                        f"  {name:<12} pending — volatile secret "
                        f"« {upstream.volatile_key} » to enter in MIAOU "
                        f"({known} tool{'s' if known != 1 else ''} from cache)"
                    ]
                started.append(upstream)
                # Le nombre d'outils n'est connu qu'après start() : un upstream
                # inprocess n'a pas encore son MCPServer avant, et un stdio
                # n'a pas fait son handshake. Un upstream qui démarre mais dont
                # list_tools() échoue ne doit pas empêcher le proxy de servir les
                # autres — on le signale sans propager.
                try:
                    count = len(published_tools(upstream, await upstream.list_tools()))
                    detail = f"{count} tool{'s' if count != 1 else ''}"
                except Exception as e:
                    detail = f"tools unavailable ({type(e).__name__})"
                # Skills servies, quand le proxy les relaie : le journal dit
                # ainsi d'un coup d'œil quels upstreams en fournissent.
                if upstream.serves_skills:
                    try:
                        skills = len(await upstream.list_skills())
                        if skills:
                            detail += f", {skills} skill{'s' if skills != 1 else ''}"
                    except Exception as e:
                        detail += f", skills unavailable ({type(e).__name__})"
                # Ère négociée, pour un upstream stdio ou http : c'est ici
                # qu'on voit qu'un upstream est abordé en legacy.
                if upstream.protocol_version:
                    detail += f" ({upstream.protocol_version})"
                return [f"  {name:<12} {detail}"]

            # Le task group n'est qu'un moyen d'attendre les distants : il ne
            # porte aucun contexte du SDK, et une annulation le traverse.
            async with anyio.create_task_group() as starting:
                for name, upstream in order:
                    if not isinstance(upstream, InProcessUpstream):
                        starting.start_soon(start_one, name, upstream)
                # `start_soon` ne lance rien avant le prochain point de
                # suspension : sans lui, le premier inprocess partirait avant
                # les distants.
                await anyio.sleep(0)
                for name, upstream in order:
                    if isinstance(upstream, InProcessUpstream):
                        await start_one(name, upstream)
            for name in failed:
                del upstreams[name]

        # UN task group, de la durée de vie du proxy, qui héberge deux sortes de
        # tâches : les tâches de service des upstreams HTTP (leurs contextes
        # anyio doivent être ouverts ET refermés dans la même tâche, cf.
        # HttpUpstream) et les parcours d'autorisation déclenchés par
        # /authorize/{name} (qui doivent survivre à la requête qui les lance,
        # sans quoi le navigateur resterait suspendu pendant qu'on attend son
        # propre retour sur /callback).
        async def _refresh_loop() -> None:
            """Renouvelle d'avance les jetons qui vont expirer.

            Le refresh du SDK étant passif (il n'a lieu qu'au passage d'une
            requête), un upstream inutilisé assez longtemps perd son access
            token PUIS son refresh token, et redemande une autorisation
            manuelle. Cette boucle couvre cette inactivité, et elle seule : le
            chemin normal reste le refresh passif, au fil des appels.

            Jamais bruyante quand tout va bien — `refresh_if_due` ne fait rien
            tant que l'échéance est loin, et ne log que lorsqu'il se passe
            quelque chose. Une exception ici ne doit pas emporter le task
            group, donc le proxy : on la signale et on continue.
            """
            while True:
                # Recalculé à CHAQUE tour : au premier réveil aucun jeton n'a
                # encore été observé, et la période se resserre d'elle-même dès
                # qu'on connaît la durée de vie réellement émise par l'AS.
                await anyio.sleep(_refresh_poll_interval(authorizers))
                for name, authorizer in (authorizers or {}).items():
                    try:
                        await authorizer.refresh_if_due()
                    except Exception as e:  # pragma: no cover - filet
                        _log(f"Renouvellement de '{name}' interrompu ({e}).")

        async with anyio.create_task_group() as tg:
            app.state.task_group = tg
            for upstream in upstreams.values():
                if isinstance(upstream, HttpUpstream):
                    upstream.host_tasks_in(tg)

            # Remplie AU FIL du démarrage par `_start_upstreams` : annulé en
            # route (Ctrl-C pendant le boot, upstream qui ne répond pas), le
            # `finally` arrête quand même ceux qui ont déjà démarré.
            started: list[Upstream] = []
            try:
                await _start_upstreams(started)
                # Les consommateurs ne sont connus qu'après le démarrage (un
                # `check_config` qui lève écarte l'upstream) ; avant
                # session_manager.run(), aucun client n'a encore découvert.
                if secrets is not None:
                    secrets.publish_surface = publish_surface
                    secrets.attach()
                    if secrets.keys:
                        secrets.install(mcp_server)
                        _log(
                            "Secrets volatils à saisir dans MIAOU : "
                            + ", ".join(f"« {k} »" for k in secrets.keys) + "."
                        )
                # Extension `miaou/local` (lot AY) : seulement si un serveur
                # `local` a démarré, ce qu'on ne sait qu'ici.
                local_status = LocalStatus(upstreams, port=port, pairing=pairing)
                if not local_status.active:
                    release_orphan_labels()  # relecture S4-9 (Windows)
                if local_status.active:
                    local_status.install(mcp_server)
                    _log("Extension miaou/local servie.")
                    # Port du proxy fermé aux commandes (relecture A1, second
                    # rempart de l'appairage).
                    local_status.tell_port()
                    if pairing is not None:
                        pairing.active = True
                        pairing.peer_confined = local_status.peer_confined
                        pairing.announce()
                    if lifecycle is not None:
                        # `restart` + `force` couperait MIAOU à volonté : verrouillé
                        # comme les outils `local` (relecture A1).
                        lifecycle.guard = pairing.check if pairing is not None else closed_check
                # Avant session_manager.run() : aucun client ne peut avoir fait
                # son handshake avant que la surface soit publiée.
                await publish_surface()
                # Lancée APRÈS le démarrage : elle n'a rien à faire tant qu'un
                # upstream n'a pas de jeton, et le premier réveil est de toute
                # façon différé d'un intervalle. Annulée avec le task group à
                # l'extinction (cancel_scope.cancel() du finally).
                if authorizers:
                    tg.start_soon(_refresh_loop)
                # Première sonde en arrière-plan : un `ls-remote` ne retarde
                # pas le démarrage. Annulée avec le task group.
                if updater is not None:
                    tg.start_soon(updater.run)
                # session_manager.run() initialise le task group interne requis pour
                # traiter les requêtes MCP (sans ça : RuntimeError "Task group is not initialized").
                async with session_manager.run():
                    yield
            finally:
                names = {id(u): n for n, u in upstreams.items()}
                for upstream in started:
                    try:
                        await upstream.stop()
                    except Exception as e:
                        _log(
                            f"Arrêt de '{names.get(id(upstream), '?')}' en échec "
                            f"({type(e).__name__}: {e})."
                        )
                if llm_relay is not None:
                    try:
                        await llm_relay.aclose()
                    except Exception as e:  # pragma: no cover - filet
                        _log(f"Arrêt du relais LLM en échec ({type(e).__name__}: {e}).")
                # Sans annulation explicite, les tâches de service encore
                # vivantes retiendraient le task group — donc l'extinction.
                tg.cancel_scope.cancel()

    if updater is not None:
        # Dès la construction : les capacités se calculent à chaque
        # server/discover, aucun client ne peut arriver avant.
        updater.install(mcp_server)
    if lifecycle is not None:
        # Même moment, pour la même raison.
        lifecycle.install(mcp_server)

    async def handle_mcp(scope: Any, receive: Any, send: Any) -> None:
        await session_manager.handle_request(scope, receive, send)

    routes: list[Any] = []
    middleware: list[Any] = []
    mcp_endpoint: Any = handle_mcp

    if auth is not None:
        from starlette.middleware import Middleware
        from starlette.middleware.authentication import AuthenticationMiddleware
        from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
        from mcp.server.auth.middleware.bearer_auth import (
            BearerAuthBackend,
            RequireAuthMiddleware,
        )
        from mcp.server.auth.routes import (
            build_resource_metadata_url,
            create_protected_resource_routes,
        )
        from pydantic import AnyHttpUrl

        if token_verifier is None:
            token_verifier = build_token_verifier(auth)

        # Métadonnées de ressource protégée (RFC 9728). Servies à
        # /.well-known/oauth-protected-resource/mcp — le chemin de la ressource
        # est SUFFIXÉ au well-known (RFC 9728 §3.1), ce n'est pas la racine.
        # Ces routes restent PUBLIQUES : un client non authentifié doit pouvoir
        # les lire, c'est tout leur objet. Les envelopper dans l'auth ferme la
        # boucle — le client ne peut alors jamais apprendre où s'authentifier.
        #
        # Les URL partent en CHAÎNES, telles que la config les donne, et non en
        # `AnyHttpUrl` construits ici : un `AnyHttpUrl` déjà construit est
        # normalisé, et une URL sans chemin y gagne un slash final
        # (`http://as` → `http://as/`). Or un client du SDK 2.x compare l'issuer
        # de l'AS à `authorization_servers[0]` À L'OCTET PRÈS (RFC 8414 §3.3) :
        # face à un AS qui se déclare sans slash, le slash ajouté ici fait
        # échouer tout le parcours. Une chaîne, elle, est validée par le modèle
        # (`url_preserve_empty_path`) sans être réécrite.
        routes.extend(
            create_protected_resource_routes(
                resource_url=auth["resource_url"],
                authorization_servers=list(auth["authorization_servers"]),
                scopes_supported=auth.get("scopes_supported"),
                resource_name="miaou-proxy",
            )
        )

        # AuthenticationMiddleware peuple scope["user"] SANS exiger de jeton ;
        # c'est RequireAuthMiddleware, posé sur le seul endpoint MCP, qui exige.
        middleware = [
            Middleware(
                AuthenticationMiddleware,
                backend=BearerAuthBackend(token_verifier),
            ),
            Middleware(AuthContextMiddleware),
        ]

        # resource_metadata_url est ce qui fait porter au 401 le pointeur
        # `resource_metadata="…"` du header WWW-Authenticate — sans lui, le
        # client reçoit un 401 nu et ne sait pas où aller. La branche qui
        # l'ajoute porte un `# pragma: no cover` dans le SDK : non couverte en
        # amont, donc épinglée par un test de ce dépôt.
        mcp_endpoint = RequireAuthMiddleware(
            handle_mcp,
            auth["required_scopes"],
            build_resource_metadata_url(AnyHttpUrl(auth["resource_url"])),
        )

    if authorizers:
        # Posées AVANT le Mount("/mcp") : une route explicite doit être trouvée
        # avant un montage de préfixe (Starlette retient la première qui matche).
        # Publiques à dessein, cf. build_callback_route.
        routes.append(build_callback_route(authorizers))
        routes.append(build_authorize_route(authorizers, upstreams, on_authorized=publish_surface))

    routes.append(Mount("/mcp", app=mcp_endpoint))

    # Après /mcp et les routes OAuth : elles gardent la priorité. Hors de
    # `mcp_endpoint`, donc publiques même quand l'auth entrante est active.
    if miaou_dist is not None:
        routes.extend(build_miaou_routes(miaou_dist))

    app = Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS", "DELETE"],
        allow_headers=["*"],
        # WWW-Authenticate est exposé sinon un client navigateur en
        # cross-origin ne peut pas LIRE le header du 401 qu'on prend soin
        # d'émettre : il verrait un 401 nu. Invisible en test curl (pas de
        # politique CORS), fatal en usage réel.
        # allow_credentials reste ABSENT : le combo avec allow_origins=["*"]
        # est interdit par la spec CORS, et c'est ce qui fait accepter
        # l'Origin: null de MIAOU ouvert en file://.
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
    )

    # Mount("/mcp", ...) traite /mcp comme un préfixe et redirige en 307 vers
    # /mcp/ (strict-slash Starlette). Beaucoup de clients MCP tapent /mcp sans
    # slash final et ne suivent pas la redirection sur les requêtes POST/DELETE.
    # On réécrit le path en amont du routeur pour éviter la redirection.
    inner_app = app

    async def strip_trailing_slash_redirect(scope: Any, receive: Any, send: Any) -> None:
        # Relais LLM : avant l'app, donc avant l'AuthenticationMiddleware de
        # l'auth entrante, qui prendrait la clef d'API du client pour un jeton
        # à vérifier (et le journaliserait refusé à chaque appel).
        if (
            llm_relay is not None
            and scope["type"] == "http"
            and (scope["path"] == LLM_PREFIX or scope["path"].startswith(LLM_PREFIX + "/"))
        ):
            await llm_relay(scope, receive, send)
            return
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            scope["raw_path"] = b"/mcp/"
        await inner_app(scope, receive, send)

    return strip_trailing_slash_redirect
