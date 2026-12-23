# Tests

Les commandes canoniques sont dans `CLAUDE.md`. Ici : ce que chaque suite mocke,
et le script d'appel réel.

Les tests de bench mockent `asyncio.sleep` pour éviter les délais de 2 s.
Les tests de weather et de fetch mockent `urllib.request.OpenerDirector.open` — aucun appel
réseau réel, aucune clef requise.
`test_web_search.py` (recherche multi-moteurs de `mcp_web`) mocke le même `open` avec un
routeur par fragment d'URL (`_Router`) : chaque moteur reçoit sa réponse, les requêtes
sont comptées par moteur pour prouver qu'un moteur en pause ou après une réponse vide
n'est pas interrogé, et les `HTTPError` levées sont gardées pour vérifier leur
fermeture. L'état DDG étant celui du processus (`ddg.ENGINE`), une fixture le remet à
zéro et coupe l'espacement ; une autre retire `BRAVE_API_KEY`/`OLLAMA_API_KEY` de
l'environnement, sans quoi la chaîne construite dépendrait du shell. Le corps du 422
de Brave sur clef invalide y est celui mesuré le 2026-10-05.
Les tests du proxy mockent les upstreams ou utilisent InProcessUpstream sur mcp_bench réel.
Ils parlent au `Server` du proxy par `tests/proxy_client.py` (`list_tools`, `call_tool`) :
un `Client(server, mode="legacy")` du SDK, donc le vrai chemin JSON-RPC de la poignée de
main `initialize` — celui de MIAOU. **Jamais le mode par défaut** : `auto` négocie la
révision 2026-07-28 et dispatche EN DIRECT, sans sérialisation, si bien qu'un test vert y
prouverait le mauvais chemin. Ce passage par le fil rend aussi les tests plus forts qu'un
appel au handler : un `_meta` mal aliasé est jeté à la relecture côté client (le SDK 2.x
ignore les champs inconnus), une erreur protocolaire arrive en `MCPError` avec son `data`.
Le harnais déballe l'`ExceptionGroup` d'anyio dont le transport en mémoire enveloppe
l'erreur (`_single_cause`). Les tests des serveurs, eux, appellent l'outil par
`_tool_manager.call_tool(nom, args, None)` : le contexte est obligatoire en 2.x, `None`
suffit à un outil qui n'en déclare pas.
`tests/test_proxy_era.py` fait, lui, de VRAIS handshakes avec des upstreams stdio et
http, pour la négociation d'ère : sans réseau, un subprocess `sys.executable` pour stdio
(`tests/era_fixture_server.py`, un `MCPServer` 2.x avec instructions, une extension et un
outil annoté `x-mcp-header` ; `tests/legacy_stdio_fixture.py`, faux serveur en
bibliothèque standard qui ne parle que `initialize` et journalise chaque message reçu —
un vrai serveur 1.x exigerait un téléchargement) ; pour http, `_build_http_client`
remplacé par un client `httpx2.ASGITransport` sur l'app streamable-http du même
`MCPServer` (le flux GET SSE de l'ère legacy y passe, fermeture comprise), avec un hook
de requête qui enregistre ce qui part. L'upstream http legacy est ce serveur 2.x derrière
un middleware qui répond à toute requête `MCP-Protocol-Version: 2026-07-28` ce que répond
un serveur 1.28.1 (400, `-32600`, `id: "server-error"`). L'identité legacy se vérifie en
comparant la session du mode `auto` à celle du mode `legacy`, message par message. Un
second middleware répond à tout `tools/call` une erreur JSON-RPC (400 avec corps) : la
seule façon de voir l'erreur d'un upstream http traverser le VRAI `HttpUpstream.call_tool`
et son task group — un upstream `MagicMock`, comme dans `test_proxy.py`, ne l'a jamais
vue enveloppée.
`tests/test_proxy_remote_skills.py` reprend cet outillage pour les skills relayées :
`tests/skills_fixture_server.py`, lancé en script, sert l'extension Skills de `mcp_base`
sur stdio (`python skills_fixture_server.py <skills_dir> [<requires_skill>]`), et son
`build(config)` donne l'app http. La skill de fixture porte CRLF, BOM, emoji et un
fichier binaire : les octets lus à travers le proxy sont comparés à ceux du disque, et
aux empreintes que l'upstream publie. Le legacy est tenu par ce qui PART : aucune
méthode `skills/*` ni `resources/*` dans ce qu'enregistre le hook httpx2 (2.x forcé en
legacy, qui répondrait s'il était interrogé ; 2.x derrière le middleware 1.x) ni dans le
journal de `legacy_stdio_fixture.py`. Un middleware refuse `skills/get` en 400 avec
corps, ou ne répond jamais (borne de la requête) ; la mort d'un upstream stdio se
provoque en tuant son subprocess, dont la fixture a écrit le PID (`tests/procs.py`),
sans passer par `stop()`.
Les formes que nos serveurs n'émettent jamais viennent de `tests/fabricated_skills_server.py`
(un `MCPServer` dont l'extension Skills rend des entrées FABRIQUÉES) : deux pages dont la
seconde répète son curseur et dit `private`, `"dynamic"`, URI hors `skill://`, fichier
sans `uri`, `name` ou `description` absents, description trop longue, entrée qui n'est
pas un objet, skill servie non listée ; `build("empty")`, extension déclarée et listage
vide. Ce qu'ils couvrent est jugé sur NOTRE lecture de la spec, aucun upstream tiers ne
servant encore l'extension.
`tests/test_proxy_layers.py` (config en couches, `state/`) joue les vecteurs de l'annexe A
de la RFC 7386 sur `merge_patch`, et vérifie l'allègement comme PROPRIÉTÉ — config
effective inchangée — sur une copie retouchée du vrai `config.defaults.jsonc`, pas
seulement sur des dicts choisis. `--print-config` et `--migrate-config` passent par
`entry.main()` (`monkeypatch.chdir` sur `tmp_path`, `sys.argv` remplacé). Les chaînes jetables y sont en
`.json` comme en `.jsonc` : les deux formats sont pris en charge.
`tests/test_proxy_configwatch.py` (surveillance de la config, lot AV) fait comme `main()`
pour prendre sa référence — chaîne, couches, `prepare_config` — puis réécrit les fichiers
d'une chaîne jetable sous `tmp_path` (apparition, retrait, commentaire seul, contenu
reformaté, JSON tronqué, `--config` disparu, couche illisible par un `read_text` qui lève).
L'environnement de substitution est passé explicitement, si bien qu'`os.environ` modifié
après coup prouve qu'il n'entre ni dans l'empreinte ni dans la validation. La validation
partagée se tient par un inventaire : chaque refus de config de `main()` (lecture,
port, `miaou_dist`, `self_update`, auth entrante, `build_upstreams`, autorisations
sortantes) a son cas, qui doit rendre `invalid` ET faire sortir `entry.main()` en 1 avec
`ERROR:    <la même cause>` — un écart de message est un écart de chemin. Le `bind`
d'essai vise un port tenu par un socket en écoute du test ; « pas d'essai » se prouve en
remplaçant `probe_bind` par un `pytest.fail`. `build_upstreams` se patche dans
`mcp_proxy.configwatch`, qui l'appelle, et non plus dans `entry`.
`tests/test_proxy_logging.py` juge les écrivains du journal (proxy, uvicorn,
bibliothèques, `--debug-auth`) sur la même règle de couleur et d'horodatage, par leurs vrais formateurs,
et remet à chaque test l'horodatage et le puits de `server_log`, globaux au processus.
`tests/test_proxy_lifecycle.py` (extension `miaou/lifecycle`, lot AV) monte la `Lifecycle`
sur une chaîne jetable, la sortie demandée notée dans une liste au lieu d'arrêter quoi
que ce soit, et lui parle en JSON-RPC moderne sur le `Server` du proxy. Chaque refus de
`restart` est testé avec TOUS les refus suivants réunis (config cassée, appels en vol,
application en cours) : c'est ce qui fige l'ordre, un refus testé seul ne le prouve pas.
Les variables du superviseur sont retirées en fixture autouse (la suite peut tourner
elle-même sous `supervise.sh`). Deux bouts-en-bouts : `serve_http` sur un vrai uvicorn
(thread principal, client streamable-http dans un autre, comme pour la sortie en 42),
qui doit sortir en 43 après avoir répondu ; et le vrai `main()` lancé par
`scripts/supervise.sh` en subprocess (`python -m mcp_proxy --config`, port libre), dont
on lit l'état, édite la config, demande le redémarrage, puis attend un `instance`
différent. Ce dernier se lance en `start_new_session` et s'arrête par `killpg` sur SON
groupe — jamais un `pkill` par motif, qui viserait aussi l'instance de l'utilisateur ;
sauté sans bash ni groupes POSIX.
`tests/test_proxy_webapp.py` (MIAOU servi sous `/app/`) monte un `dist/` factice dans
`tmp_path` et l'interroge à trois niveaux : les purs de `webapp.py`, l'app de
`build_app` sur `httpx2.ASGITransport` (wrapper ASGI compris), et un **vrai uvicorn**
sur un port éphémère (`port=0`, lancé dans un thread, port relu sur sa socket),
interrogé par `http.client` — le seul niveau qui montre les en-têtes réellement émis
et la revalidation après un `git pull` simulé (fichier réécrit, mtime avancé). Le cas
Windows (registre qui type `.js` en `text/plain`) se simule en remplaçant
**`starlette.responses.guess_type`** : Starlette importe la fonction par son nom, et
remplacer `mimetypes.guess_type` laisse le test vert même sans la table de types —
vérifié en retirant la table.
`tests/test_proxy_llm.py` (relais LLM, `llm_relay.py`) : les purs (validation de
`llm`, deux couches qui écrivent un nom en deux casses par vrai `load_layers`, règles
d'en-têtes, découpe et garde du chemin), puis l'app de `build_app` sur
`httpx2.ASGITransport`, vers un amont Starlette ENREGISTREUR injecté par le
`transport` de `LlmRelay` (en-têtes reçus comparés à la liste exacte, `Set-Cookie`
répété, garde d'origine, 502/504 par `MockTransport`, auth entrante dont le
vérificateur n'est appelé que pour `/mcp`, journal des en-têtes de réponse). Enfin **deux vrais uvicorn**, proxy et
amont SSE. `ASGITransport` lit toute la réponse avant de la rendre : il ne prouve ni
le streaming ni l'arrêt sur départ du client. L'amont attend le feu vert du test
avant son second événement, donc un relais qui tamponne ne rend jamais le premier ;
et un flux sans fin doit voir son générateur refermé après un `shutdown` de la
socket cliente. Chacun des deux a été vu rouge, de même que la garde
`Sec-Fetch-Site` et le retrait du `User-Agent` de httpx2, en cassant le code.
Les tests qui interceptent le client HTTP du SDK patchent **`httpx2`** (`AsyncClient`,
`MockTransport`, `Response`) : le SDK 2.x n'emploie plus `httpx`, et un patch resté sur
l'ancien nom ne lève rien — il ne patche plus rien, et le test part sur le réseau.
`tests/test_proxy_selfupdate.py` (mise à jour du proxy par lui-même, `selfupdate.py`)
travaille sur de **vrais dépôts jetables** sous `tmp_path`, sans réseau : un dépôt nu sert
de remote, un clone `seed` y publie, et le « clone du proxy » est un second clone dont le
remote s'appelle `fork` et la branche `trunk` — un code qui supposerait `origin` ou `main`
y échoue. La config git de l'utilisateur est neutralisée en fixture autouse
(`GIT_CONFIG_GLOBAL` vers un fichier vide, `GIT_CONFIG_NOSYSTEM`) : une signature de
commits ou un hook global casseraient sinon les commits de fixture. « Aucun fetch » se
prouve par l'absence de `.git/FETCH_HEAD`. Ce que git ne produit pas sur un dépôt local
(refus d'authentification sous plusieurs formes, « dubious ownership », `ls-remote` qui
ne répond plus, reset qui échoue) passe par un **faux `git` en Python** (`fake_git`),
qui répond pour une sous-commande et délègue au vrai pour le reste ; `route_git` remplace
`subprocess.Popen` par une sous-classe qui lance ce script à la place de `git` tout court
(le vrai git des dépôts jetables, appelé par son chemin, passe tel quel). Le timeout se
teste avec un faux git qui lance un petit-enfant gardant stdout et stderr (tout l'arbre
doit mourir), puis sans `os.killpg` ni `taskkill` (repli : l'appel rend quand même la
main, et le petit-enfant est constaté vivant, faute de quoi le test ne mesurerait rien). Le checkout interrompu se
provoque par un dossier suivi passé en `0o555`, sur lequel la cible ajoute un fichier ;
le test est sauté sous root, que ces droits n'arrêtent pas. L'extension
(`updater.py`) se teste en JSON-RPC moderne sur le `Server` du proxy (le harnais legacy
ne voit pas les `extensions`), `scripts/supervise.sh` par `bash` sur une fausse commande
qui rend une suite de codes de sortie (42, 42, 0…), exécuté puis sourcé. Deux tests de
bout en bout lancent `serve_http` sur un **vrai uvicorn** dans le thread principal (il
pose des gestionnaires de signaux), le client MCP streamable-http dans un autre : `apply`
répond, puis le processus sort en 42 ; pour une mise à jour MIAOU seule, `/app/version.json`
change sans sortie. Un garde-fou envoie SIGINT au bout de 30 s, pour qu'un test cassé
échoue au lieu de pendre. La sortie en 42 elle-même, et son ordre face au SIGUSR1, se
testent aussi avec le double d'uvicorn de `test_proxy.py`.
`tests/test_proxy_volatile.py` (secrets volatils, lot AU) s'appuie sur
`tests/volatile_fixture_server.py`, upstream inprocess dont `check_config` et `build`
notent ce qu'ils reçoivent (`CHECKS`, `BUILDS`, vidés en fixture autouse) : « aucun appel
sortant » se prouve par un `BUILDS` inchangé. L'extension passe par l'app Starlette
ENTIÈRE (lifespan de `build_app` compris) sur `httpx2.ASGITransport`, client MCP moderne
au-dessus : c'est le seul moyen de poser `Host` et `Origin` comme un navigateur (le
harnais en mémoire n'a pas de requête HTTP, et la garde le refuse). La non-fuite fait
lever par `build` un message qui cite la config, puis cherche la valeur dans stdout,
stderr, la réponse, `status` et tout fichier écrit sous `tmp_path`. L'identité à l'octet
des outils rappelés du cache se compare sur le JSON émis, pour un outil dont les
propriétés ne sont pas dans l'ordre alphabétique (sur `mcp_bench`, un cache trié passait).
`tests/test_secret_demo.py` couvre le serveur de démonstration.

Vecteurs d'édition communs avec MIAOU : `tests/vectors/edit-vectors.json` est la COPIE
à l'identique de la table de MIAOU (`tests/vectors/edit-vectors.json`, lot AZ-1 de MIAOU,
qui réimplémente le contrat d'`edit` en JS). `tests/test_local_edit_vectors.py` la joue
contre `fswrite.plan_edit` (fichier écrit sous `tmp_path`, texte attendu ou fragment de
refus commun aux deux implémentations) et compare l'empreinte du fichier à une constante,
la même que côté MIAOU : une copie modifiée d'un seul côté rougit. Modifier la table = la
recopier dans l'autre dépôt ET changer les deux constantes.

Serveur `local` (lot AY-1) : `tests/test_local_paths.py` teste la garde — formes Windows
par la fonction pure `normalize_input` (exécutée sous tout OS), liens sortants et
entrants, `..`, casse, interdits jugés après résolution, et une PROPRIÉTÉ sur plus de
10 000 chemins générés (accepté ⇔ résolu dans la racine, hors interdits et hors `.git`) ;
liens symboliques sautés sous Windows. `tests/test_local_fs.py` et `tests/test_local_git.py`
travaillent sur des arbres et des dépôts jetables sous `tmp_path`, config git de
l'utilisateur neutralisée (`GIT_CONFIG_GLOBAL` vide, `GIT_CONFIG_NOSYSTEM`, comme
`test_proxy_selfupdate.py`). Preuves de sécurité : un script témoin posé en
`core.fsmonitor`, `core.pager`, `diff.external`, textconv et `pager.*` du dépôt ne doit
rien créer après chaque outil git, et un témoin du témoin montre qu'un git ordinaire
lance bien le diff externe ; `git_status` laisse `.git/index` intact (contenu et mtime)
alors qu'un `git status` ordinaire le réécrit sur une entrée périmée ; une révision
`--output=…` n'écrit rien. Chacun a été rejoué contre une version sans sa protection et
y échoue (sauf le pager, jamais lancé hors TTY). Défauts de la relecture d'AY-1, chacun
avec son test rejoué sans la correction : regex catastrophique tuée à une échéance
injectée courte (sans le sous-processus, le test reste figé), filtres `clean`/`process`
témoins non lancés (et lancés par un `git add` ordinaire), contenu d'un `deny` et d'un
`~/.ssh/config` suivi absent de `show`/`diff`/`log -p`/`status`, nom d'un interdit absent
des listes, interdit accentué en NFD (macOS), blame d'une ligne géante, classe de glob
invalide. `tests/test_proxy_local.py` : deux
instances derrière le proxy (lifespan de `build_app`), outils préfixés, extension
`miaou/local` déclarée seulement si un serveur `local` a démarré, upstream retiré sur
config invalide.
Accord par préfixe (lot AY, E13) : `test_simple_command_guard_against_real_bash`
(`tests/test_local_shell.py`) tire 1 500 commandes d'un alphabet d'opérateurs,
guillemets, `#`, échappements, substitutions et globs (graine fixe, un témoin sur trois
parmi les mots suivants), exécute par `bash --norc -c` celles que la garde accepte, avec
un `PATH` réduit à des programmes témoins qui se consignent (journaux hors du dossier
courant, que les globs verraient), et exige au plus un programme, le premier mot hors
affectations. La garde naïve (`shlex.split`) sur la même batterie doit en laisser
passer au moins dix. Rejoué sans chaque pièce de la garde (filtre brut entier, `$`,
backtick, saut de ligne, `commenters`, refus des opérateurs) : rouge chaque fois.
Relais MRTR (lot AY-2) : `tests/test_proxy_mrtr.py` sert `tests/elicit_fixture_server.py`
— upstream inprocess dont `write_note` exige une approbation (`Resolve` + `Elicit[T]`,
forme déballée), `write_note_branching` voit l'issue entière, `plain` sans élicitation ;
`RUNS` compte les corps exécutés, preuve qu'un rejeu refusé ou forgé n'a rien lancé —
par le vrai proxy sur un vrai uvicorn (port éphémère), clients du SDK en 2026-07-28
(`InputRequiredResult` puis rejeu, boucle automatique de `Client.call_tool`) et en legacy
(requête d'élicitation en cours d'appel). Rejeu aux arguments modifiés, vers un autre
outil, au state altéré ou forgé en JSON clair : `-32602`, `RUNS` vide. Rejoué sans
chacun des deux gestes : sans le `Context` transmis, 10 tests sur 11 échouent ; sans le
sceau du proxy, les 4 de liaison et de forge.
Les tests de docs monkeypatchent `mcp_docs.session.WORKDIR` (fixture `tmp_path`) pour
isoler le filesystem par test, exercent chaque format (fixtures PDF/xlsx/docx/pptx/zip
générées à la volée par les libs elles-mêmes) via `formats.py` directement, et vérifient
REF_UNKNOWN à travers le stack proxy réel (InProcessUpstream sur mcp_docs + build_proxy_server),
pas seulement l'appel direct à l'outil.
Les tests de mcp_web monkeypatchent `mcp_web.cache.WORKDIR` (fixture `tmp_path`, autouse)
pour la même raison ; `tests/test_web_structure.py` exerce `mcp_web.structure.extract_structure`
en isolation (pas de HTTP, pas de cache) sur des fragments HTML construits à la main.
`tests/test_web_pagemeta.py` couvre le `_meta` de `fetch_url` : les purs de `pagemeta.py`
en isolation, puis `fetch_url` de bout en bout derrière un opener patché qui **route par
URL** (`_Router`) — la page, sa favicon et `/favicon.ico` répondent chacune leur corps, et
les URL demandées sont comptées (sonde unique par origine, pas de requête pour une favicon
`data:`). Le cache de favicons vivant dans le processus, les deux fichiers de tests web le
vident en fixture autouse : sans quoi un test hériterait de la sonde ratée du précédent.
`fetch_url` rendant un `CallToolResult`, `test_web.py` passe par `_fetch_url`, qui en
extrait le bloc unique et vérifie au passage `isError` faux.

`tests/test_web_hardening.py` regroupe ce que la relecture de `mcp_web` (2026-10) a
corrigé : URL invalide et charset `idna` (messages, pas d'exception), sweep qui épargne les
fichiers étrangers, bombe gzip de 50 Mo décompressée sous un `max_bytes` de 1000 (une
`decompressobj` espionnée vérifie qu'aucune sortie ne dépasse `max_bytes` + marge), sonde
de favicon contre les formes d'IP et les redirections (le `ProbeRedirectHandler` se teste
par `http_error_302` direct, l'opener étant patché ailleurs), alias d'URL finale, filtre de
`canonical_url`, URL de résultats de recherche. Le seul vrai socket du fichier est un
serveur HTTP loopback éphémère qui répond 302 vers `ftp://` : l'environnement proxy est
neutralisé (`no_proxy=*`), sinon un proxy d'entreprise intercepterait même le loopback.

Le mock de réponse de `test_web.py` (`_make_mock_resp`) porte un `Content-Encoding`
optionnel, ce qui fait traverser `_decompress` (WEB9) au vrai chemin `fetch_url` /
`fetch_resource` — le stub est l'opener, pas `_fetch_bytes`. Deux pièges de fixture y
sont posés, parce qu'aucun des deux ne fait échouer un test naïf :

- une queue de remplissage **répétée** (`b"x" * 40000`) se gzippe en ~90 octets et ne
  franchit donc jamais `max_bytes` : le test de troncature mid-stream passerait sans avoir
  rien tronqué. D'où `os.urandom`, incompressible.
- les deux tests de troncature étaient **verts sur le code d'avant** (la décompression
  n'est pas ce qu'ils gardent) ; seuls les cinq tests de décompression y tombaient. Vérifié
  en neutralisant `_decompress` — un test de non-régression qui passe des deux côtés ne
  prouve rien. Depuis que le plafond porte sur le décompressé, le second (corps de 5000 octets décompressés sous un plafond de
  1000) attend au contraire la troncature annoncée : le plafond porte sur le décompressé.

### Portabilité Windows

La suite tourne aussi sous Windows (le proxy y tourne : poste de travail d'un
utilisateur) ; les 23 échecs du banc du 2026-12-11 étaient tous des tests non portables,
aucun du code. Ce qui les a rendus portables, à garder en écrivant un test :

- **Aucun script sans extension ni bash lancé par son nom.** `CreateProcess` ne cherche
  que `<nom>.exe` : un faux `git` en tête du PATH n'y est jamais lancé, et le vrai git
  répondait (`up_to_date` partout). D'où le faux git en Python et `route_git`.
- **Aucun `pgrep`, aucun `os.kill(pid, 0)`.** `tests/procs.py` : la fixture stdio écrit
  son PID dans le fichier que nomme `MIAOU_TEST_PIDFILE` (`record_pid`), `alive` passe
  par `OpenProcess`/`GetExitCodeProcess` sous Windows — le signal 0 y est
  `CTRL_C_EVENT`, pas une sonde —, `kill` par `TerminateProcess`. Le PID est écrit par
  le processus lui-même : l'interpréteur d'un venv Windows est un lanceur qui démarre le
  vrai en petit-enfant, le PID qu'en voit `Popen` n'est pas celui qui tient les tubes.
- **Modes de fichier.** `tests/secret_mode.py` (`assert_secret_mode`) : 0600 sous POSIX ;
  sous Windows, seulement des entrées d'ACL toutes héritées (`icacls`, drapeau `(I)`), le
  mode n'y réglant que l'attribut lecture seule. C'est un constat, pas une protection :
  voir `docs/auth.md`.
- **Liens.** Un lien symbolique exige le mode développeur sous Windows (WinError 1314
  sinon) ; le test du `.tmp` périmé de `migrate_local` est paramétré sur un lien
  symbolique ET un lien physique, que la même protection écarte et qu'aucun privilège ne
  conditionne.
- **Environnement insensible à la casse** : `delenv("HTTP_PROXY")` efface un `http_proxy`
  posé juste avant. Retirer d'abord, poser ensuite.
- **Ordre insensible à la casse** : `sorted()` sur des `WindowsPath` ignore la casse
  (`annexes/` avant `SKILL.md`). Le code trie sur les segments du chemin relatif
  (`_skill_files` de `mcp_base.py`), qui reproduisent l'ordre POSIX.
- **Copie privée de Git** (`tests/test_local_windows.py`) : chaque serveur à shell en
  prépare une (environ 400 Mo). La fixture de session `git_copy_dir` pose
  `MIAOU_LOCAL_GIT_COPY_DIR` sur un dossier commun à la session : une copie par
  session, pas par test ; `box` attend sa fin. Deux tests y lancent eux-mêmes un Git
  Bash Medium (`bash -c "read x"`) pour reproduire l'objet MSYS fermé au Low : la copie
  démarre quand même, et sans elle le refus dit la cause.

Banc pratiqué : un venv sur l'interpréteur réel (`python -m venv`, puis `uv pip install
--python venv\Scripts\python.exe`), piloté par SSH. **Une session SSH n'est pas une
session interactive** : `taskkill` y est refusé, même sur les processus du compte, et
`test_timeout_kills_the_whole_group` ne peut y passer — il se rejoue en session
interactive (`runas /user:<compte> "cmd /k <script>"`, sortie dans un fichier relu par
SSH). Une fois le mode développeur activé (pour le test du lien symbolique), la suite ne
démarre même plus en SSH : pytest crée des liens `…current` dans ses dossiers
temporaires, et la session SSH refuse de les traverser (WinError 448, point de montage
non approuvé), `--basetemp` compris. Le banc Windows est alors la session interactive
seule.

### `tests/live_call.py` — appel réel d'un outil

Script PEP 723 (dépendances : `mcp` 2.x, `truststore`), **pas un test pytest** : son nom ne commence
pas par `test_`, il n'est donc jamais collecté malgré sa place dans `tests/`. Il parle le
vrai transport streamable-http, comme MIAOU (`initialize`, `notifications/initialized`,
`tools/call`) — c'est le chemin que le stack in-process des tests unitaires ne couvre pas
(cf. mémoire « Vérifier le transport HTTP réel »). Le serveur visé doit déjà tourner.

```bash
uv run tests/live_call.py web__search '{"query": "blabla"}'           # proxy, port 8765
uv run tests/live_call.py --port 8768 search '{"query": "chat"}'      # serveur unitaire
uv run tests/live_call.py --list                                      # outils exposés
uv run tests/live_call.py --url http://host:8765/mcp echo '{"text": "hi"}'
uv run tests/live_call.py -H 'Authorization: Bearer xxx' --list   # header libre, répétable
uv run tests/live_call.py --modern --list                            # ère 2026-07-28, extensions affichées
uv run tests/live_call.py --method skills/list                       # requête JSON-RPC quelconque
uv run tests/live_call.py --modern --method resources/read --params '{"uri": "skill://bench/bench/SKILL.md"}'
```

`--modern` négocie la révision 2026-07-28 (`Client(mode="auto")`, qui sonde
`server/discover`) au lieu de la poignée de main `initialize` de MIAOU, et affiche la
révision retenue et les `extensions` publiées : c'est la seule ère où elles le sont. Sans
lui, le script parle comme MIAOU actuel (révision affichée aussi). `--method` envoie une
requête JSON-RPC quelconque (`skills/list`, `skills/get`, `resources/read`…) avec
`--params`, et affiche le résultat brut ; une erreur JSON-RPC sort avec son code et son
message, en code 1. `--list` affiche aussi le `_meta` de chaque outil qui en porte
(`miaou/requiresSkill`, `miaou/skillsFallback`).

`--port` défaut 8765 (le proxy), `--host` défaut `127.0.0.1`, `--url` prime sur les deux.
Arguments JSON optionnels. L'outil est vérifié contre `tools/list` avant l'appel (nom
inconnu → liste des disponibles, code 2). Rendu des trois familles de blocs : `text` brut,
`image`/`resource` binaire résumés (mime + taille base64, jamais le base64 lui-même),
`resource` texte avec son URI, plus `structuredContent` et `_meta` s'ils existent (c'est le
seul moyen de voir que le `_meta` d'un appel traverse le fil). Codes de sortie : 0
succès, 1 `isError` ou échec de connexion, 2 erreur d'usage. Les `ExceptionGroup` d'anyio
sont aplatis avant affichage (`_flatten`) — sans ça, un serveur injoignable ne produit que
« unhandled errors in a TaskGroup », sans la cause.

`-H/--header` (répétable, forme `'Nom: valeur'`) passe des headers HTTP libres à
client `httpx2` passé à `streamable_http_client` : `Authorization` pour viser un proxy en auth entrante sans dérouler
le parcours OAuth, mais aussi n'importe quel header applicatif d'un reverse proxy en amont.
La valeur n'est strippée qu'à gauche, un header sans `:` sort en code 2 avant toute connexion.

Le script appelle `enable_system_trust_store()` avant `asyncio.run`, comme
`MiaouMCPBase.main()` et `mcp_proxy.main()` — sans quoi viser une URL `https://` servie sous
AC d'entreprise interne échoue en `CERTIFICATE_VERIFY_FAILED` côté client alors même que les
serveurs, eux, joignent leurs upstreams : le banc d'essai diagnostiquerait un faux négatif.
Le helper y est **recopié** plutôt qu'importé de `servers/mcp_base.py` — c'est un client
autonome, et l'import tirerait le SDK serveur et starlette pour quatre lignes ; le prix est une
duplication à répercuter, comme dans `tests/live_auth_probe.py` qui porte la seconde
copie (cf. `docs/tls.md`).

### `tests/live_auth_probe.py` — ce qu'un upstream répond SANS jeton

Même statut que son voisin (PEP 723, non collecté), et une seule question : **cet upstream
refuse-t-il quelque chose, et par quel canal ?** Tout le parcours OAuth sortant repose sur un
401 porteur d'un `WWW-Authenticate` ; sans lui le SDK n'a aucun AS à découvrir et rien ne
démarre. Le script pose la question hors du proxy, sans le SDK, sans rien qui puisse masquer
la réponse : code HTTP et en-têtes d'authentification, requête par requête.

```bash
uv run tests/live_auth_probe.py https://jira.exemple/mcp
uv run tests/live_auth_probe.py https://jira.exemple/mcp --tool jira_list_projects --args '{"results": 1}'
uv run tests/live_auth_probe.py https://jira.exemple/mcp -H 'X-Tenant: acme'
```

Il déroule la vraie séquence — `initialize`, `notifications/initialized`, `tools/call` — en
rejouant le `Mcp-Session-Id` : une requête hors session est rejetée pour une raison qui n'a
rien à voir avec l'autorisation, et la mesure ne dirait rien (défaut de sa première version).
**Aucun jeton n'est envoyé, rien n'est écrit** : lançable sur un serveur de production.

Deux gardes sur le choix de l'outil appelé. `--tool` le désigne explicitement, ce qui vaut
mieux derrière un proxy qui agrège : le premier outil de `tools/list` peut venir d'un AUTRE
upstream, et le diagnostic porterait sur celui-là. À défaut, la découverte automatique écarte
tout nom évoquant une **écriture** (`_looks_mutating`, comparaison par segments après
découpage sur séparateurs et casse — `create_issue`, `createIssue`, `add-comment` sortent,
`list_updates` reste) : sonder une autorisation ne doit jamais créer un ticket. Si tous les
outils sont écartés, aucun appel n'est fait.

C'est ce script qui a établi le 401 sur `tools/call` d'un Jira d'entreprise (2026-09-07),
après **trois** correctifs posés sur des suppositions successives, tous publiés, aucun
efficace — chacun corrigeait un défaut réel sans toucher la cause. La leçon tient en une
ligne : sur un comportement distant qu'on ne peut pas reproduire, écrire le banc AVANT le
correctif.

### `tests/live_discovery_probe.py` — ce que la découverte OAuth du SDK 2.x conclurait

Même statut (PEP 723, non collecté, aucun jeton, aucune écriture), et une question tournée
vers la migration au SDK MCP 2.x : **ce que publie cet upstream fait-il échouer la découverte
OAuth durcie de la 2.x ?** Quatre durcissements dépendent de l'autre bout et ne se tranchent
pas en lisant du code : une PRM en 5xx/429 devient fatale, l'`issuer` des métadonnées d'AS
se compare à l'octet près, `offline_access` découvert entraîne `prompt=consent`, et le
paramètre `iss` de la redirection (RFC 9207) se compare à l'`issuer` des métadonnées
EFFECTIVES — y compris celui que l'override de config dérive de l'authorization endpoint.

```bash
uv run tests/live_discovery_probe.py https://jira.exemple/mcp
uv run tests/live_discovery_probe.py https://jira.exemple/mcp \
    --authorization-endpoint https://sso.exemple/realms/r/protocol/openid-connect/auth
uv run tests/live_discovery_probe.py https://jira.exemple/mcp --oidc https://sso.exemple/realms/r
```

La découverte est rejouée avec les fonctions du SDK lui-même (URL candidates, lecture des
réponses, `validate_metadata_issuer`), jamais recopiées, d'où une version **épinglée**
(`mcp==2.2.0`) : le script mesure la version visée. La seule recopie est la dérivation
d'`issuer` de `build_oauth_metadata_override`, une ligne, à répercuter si elle change.
Codes de sortie : 0 rien de bloquant, 1 au moins un risque, 2 upstream injoignable ou
erreur d'usage — un hôte injoignable ne conclut à aucun risque.

Éprouvé le 2026-10-02 contre le proxy (auth entrante) et `dev_auth_server.py` : il a relevé
que la PRM servie par le proxy en 1.x annonce `http://127.0.0.1:8787/` (slash final ajouté
par la normalisation pydantic de la 1.x) quand l'AS se déclare `http://127.0.0.1:8787` — un
couple qu'un client 2.x refuse.

