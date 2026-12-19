# Les serveurs

Détail par serveur : outils exposés, contrats, variables d'environnement, décisions
de conception. Le proxy a son propre document (`docs/proxy.md`) ; l'auth OAuth aussi
(`docs/auth.md`).

Tout lancement autonome commence par `mcp_base.utf8_console()` : en tête de
`MiaouMCPBase.main()`, et des `__main__` qui affichent avant lui (`mcp_local`,
`mcp_web`, `mcp_secret_demo`). Sans `PYTHONUTF8`, une sortie qui n'est pas une
console Windows (Git Bash, tube, fichier) est en cp1252 : les accents s'affichaient
`�` dans un terminal UTF-8, et un caractère hors cp1252 (`→`) levait. Sous Windows,
elle passe en UTF-8 (ce que `PYTHONUTF8=1` faisait) ; ailleurs, la locale reste et
le caractère sort échappé. Le canal stdio de MCP n'en dépend pas (le SDK écrit dans
`sys.stdout.buffer` par son propre enveloppeur UTF-8).


## Skills d'un serveur (`skills_dir`, extension Skills)

Tout serveur peut servir des skills (format Agent Skills, extension
`io.modelcontextprotocol/skills`) : `MiaouMCPBase(..., skills_dir=...)` installe
l'extension `Skills` de `servers/mcp_base.py`. Défaut `None` : aucune extension, rien ne
change sur le fil.

**Où vivent les skills.** Serveur mono-fichier (`servers/mcp_bench.py`) :
`servers/skills/<serveur>/`. Serveur en package (`servers/mcp_web/`…) :
`servers/mcp_<serveur>/skills/`, à côté de son code. Dans les deux cas, chaque
sous-dossier du `skills_dir` qui contient un `SKILL.md` est une skill, et le nom du
sous-dossier est son `name` ; ses autres fichiers sont des annexes, servies avec elle.
Servie en `skill://<name>/<fichier>`.

**Validé au démarrage**, la construction échouant avec un message qui nomme la skill et
la cause : frontmatter YAML en tête de `SKILL.md`, `name` égal au dossier et conforme à
Agent Skills (1-64 caractères, `a-z0-9-`, ni tiret en bord ni double tiret),
`description` non vide et d'au plus 1024 caractères, frontmatter représentable en JSON
(une date YAML non quotée est refusée : il faut la quoter), segments de chemin limités à
lettres, chiffres, `.`, `_`, `~`, `-`, bornes de la spec (512 fichiers, 16 Mio par
skill). Les fichiers dont un segment commence par un point (`.DS_Store`, `.git/`) sont
ignorés.

**Fraîcheur.** L'ensemble des fichiers est figé au démarrage (chacun est une ressource
enregistrée) ; leur contenu est relu à chaque `skills/list`, `skills/get` et
`resources/read`. Un fichier modifié est servi sans redémarrage ; un fichier AJOUTÉ ou
SUPPRIMÉ en demande un. Une skill devenue invalide sur disque est omise de `skills/list`
(une ligne au journal par cause, pas une par requête) et rend `-32603` sur `skills/get` —
c'est le sort d'une skill dont un fichier a été supprimé à chaud, même une annexe : la
relecture de l'ensemble figé échoue sur le fichier disparu (`SkillError` « illisible »), et
la skill entière disparaît du listage. Les fichiers de l'ensemble figé restent pourtant
« servis » (`Skills.served_uris`) : lire le fichier disparu rend `-32603` « indisponible »,
lire un autre fichier de la skill réussit. Un lien symbolique dont la cible résolue
(`Path.resolve()`) sort du dossier de la skill fait échouer le démarrage (`SkillError` qui
nomme le fichier : copier le fichier dans la skill ou retirer le lien) ; un lien qui reste
dans le dossier est servi. Serveur seul, `resources/list` (celui du SDK, qui liste les
ressources enregistrées) annonce pourtant toujours le fichier ; derrière le proxy, qui
dérive `resources/list` des entrées, la skill en disparaît aussi.

**Octets intacts.** `SkillFileResource` relit les octets bruts et rend du texte s'ils
sont de l'UTF-8 valide, un blob sinon. Le `FileResource` du SDK ne convient pas : il
retire le BOM (`utf-8-sig`) et ramène CRLF à LF, ce qui ferait diverger les octets servis
de l'empreinte publiée.

**Exiger une skill.** `self.finalize_tools(requires_skill="<skill>")` pose
`_meta["miaou/requiresSkill"]` (URI du `SKILL.md`) sur TOUS les outils ;
`requires_skill={"outil": "<skill>"}` sur ceux qu'il nomme. Skill non servie ou outil
inconnu : `ValueError` au démarrage. Une skill qu'aucun outil n'exige est facultative,
servie à l'identique.

**Importer la base par `from mcp_base import ...`, et sous aucun autre nom** — package
compris (`servers.mcp_base`, copie locale, import relatif bricolé). Un autre nom charge
une seconde copie du module, dont la classe `Skills` n'est pas celle que le proxy
reconnaît (`find_skills_extension` teste `isinstance`) : le serveur démarre, ses outils
exigent bien leur skill, `finalize_tools` ne lève rien, mais le proxy n'en voit aucune et
ne journalise que « skill exigée mais non servie ». Payé sur un package généré par un
autre modèle. Le démarrage d'un upstream inprocess le signale désormais par une ligne
« `Extension Skills de '<module>' ignorée` » qui nomme le module fautif.

**Dépendance.** Le frontmatter se lit avec PyYAML (`safe_load`, verbatim comme l'exige
la spec), importé paresseusement : seul un serveur qui sert des skills déclare `pyyaml`
dans son bloc PEP 723.

**Un serveur ne cite jamais l'URI de sa skill dans son texte libre** (instructions,
docstrings) : derrière le proxy elle reçoit le préfixe d'upstream. Le proxy la réécrit
dans des `instructions`, mais pas dans une docstring, et il génère déjà la ligne qui la
donne : l'écrire en plus la doublerait au mieux, la fausserait au pire. Le serveur la
nomme, en précisant qu'il s'agit d'une skill MCP lue par son URI (cf. `docs/proxy.md`).


## `servers/mcp_bench.py` — banc d'essai général (port 8766)

Sert à exercer les différents chemins de traitement des résultats dans MIAOU :

| Outil | Résultat | Chemin MIAOU exercé |
|---|---|---|
| `echo(text)` | bloc `text` | D9 : texte réinjecté au modèle |
| `add(a, b)` | bloc `text` | D9 |
| `sleep(seconds)` | bloc `text` | D9 — attente volontaire, simule un appel lent |
| `dns_lookup(hostname)` | bloc `text` | D9 — résolution via réseau local du serveur |
| `reverse_dns(ip)` | bloc `text` | D9 — PTR record |
| `get_image()` | bloc `image` (PNG) | D8.1 : binaire → IDB → `<img>` dans l'UI, descripteur statique au modèle |
| `get_json_resource()` | `EmbeddedResource` texte JSON | D8.2 : resource inline → IDB → chip `resource_stored`, texte brut + descripteur au modèle |

Les six outils autres que `sleep` ont un `asyncio.sleep(2)` intentionnel pour simuler
la latence réseau et vérifier que le patienteur animé et les acks MCP (`mcp_call`)
s'affichent correctement pendant le round-trip.

`dns_lookup` et `reverse_dns` rendent toute entrée irrésoluble en texte « Échec de
résolution… » et non en erreur nue : outre `OSError`, un label idna de plus de 63
caractères lève `UnicodeError` et un octet NUL dans `gethostbyaddr` un `TypeError`, que
le SDK 2.x rendrait en « Error executing tool » sans motif. `dns_lookup` refuse en outre
tout nom contenant un NUL sans le résoudre : certains OS résolvent le préfixe avant le
NUL, et le texte rendu citerait un nom qui n'est pas celui résolu.

`sleep(seconds)` sert le même objectif mais sur une durée **choisie par l'appelant**,
pour les cas que 2 secondes en dur n'atteignent pas (timeout client, patienteur sur une
attente longue). C'est ce qui lui vaut un plafond : la durée vient du modèle, et non
bornée elle immobiliserait la session (`sleep(86400)`). D'où `_SLEEP_CAP = 60.0` et un
clamp dans `[0, 60]` — silencieux, pas une erreur : hors plage, la valeur est ramenée
au plus proche. La valeur du cap est citée littéralement dans la description de l'outil
et dans celle de son paramètre, donc la changer demande de rééditer les deux.

Deux détails du clamp qui ne se devinent pas :

- **NaN est testé à part** (`seconds != seconds`), avant le clamp. `max(0, min(60, NaN))`
  renvoie NaN — NaN échoue toute comparaison, donc `max`/`min` le laissent passer — et
  `asyncio.sleep(NaN)` ne termine jamais : un vrai blocage, pas une lenteur simulée.
  `±inf`, lui, traverse le clamp correctement (60 et 0).
- **Le retour annonce la durée réellement attendue**, pas celle demandée, pour que le
  clamp soit observable côté client.

**Seul serveur du dépôt à publier des `instructions`** (consigne de portée serveur,
champ de l'`InitializeResult` — cf. `docs/proxy.md`), **et à servir une skill**
(extension Skills, `skills_dir` = `servers/skills/bench/`). Les instructions disent
la nature de banc d'essai et renvoient à la skill `bench`, PAR SON NOM : une URI y
serait fausse derrière le proxy, qui la préfixe du nom d'upstream (c'est le bloc
généré par le proxy qui la donne). Le renvoi dit « sa skill MCP `bench`, par son
URI » et non « sa skill `bench` » : un client qui a ses propres skills (MIAOU)
apprend au modèle à les lire par leur nom, et un nom nu l'envoyait chercher une
skill locale inexistante — observé, détour par `miaou__skills__read` ou abandon
de l'outil. La skill
(`servers/skills/bench/bench/SKILL.md`, servie en `skill://bench/SKILL.md`, avec
une annexe `dns.md` sur la lecture des résultats DNS, à lire avant d'en rapporter
un — « pour interpréter » laissait un modèle juger son résultat assez clair pour
s'en passer, et le rapporter sans dire d'où il était résolu) porte la
règle : signaler chaque usage d'un outil `bench` par la ligne
« *Banc d'essai bench — résultat **non contractuel**.* ». Tous les outils l'exigent
(`_meta["miaou/requiresSkill"]`, posé par `finalize_tools(requires_skill="bench")`).
Durable, et non un canari à retirer : la règle est vraie (résultat sans utilité en
production) et sert en même temps de témoin de bout en bout — le marqueur porte le
mot `bench`, donc sa présence dans une réponse atteste que la skill a été lue ET
rattachée au bon serveur.

Le texte se NOMME (« les outils `bench` ») au lieu de se désigner (« ce serveur ») :
agrégé par le proxy, il vit sous un titre de section parmi N, où un déictique n'a
plus d'antécédent stable. `bench` reste un segment littéral du nom d'outil en accès
direct comme derrière le double préfixe côté MIAOU (`miaou-proxy__bench__echo`). La
mention de l'effet réel (résolution DNS) évite par ailleurs qu'un modèle prudent
refuse `dns_lookup` en le croyant simulé.

Conséquence pour les tests : `mcp_bench` ne peut plus servir d'upstream muet. Les
tests qui vérifient « rien à agréger → rien à publier » montent sur un double
explicite, la garantie portant sur le proxy et non sur le silence d'un serveur.

## `servers/mcp_weather.py` — météo réelle (port 8767)

Un seul outil `get_weather(city, state?, country?, astronomy?, hourly?, extract?)` qui
interroge wttr.in et renvoie un `EmbeddedResource` JSON. Sert à tester un outil avec
données réelles et paramètres optionnels, ainsi que le chemin resource inline (D8.2) —
et, avec `extract`, le chemin resource binaire (D8.1) sur un contenu textuel.

Les trois booléens sont indépendants et valent `false` par défaut ; sans eux, le
comportement est celui d'avant leur ajout, à l'octet près.

- **`astronomy`** et **`hourly`** réintègrent chacun le bloc du même nom, que la
  réponse allégée retire de chaque jour. Ils sont séparés plutôt que réunis sous un
  seul `full` (première forme livrée, remplacée) parce que leurs coûts n'ont rien de
  comparable — mesuré sur Paris, en caractères de JSON : 1535 sans rien, 2045 avec
  `astronomy` seul (+510), 25221 avec `hourly` seul (+23686), 25731 avec les deux.
  `hourly` pèse donc ~46 fois plus qu'`astronomy` : sous un booléen unique, demander
  les heures de lever du soleil coûtait le découpage horaire des trois jours.
- **`extract`** bascule du canal `resource.text` (store_inline, JSON réinjecté au
  modèle) vers `resource.blob` (store_binary, matérialisation en `res_…` **hors
  contexte du modèle**), accompagné d'un `TextContent` descripteur — même patron que
  `fetch_resource` de `mcp_web`, cf. le tableau des trois actions dans
  `docs/miaou-contract.md`. Le JSON est encodé en base64 bien qu'il soit du texte :
  c'est précisément ce qui le route en `store_binary`. Le descripteur nomme les blocs
  effectivement inclus (« allégée », « avec astronomy », « avec astronomy et hourly ») :
  c'est la seule chose que le modèle reçoit, il n'a aucun autre moyen de vérifier qu'il
  a obtenu le niveau de détail demandé.

Le nom de la ressource est `weather-<lieu slugifié>-<yyyymmdd>.json`. Le slug passe le
lieu en ASCII minuscule à tirets (`Saint-Étienne,France` → `saint-etienne-france`) —
sans ça accents, espaces et virgule se retrouveraient dans un nom de fichier côté
client. Il est tronqué à 60 caractères, et un lieu sans aucun caractère ASCII (`日本`,
`Москва`) prend `lieu-<8 hex>` (condensé SHA-256 du lieu) : un simple `lieu` donnerait le
même nom à deux villes le même jour. Le lieu est encodé en pourcentage (seule la virgule
reste lisible) dans l'URL wttr.in comme dans l'URI de la ressource non-extract, et un
`city` vide ou blanc est refusé (`ToolError`) : wttr.in répondrait pour le lieu déduit de
l'IP du serveur, présenté comme une météo demandée. La date est celle du premier jour du bulletin (`weather[0].date`) quand elle
est au format attendu, sinon la date locale du serveur : un nom de ressource ne doit
pas dépendre de la bonne volonté du champ renvoyé par wttr.in.

Le format `j1` de wttr.in ne renvoie pas que l'instantané : `current_condition` plus
un tableau `weather` de trois entrées (le jour même et les deux suivants). La docstring
de l'outil le dit explicitement — sans ça, un modèle à qui on demande les prochains
jours conclut que l'outil ne sait faire que la météo actuelle et renonce (constaté en
usage). Elle précise aussi que le retrait de `hourly` supprime le découpage horaire,
pas les prévisions : ce qui reste par jour, ce sont les min/max et moyennes.

## `servers/mcp_web/` — téléchargement d'URL (port 8768)

Package (pas un fichier plat, même seuil que `mcp_docs` : plusieurs responsabilités
distinctes — serveur, cache disque, extraction de structure) :

```
servers/mcp_web/
├── __init__.py    # serveur MCP (MCPServer) + définition des outils (fetch_url/fetch_read/fetch_list/fetch_resource)
├── __main__.py    # point d'entrée `python -m mcp_web` / `uv run servers/mcp_web`
├── cache.py        # cache disque par checksum d'URL (texte, HTML brut, structure JSON, alias d'URL finale)
├── pagemeta.py     # `_meta` de fetch_url : en-tête de page, favicon validée, cache par origine, filtre de `canonical_url`
├── netguard.py     # openers http(s) seulement ; la sonde de favicon refuse IP/localhost à chaque saut
├── structure.py    # extraction stdlib (html.parser) des headings/liens, sans dépendance tierce
└── search/         # recherche multi-moteurs (search, image_search) — section « Recherche » plus bas
    ├── __init__.py # config `search`, build_chain, SearchChain (repli, pauses, budget)
    ├── common.py   # EngineFailure, http_read, clean_snippet, is_result_url, resolve_api_key, constantes de pause
    ├── brave.py    # Brave Search (clef ; web et images)
    ├── ollama.py   # recherche web d'Ollama (clef ; web)
    └── ddg.py      # DuckDuckGo HTML (sans clef ; web), espacement et défi anti-bot, ENGINE unique
```

Quatre outils de téléchargement, plus deux de recherche décrits dans la section
« Recherche » ci-dessous. `"fetch": false` dans le bloc `config` de l'entrée retire
les quatre `fetch_*` d'un coup (`WebConfigError` si la valeur n'est pas un booléen) :
la description de `search` cesse alors de renvoyer vers `fetch_url`, et la ligne de
démarrage le signale. `fetch_url(url, max_bytes=5242880)` branch sur le `Content-Type` :

| Content-Type | Traitement | Résultat |
|---|---|---|
| `text/html` | html2text (script/style supprimés) | `TextResourceContents` `text/plain` |
| `text/*` | texte brut | `TextResourceContents` avec le vrai mime |
| tout le reste | base64 | `BlobResourceContents` |

Taille *utile* bornée à `max_bytes` (défaut 5 Mo), **décompression comprise** (ci-dessous),
troncature notée dans le texte. Erreurs réseau retournées comme chaînes (pas de stack
trace) ; une URL qu'`urlsplit` refuse (`http://[::1`) rend « URL invalide », et un charset
annoncé par le serveur que Python ne sait pas lire comme un charset (`idna`, `punycode` :
`UnicodeError`, pas `LookupError`) retombe sur UTF-8 (`_decode`). Une `HTTPError` est
**fermée** avant d'être convertie (`_guarded_fetch`) : elle EST la réponse, socket
comprise, qui restait sinon ouverte jusqu'au GC — cyclique le plus souvent, l'exception
ayant traversé `to_thread`. Les tests la fermaient eux-mêmes, ce qui masquait le défaut.

**Décompression du corps selon `Content-Encoding` (`_decompress`, WEB9).** On ne
sollicite **aucun** encodage — urllib n'envoie pas d'`Accept-Encoding` et on n'en ajoute
pas — mais un serveur peut gzipper sans qu'on l'ait demandé : `python.org` le fait sur
`/downloads/release/` (mesuré le 2026-09-22), là où `docs.python.org`, `example.com` ou
Wikipédia servent du clair. Sans décompression le corps gzip partait tel quel en
`decode(errors="replace")`, et le modèle recevait un texte de remplacement qu'il lisait
comme étant la page — un défaut **silencieux**, sans erreur nulle part, que rien ne
distingue d'une page réellement illisible. `gzip`/`x-gzip` et `deflate` (avec le fallback
deflate brut, sans en-tête zlib, que tolèrent les navigateurs) sont traités ; un encodage
non géré (`br`, `zstd`) rend le corps **inchangé**, soit ce qui partait avant — un cas non
couvert ne doit pas faire échouer un fetch qui aboutissait. `zlib` est stdlib : rien à
ajouter à `requirements.txt` ni à `[project.dependencies]`.

**Le plafond porte sur ce qu'on rend, décompression comprise.** Le serveur
impose lui-même son encodage : un gzip de quelques Mo se décompresse en gigaoctets (mesuré :
200 Mo de zéros = 194 Ko compressés, ratio ~1000:1, soit ~5 Go pour le plafond de 5 Mo). Le
paramètre `max_bytes` de `fetch_url` et de `fetch_resource` compte donc les **octets utiles
reçus**, après décompression. `_decompress` vide le flux par morceaux bornés
(`decompressobj.decompress(données, max_length)`, `_inflate`) et ne tient jamais plus de
`max_bytes + 1` octets décompressés ; la lecture du flux compressé est elle-même bornée à
`max_bytes + _INFLATE_SLACK` (1 Ko : un gzip d'un contenu peu compressible dépasse un peu sa
taille). La troncature est annoncée exactement comme pour un corps non compressé (« [Tronqué
à N octets] » pour `fetch_url`, « Tronqué à N octets. » dans le descripteur de
`fetch_resource`), qu'elle vienne du plafond décompressé ou d'un flux compressé coupé. Un
contenu d'exactement `max_bytes` octets n'est pas tronqué.

Deux autres points tiennent à la nature du flux :

- La troncature se décide dans `_fetch_bytes`, sur ce que le corps contient réellement, et
  **jamais en aval** : `_guarded_fetch` relaie le flag au lieu de le calculer.
- Un flux gzip coupé au milieu ne se décompresse pas intégralement, d'où
  `zlib.decompressobj()` (qui rend ce qu'il a pu lire) plutôt que `gzip.decompress()` (qui
  lèverait sur la fin absente) : une page tronquée reste lisible jusqu'à sa coupure.

**Redirections : http/https seulement.** `urllib.request.build_opener` embarque FTP,
fichier et `data:`, et son gestionnaire de redirection suit `ftp://` : une page http qui
redirigeait vers `ftp://hôte-interne/…` faisait ouvrir une connexion FTP depuis le serveur
(mesuré sur un serveur loopback). `netguard.web_opener()` — `ProxyHandler()` sans argument
comme `make_opener`, donc `no_proxy` respecté, mais ni FTP ni fichier ni data — et son
`SchemeRedirectHandler` refusent toute redirection hors http/https (« redirection vers un
schéma non autorisé »). **L'adresse, elle, n'est pas restreinte** : joindre `127.0.0.1` ou un
nom d'intranet sur ordre du modèle est un usage légitime d'un banc d'essai.

`max_bytes` ne dit donc rien de ce qui atteint le modèle côté texte : c'est
`MIAOU_WEB_READ_CAP` qui plafonne la sortie (paragraphe suivant), et `fetch_read` qui
pagine au-delà.

Le texte produit (HTML converti ou `text/*`) est en plus plafonné en sortie à
`MIAOU_WEB_READ_CAP` caractères (défaut 20000, cf. `servers/mcp_web/cache.py`) — une page
HTML de plusieurs Mo convertie par html2text peut sinon saturer la fenêtre de contexte de
l'appelant malgré `max_bytes`. Le texte complet (et le HTML brut, si `text/html`) est écrit
sur disque (`servers/mcp_web/cache.py`), clé = SHA256 de l'URL demandée — pas de session_id ni de
contrat REF_UNKNOWN comme mcp_docs : ce cache est indépendant de toute conversation MIAOU,
une URL déjà récupérée reste paginable même depuis un autre client. Sweep TTL opportuniste
(`MIAOU_WEB_CACHE_TTL_H`, défaut 24h), même pattern que le TTL de session de `mcp_docs`.
Le sweep (`sweep_expired`) ne supprime **que** les noms que le module écrit —
`<sha256 en 64 hexa>.(txt|html|json|alias)` — jamais un autre fichier : `MIAOU_WEB_WORKDIR`
est libre et peut pointer un dossier qui n'est pas le nôtre (mesuré : un `notes.txt`
de 25 h y disparaissait au premier outil).

**Alias d'URL finale.** MIAOU cite `canonical_url`, l'URL finale après
redirections ; le modèle peut rappeler `fetch_read(<finale>)`, alors que le cache est rangé
sous l'URL demandée. `fetch_url` pose donc, sous la clé de l'URL finale, un petit fichier
`<hash>.alias` qui contient l'URL demandée (`store_alias`), et `fetch_read`/`fetch_list`
passent par `resolve` : une entrée propre de l'URL l'emporte sur son alias, sinon la cible
de l'alias est lue (et l'alias rafraîchi comme les trois autres fichiers). Reproduit avant
correctif : `CacheMiss` sur l'URL finale. Limites assumées : un alias est écrasé par le
fetch suivant qui aboutit à la même URL finale par un autre chemin (le dernier gagne) ; si
l'URL demandée est re-fetchée et mène ailleurs, l'alias ancien désigne alors son nouveau
contenu ; un alias dont la cible a expiré ou a été purgée (re-fetch binaire) ne résout plus.
Pas de plafond de volume du cache (reporté : borné par le TTL).

`fetch_read(url, char_start=0, char_end=None)` relit le texte déjà mis en cache sans
retélécharger, pour paginer au-delà du cap (offset caractère uniquement, pas de mode ligne —
une page web n'a pas la structure en unités logiques d'un document). Chaque appel reste
plafonné à `MIAOU_WEB_READ_CAP` caractères : `char_end` ne lève pas ce cap, il déplace juste
la fenêtre (un `char_end` très éloigné de `char_start` est silencieusement ramené au cap) —
sinon un seul appel `fetch_read` sur le reliquat d'une page volumineuse recrée exactement le
problème de saturation de contexte que le cap sur `fetch_url` visait à éliminer. Erreur claire
si l'URL n'a jamais été passée à `fetch_url`, ou si le cache a expiré. Le contenu binaire
(image, etc.) n'est pas concerné par ce cache : déjà borné par `max_bytes`, ce n'est pas lui
qui sature le contexte du modèle.

**`_meta` du résultat de `fetch_url` : ce que le client affiche, hors modèle (lot AI).**
`fetch_url` rend un `CallToolResult` complet — seule forme par laquelle MCPServer laisse un
outil poser le `_meta` de son résultat — et y range, sous la clé `miaou/web`
(`pagemeta.META_KEY`), ce qu'il faut à MIAOU pour afficher la source d'une citation :

| Champ | Source | Présent |
|---|---|---|
| `title` | `<title>` de l'en-tête, sinon `og:title` | HTML |
| `site_name` | `og:site_name` | HTML |
| `canonical_url` | URL finale après les redirections suivies par urllib (`geturl()`), http(s) seulement, **omise si le client la rejetterait** (voir ci-dessous) | tout succès |
| `favicon` | data-URL base64, type reconnu aux octets | HTML, si trouvée et sous le plafond |

Tous facultatifs, clé absente plutôt que vide ; aucun `_meta` sur un résultat d'erreur.
Rien de tout cela n'entre dans `content` : le modèle cite une URL et n'a pas besoin du
titre, et les octets d'une favicon y seraient payés à chaque tour. Préfixe `miaou/` pour
la même raison que `miaou/unauthorized_upstreams` côté proxy (`_meta` est un espace
partagé). `canonical_url` n'est PAS le `<link rel="canonical">` de la page : c'est l'adresse
réellement atteinte, ce qui répond à « où ai-je lu ça ? » sans croire la page sur parole
(ni `<link rel=canonical>` ni `og:url` ne sont lus : verrouillé par
`test_canonical_url_is_the_final_url_never_the_pages_own_claim`).

**Grammaire client de `canonical_url`.** MIAOU garde la clef si elle fait au plus 2048
unités UTF-16 et vérifie `/^https?:\/\/[^\s]+$/i` (`webMetaFromResult`, `src/js/utils.js`),
et ne pose la note `[web_ref:URL]` que si l'URL tient dans
`/\[web_ref:(https?:\/\/[^\s\]]+)\]/` (`WEB_REF_MARKER_RE`) : ni blanc ni `]`. Le serveur
applique la même règle (`client_accepts_canonical_url`, `pagemeta.py`) : au-delà de 2048
unités UTF-16, ou avec un caractère <= 0x20, un blanc Unicode (`\s` de JS : NBSP, U+2028,
U+FEFF…) ou `]`, `canonical_url` est **omis** du `_meta` (les autres champs restent). Le
client retombe alors sur l'URL demandée pour sa note de source, comme il le faisait en
écartant la clef.

L'en-tête est lu par `html.parser` (stdlib) sur le HTML coupé à `</head>` ou au premier
`<body>` (et à 256 Ko) : un `<title>` de `<svg>` dans le corps n'est jamais pris pour celui
de la page. Textes aplatis et bornés à 300 caractères.

La favicon est cherchée dans cet ordre : les `<link rel~="icon">` de la page (résolus
contre l'URL **finale** ; `apple-touch-icon` écarté, 180 px et presque toujours hors
plafond ; SVG écarté par type ou extension ; `data:` base64 accepté sans requête), puis
`/favicon.ico` de l'hôte final — trois tentatives au plus, timeout de 3 s chacune. Son
type est décidé **aux octets** (PNG, ICO, GIF, JPEG, WebP) et jamais au `Content-Type` : un
serveur sert volontiers une page d'erreur HTML en 200 sur `/favicon.ico`. SVG refusé en
toute circonstance (il porte du script). Plafond : data-URL de 16 384 caractères
(`FAVICON_MAX_CHARS`) ; au-delà, absente. Le téléchargement, lui, est borné plus large
(`FAVICON_DOWNLOAD_MAX`, 64 Ko) : un ICO multi-résolution dépasse souvent le plafond
AVANT réduction.

**La sonde refuse les adresses internes.** Un `<link rel=icon>` d'une page non
fiable déclenchait un GET vers `http://127.0.0.1:…/admin`, `169.254.169.254` ou le proxy
lui-même, à l'insu du modèle (mesuré : les trois URL étaient demandées). La sonde
(`_probe_bytes`, opener `netguard.favicon_opener()`) refuse donc toute URL dont l'hôte est
une **adresse IP** — toute forme que la pile réseau lit comme telle, pas seulement celles
d'`ipaddress` : `127.1`, `2130706433`, `0x7f.0.0.1`, `017700000001` (formes `inet_aton`),
IPv6 entre crochets dont `[::ffff:127.0.0.1]`, chiffres pleine chasse et points
idéographiques que l'IDNA ramène à de l'ASCII — ainsi que `localhost` et `*.localhost`
(RFC 6761), casse et point final ignorés. Le test est syntaxique et ne dépend pas de la libc
(`is_forbidden_probe_host` : étiquettes toutes numériques, plus `socket.inet_aton` en
renfort) ; aucun `getaddrinfo`, parce qu'en entreprise les noms Internet ne se résolvent pas
forcément. La règle s'applique à l'URL candidate ET à **chaque saut de redirection**
(`ProbeRedirectHandler`). Conséquence : une page servie par une adresse IP (banc local) n'a
jamais de favicon. **Trou résiduel ACCEPTÉ** : un *nom* qui résout vers une adresse interne
(nom d'intranet, `*.nip.io`…) passe. `fetch_url` lui-même n'est pas restreint.

**Réduction d'un ICO (`shrink_ico`).** Un ICO porte souvent plusieurs images (16, 32,
48 px…) : on n'en garde qu'une, la plus petite d'au moins `FAVICON_TARGET_PX` (32 px, soit
16 px CSS en densité 2 — Retina, 4K à 200 %), à côté égal la plus profonde ; faute d'image
assez grande, la plus grande en dessous ; et si la retenue ne tient pas au plafond, la
suivante dans cet ordre. Une image PNG embarquée sort en `image/png` telle quelle ; une
image BMP est ré-emballée dans un ICO d'une seule entrée, octets de l'image inchangés
(seul l'offset du répertoire change). Répertoire incohérent (entrée hors du fichier, zéro
entrée) : favicon absente. Un PNG seul n'est jamais redimensionné (il faudrait une
bibliothèque d'image) : il passe s'il tient au plafond.

Mesuré le 2026-09-26 sur le vrai transport : docs.python.org (lien SVG écarté, puis
`favicon.ico` de 15 Ko à trois images) → ICO 32 px, 5 741 caractères ; Wikipédia → ICO
32 px, 1 049 ; GitHub, Le Monde, BBC → PNG 32 px, sous 1 300 ; Hacker News → PNG 256 px
non réduit, 10 030. Toute erreur rend une favicon absente, jamais un `fetch_url` en échec.

La sonde tourne **pendant** la conversion html2text (`asyncio.gather`), et son résultat est
gardé en mémoire **par origine** (`favicon_cache`, 256 origines, durée de vie
`MIAOU_WEB_CACHE_TTL_H`), échec compris : lire dix pages d'un site ne sonde qu'une fois, et
un site sans favicon valide ne coûte pas trois requêtes à chaque page. Un échec
**transitoire** (timeout, erreur réseau, 5xx, 408, 429 sur un candidat, `probe_favicon`) n'est
gardé que `FAVICON_FAILURE_TTL_S` (5 min) : il ne fige pas « pas de favicon » pour 24 h ; un
échec définitif (404, corps qui n'est pas une image, trop gros, hôte refusé) garde la durée
entière. Un `href` d'icône que `urljoin` refuse (`http://[::1`) écarte ce seul candidat.

Effet de bord du retour `CallToolResult` : `fetch_url` ne publie plus d'`outputSchema`, et
son résultat plus de `structuredContent` — lequel recopiait le contenu entier sur le fil,
sans lecteur (le proxy ne publie pas l'`outputSchema` de ses upstreams, MIAOU ne lit que
`content`). Un texte d'erreur reste un résultat ordinaire (`isError` faux), comme avant.

`fetch_list(url, entry_start=0, entry_end=None)` extrait la structure de navigation (headings
h1-h6 et liens `<a href>`, dans l'ordre d'apparition, un lien sans texte ou un heading vide
étant ignoré) du HTML brut déjà mis en cache par `fetch_url` — sans retélécharger, et sans
dépendance de parsing tierce (`servers/mcp_web/structure.py`, stdlib `html.parser`). La
structure extraite est elle-même mise en cache (JSON) au premier appel, pour ne pas reparser
le HTML à chaque page. Pagination par **index d'entrée** (`entry_start`/`entry_end`, 0-indexé,
exclusif sur `entry_end`) plutôt que par ligne de texte ou par caractère : chaque heading ou
lien est une unité atomique numérotée, une pagination par ligne serait ambiguë sur du texte
rendu. Chaque appel reste plafonné à `MIAOU_WEB_LIST_CAP` entrées (défaut 100) — même logique
que le cap de `fetch_read` : `entry_end` ne lève pas le cap, il déplace la fenêtre. N'a de sens
que pour une URL dont `fetch_url` a renvoyé du HTML (`text/html`) ; erreur claire sinon, ou si
l'URL n'a jamais été récupérée, ou si le cache a expiré.

`fetch_resource(url, max_bytes=5242880)` transfère les **octets bruts** d'une URL au
**client** (pour matérialisation en ressource `res_…` côté MIAOU) sans jamais les faire
transiter par le contexte du modèle. À l'inverse de `fetch_url` (qui met le texte rendu en
contexte, paginé), `fetch_resource` renvoie une liste de deux blocs : un bloc `text`
descripteur factuel (mime détecté, taille en octets, URL d'origine, note de troncature) —
seul élément réinjecté au modèle — et un `EmbeddedResource`/`BlobResourceContents` portant
les octets en base64. Côté MIAOU, `extractResultParts` route un bloc `resource.blob` en
`store_binary` (→ IDB → `res_…`, hors contexte) et un bloc `text` en passthrough (→ modèle) :
c'est le canal existant, réutilisé tel quel, pas un nouveau canal. Le contenu est **toujours**
encodé en binaire (`.blob`), même pour du texte ou du JSON — pour rester exploitable côté
client (réinjection vers `docs__*` via `content_b64`, ou `js__eval`) plutôt que lu inline.
Fetch autonome : ne requiert pas de `fetch_url` préalable, et ne lit ni n'écrit le cache
`mcp_web` (qui ne contient que du texte rendu, pas les octets bruts) — chaque appel
re-télécharge. Borné à `max_bytes` octets utiles, décompression comprise (défaut 5 Mo,
`MIAOU_WEB_RESOURCE_MAX_BYTES`), troncature notée dans le descripteur. Erreurs réseau et schéma non http/https retournés comme
chaînes (un seul bloc `text`), pas de stack trace. Le descripteur ne contient ni timestamp ni
id (stabilité KV-cache) ; l'id `res_…` est généré par le client, pas par le serveur. Le
paramètre transverse `miaou_intent` (breadcrumb rédigé par le modèle) n'est **pas** déclaré :
MIAOU le strippe des arguments avant l'envoi sur le wire, aucun serveur MCP ne le reçoit.

Variables d'environnement (toutes optionnelles, défauts constants) :

| Variable | Défaut | Rôle |
|---|---|---|
| `MIAOU_WEB_WORKDIR` | `./miaou-web` (relatif au répertoire de travail) | Racine du cache par checksum d'URL |
| `MIAOU_WEB_CACHE_TTL_H` | `24` | TTL avant sweep d'une entrée de cache inactive |
| `MIAOU_WEB_READ_CAP` | `20000` | Cap de caractères en sortie de `fetch_url`/`fetch_read` |
| `MIAOU_WEB_LIST_CAP` | `100` | Cap du nombre d'entrées en sortie de `fetch_list` |
| `MIAOU_WEB_RESOURCE_MAX_BYTES` | `5242880` (5 Mo) | Plafond de téléchargement de `fetch_resource` (octets transférés au client) |
| `BRAVE_API_KEY` | — | Clef du moteur `brave`, si le bloc `config` n'en donne pas |
| `OLLAMA_API_KEY` | — | Clef du moteur `ollama`, si le bloc `config` n'en donne pas |

### Recherche (`search`, `image_search`)

Ces deux outils ont remplacé les serveurs `mcp_ddg` et `mcp_brave` (supprimés le
2026-10-17). Un seul outil par
type de recherche, qui choisit lui-même son moteur : `search` essaie les moteurs dans
l'ordre configuré et s'arrête au premier qui **répond**. `image_search` fait de même
parmi les moteurs qui savent chercher des images (aujourd'hui Brave seul).

**Config.** Bloc `config` de l'entrée `web` de `config.jsonc`, clé `search` :
`order` (défaut `["brave", "ollama", "ddg"]`), et un bloc par moteur à clef
(`brave.api_key`, `ollama.api_key`, sinon `BRAVE_API_KEY` / `OLLAMA_API_KEY`). Le
bloc prime sur l'environnement parce que `os.environ` est partagé par tout le
processus : plusieurs entrées `web` peuvent porter des clefs différentes (`build(config)`, une instance par
entrée). Règles de `build_chain` :

- un moteur absent de `order` est désactivé ; `order: []` ou `"search": false`
  coupe la recherche (`"search": true` vaut l'absence de la clé) ;
- un moteur à clef sans clef est écarté, avec une ligne au démarrage ;
- si `order` cite des moteurs et qu'**aucun** n'est utilisable, la construction
  lève `SearchConfigError` (pas d'outil sans config fonctionnelle). Le proxy écarte alors
  l'upstream entier, outils `fetch_*` compris, avec la cause sur sa ligne
  « unavailable » ;
- un nom inconnu ou répété lève aussi `SearchConfigError` : une faute de frappe qui
  désactiverait un moteur en silence serait pire.

`build()` journalise (`server_log`) la chaîne active et les moteurs écartés
(`miaou-web : recherche via brave → ddg ; images via brave; ollama écarté (…)`), de
même que le lancement standalone. Le singleton du module, construit sans config,
lit l'ordre par défaut et les clefs de l'environnement ; il ne peut pas lever, `ddg`
n'ayant pas de clef. Recherche coupée, la ligne dit « recherche désactivée ».

`"fetch": false` et recherche coupée ensemble lèvent `WebConfigError` : une entrée
active sans aucun outil est une config à corriger, que le proxy signale sur la
ligne « unavailable » au démarrage — à la différence de `"disabled": true`, qui
coupe l'entrée exprès et en silence.

**Listage figé à la construction.** `search` n'est enregistré que si la chaîne a un
moteur web, `image_search` que si l'un sait chercher des images. C'est décidé sur la
config, jamais sur les pannes du moment : la liste d'outils ne bouge pas en cours de
session (`ToolCatalogCache` du proxy). Un moteur en panne laisse son outil listé, qui
rend l'échec. La description de `search` cite l'ordre actif, et l'espacement DDG
seulement si `ddg` est dans la chaîne.

**Repli.** Un résultat vide est une réponse et arrête la chaîne. Replier dessus ferait
finir sur DDG chaque requête sans résultat, alors que c'est le moteur à ménager. Un
échec (`EngineFailure`) fait passer au suivant. Le résultat est un
`TextResourceContents` `application/json`, URI `miaou://web-search/{query}` ou
`miaou://web-image_search/{query}` :

```json
{"engine": "ollama", "results": [{"title": "…", "url": "…", "snippet": "…"}],
 "fallback": [{"engine": "brave", "reason": "quota dépassé (HTTP 429)"}]}
```

`fallback` n'apparaît que si un moteur a été écarté pendant l'appel ; il dit pourquoi,
pour le modèle comme pour l'humain qui lit la trace. Si aucun moteur n'a répondu, un
texte énumère chacun et sa raison.

Le moteur qui a répondu est aussi posé pour le **client**, hors contenu :
`_meta["miaou/search"] = {"engine": "<nom>"}` (`SEARCH_META_KEY`). MIAOU peut ainsi
l'afficher sans deviner, depuis le JSON, quel résultat vient d'une recherche. La clé
est distincte de `miaou/web`, que MIAOU lit comme l'en-tête de page de `fetch_url` :
ses champs y sont tous facultatifs, donc un `{engine}` passerait pour une source
vide. Pas de `_meta` quand aucun moteur n'a répondu. Comme pour `fetch_url`, d'où
`_tool_result(..., meta_key=)` partagé, le `_meta` impose de rendre un
`CallToolResult` : pas d'`outputSchema` ni de `structuredContent`. Les résultats image ont la forme de l'ancien
`brave_image_search` (`title, page_url, image_url, thumbnail_url, source`).

**Normalisation.** Les trois moteurs rendent `{title, url, snippet}`.
`clean_snippet` retire les balises (Brave surligne en `<strong>`), décode les
entités, et coupe à `SNIPPET_MAX_CHARS` (400) avec « … ». C'est surtout pour Ollama,
dont `content` est du contenu de page (« des milliers de tokens » selon sa doc). Sans
cette coupe, le coût en tokens d'un appel dépendrait du moteur qui a répondu.
`max_results` est ramené dans [1, `MAX_RESULTS`] = [1, 10] pour tous les moteurs
(l'API Ollama plafonne d'ailleurs à 10). Les URL de résultat passent par
`common.is_result_url` : chaîne non vide, schéma absent ou http/https — un
`javascript:`, `data:` ou `file:`, un entier ou un objet sont écartés (pour les images,
`image_url` invalide écarte le résultat, `page_url`/`thumbnail_url` invalides deviennent
`""`). Un lien SANS schéma passe volontairement : les liens de redirection de DuckDuckGo
ont la forme `//duckduckgo.com/l/?uddg=…` (de mémoire, non remesuré faute d'appel réseau
autorisé) et un filtre « http(s) seulement » viderait ce moteur.

**Pauses d'un appel à l'autre.** Selon sa cause, un échec met le moteur en pause
(`down_until`, `down_reason`). Pendant la pause, le moteur est sauté sans requête et
apparaît dans `fallback` avec le temps restant :

| Cause | Pause | Constante |
|---|---|---|
| Clef refusée | jusqu'au redémarrage | `KEY_REJECTED_COOLDOWN_S` (`inf`) |
| HTTP 429 | 10 min | `QUOTA_COOLDOWN_S` |
| Réseau, timeout, 5xx, autre 4xx, JSON illisible | 1 min | `TRANSIENT_COOLDOWN_S` |
| Défi anti-bot DDG | 2 h 30 | `ddg.ANOMALY_COOLDOWN_S` |
| Refus d'espacement DDG | aucune | — |

Seule la pause DDG est calibrée sur une mesure (le blocage du 2026-10-05). Les autres
sont choisies à l'aveugle, aucun quota n'ayant été mesuré.

« Clef refusée » se décide par moteur (`key_rejected` passé à `http_read`), sur des
réponses mesurées le 2026-10-05. **Ollama** répond 401, que la clef soit fausse ou
absente. **Brave** répond **422**, pas 401, avec
`{"error": {"code": "SUBSCRIPTION_TOKEN_INVALID", "meta": {"component":
"authentication"}}}`. Comme Brave sert aussi le 422 pour des paramètres invalides,
seul le composant `authentication` désigne la clef. Le corps de l'erreur est lu (au
plus 4 Ko) avant la fermeture de la `HTTPError`.

**Budget de temps.** Un appel `search` dispose de `SEARCH_BUDGET_S` (25 s) pour toute
la chaîne : il faut rester sous les 30 s de timeout MIAOU→MCP suggérés par défaut. Or
Brave et Ollama en timeout (10 s chacun), plus l'attente puis la requête DDG,
dépasseraient ce délai. Chaque moteur reçoit donc le temps restant, son timeout est
raboté d'autant (`min(ENGINE_TIMEOUT_S, restant)`), et en dessous de 2 s il n'est
même pas tenté. Le timeout urllib porte sur chaque opération socket : c'est une
marge, pas une garantie.

**Moteur DDG.** POST sur l'endpoint HTML de DuckDuckGo (`html.duckduckgo.com/html/`),
parsing stdlib (classes `result__a` / `result__snippet`) : fragile si DDG change son
markup. L'autre mode de panne, plus fréquent : DDG remplace les résultats par un défi
anti-bot (HTTP 202, captcha « select the ducks », formulaire vers `anomaly.js?cc=botnet`)
dès qu'une IP sortante enchaîne quelques requêtes — mesuré le 2026-10-05, curl compris,
après une poignée d'appels en quelques minutes. Le blocage a duré 2 h 15 à 2 h 30 (sonde
d'une requête par quart d'heure, qui ne l'a ni prolongé ni relancé une fois levé) ; seuil
et durée pour une autre IP inconnus. Sans garde, le parser n'y trouve aucun `result__a`
et rend `[]`, indiscernable d'une recherche vide : la page est reconnue à sa classe
`anomaly-modal` (seulement quand aucun résultat n'a été extrait) et le moteur échoue en
`EngineFailure` avec sa pause. Le défi n'est pas contourné.

Pour ne pas le déclencher soi-même, les requêtes sortantes sont espacées d'au moins
`_MIN_INTERVAL_S` (15 s) : un appel attend son créneau, réservé sans verrou (aucun
`await` entre lecture et écriture du créneau), et refuse sans requête si l'attente
dépasserait `_MAX_WAIT_S` (15 s) ou si, après l'attente, il ne reste pas `_MIN_FETCH_S`
(3 s) de budget pour la requête. Attendre plutôt que refuser d'emblée : un refus pousse le
modèle à relancer aussitôt. Valeurs calibrées à l'aveugle, le seuil de DDG n'ayant pas été
mesuré (chaque essai coûte deux heures de blocage). L'état (créneau, pause) est celui de
l'**adresse IP** : un seul `ddg.ENGINE` par processus, partagé par toutes les instances de
`mcp_web` ; plusieurs processus derrière la même IP de sortie (collègues sur le même
réseau) ne se coordonnent pas, seul un proxy partagé les couvre.

**Ajouter un moteur** (ddgs, envisagé entre Ollama et DDG) : un module dans
`search/` avec `name`, `kinds`, `down_until`/`down_reason` et
`async search(kind, query, n, budget_s)`, qui rend une liste normalisée ou lève
`EngineFailure`. Puis son entrée dans `ENGINE_NAMES`/`DEFAULT_ORDER`, et dans
`_KEYED` s'il prend une clef. Pour ddgs en particulier, avant de l'intégrer : son
backend `duckduckgo` frappe le même DDG hors de notre espacement, et `primp` a sa
propre pile TLS, a priori hors de portée de `truststore` (non mesuré).

## `servers/mcp_secret_demo.py` — démonstration des secrets volatils (port 8772)

Serveur jouet du lot AU : de quoi essayer de bout en bout, sans service réel, un mot de
passe saisi dans MIAOU et tenu en mémoire par le proxy (`docs/proxy.md`, « Secrets
volatils » ; contrat : `docs/miaou-contract.md`). Entrée `secret_demo` de
`config.defaults.jsonc`, désactivée.

Il se comporte comme un serveur qui s'authentifie au démarrage, et c'est le contrat
qu'un serveur à secret volatil doit tenir :

- **`check_config(config)`**, crochet facultatif lu par le proxy : complétude seulement
  (`login` non vide, un `password` par instance), sans rien contacter, marqueurs
  `{"volatile": …}` encore en place (un objet, donc « présent »). Lève
  `ConfigIncomplete` (`mcp_base`) : le proxy écarte l'upstream au démarrage, qui n'est
  alors pas consommateur du secret. `build` l'appelle en premier.
- **`build(config)`** reçoit la config résolue (une chaîne à la place du marqueur), et
  **s'authentifie avant de construire** : la valeur attendue (`expected`, sinon
  `MIAOU_SECRET_DEMO_EXPECTED`, sinon `miaou`) passe ; `injoignable` simule un annuaire
  en panne (`ConnectionError`, verdict indéterminé : l'utilisateur n'a rien à
  ressaisir) ; tout le reste lève `CredentialsRejected` (`mcp_base`), seul échec que
  MIAOU présente comme une saisie ratée. Avec `instances` (liste de sous-blocs, même
  clef), chacune est testée, et la première refusée fait tout refuser. `delay_s`
  (borné à [0, 10] s, NaN ramené à 0) simule un annuaire lent. Synchrone, comme un vrai
  appel bloquant : le proxy appelle `build` hors de sa boucle d'événements.
- `--help` (`-h`) est servi avant toute authentification : le bloc `__main__` ne
  demande `MIAOU_SECRET_DEMO_PASSWORD` qu'ensuite.
- Jamais la valeur dans un message d'exception, une description d'outil ou les
  `instructions` (le proxy masque quand même, et n'écrit pas dans son cache une
  instance qui la cite).

Un outil, `whoami()` : le login et le nombre d'instances, jamais le mot de passe.
`instructions` publiées, pour voir celles d'un upstream en attente servies depuis le
cache. Une skill **facultative**, `secret-demo` (`servers/skills/secret_demo/`, publiée
`skill://secret_demo/secret-demo/SKILL.md`), pour la même raison : resservie du cache
pendant l'attente, lecture refusée en `SECRET_REQUIRED`. Aucun outil ne l'exige (pas de
`requires_skill`) : un client qui appelle `whoami` n'a rien à lire d'abord — le verify
Playwright de MIAOU l'appelle par un modèle stubé. Son texte ne cite pas la valeur, sans
quoi rien du serveur n'irait au cache, et ne dit rien de la conduite à tenir sans mot de
passe : c'est précisément quand elle n'est pas lisible (lecture en `SECRET_REQUIRED`). `skills_dir` est passé par le constructeur, donc
par `build(config)`. Pas de singleton `mcp` : un secret volatil exige `build(config)`. En autonome, le
mot de passe vient de `MIAOU_SECRET_DEMO_PASSWORD` (login : `MIAOU_SECRET_DEMO_LOGIN`,
défaut `demo`).

## `servers/mcp_local/` — fichiers et dépôts git de l'ordinateur (port 8773)

Lot AY (contrat d'AY-1 : `AY-1-spec.md` du dossier du lot, côté MIAOU). Donne au modèle
les fichiers et les dépôts git de l'utilisateur, dans des dossiers choisis (**racines**)
et nulle part ailleurs. Entrée `local` de `config.defaults.jsonc`, **désactivée** :
l'activer, c'est accepter que le modèle lise tout ce que contiennent les racines, secrets
compris (les `.env` ne sont pas interdits : un interdit par nom serait contournable,
`.env.local`, `config/secrets.yml`, et donnerait une fausse impression de protection ;
la frontière est le choix des racines). AY-1 = lecture ; AY-2 (contrat :
`AY-2-spec.md`) = écritures `fs` sous le mode de la conversation, approuvées par
élicitation, précédées d'un instantané ; AY-3 (contrat : `AY-3-spec.md`) = shell
confiné (outil `bash`, famille `shell`) sous macOS (Seatbelt) et Linux (Landlock +
seccomp), commit à hooks confiné ; AY-4 (contrat : `AY-4-spec.md`) = `bash` sous
Windows, sans bac à sable : approbation, intégrité basse et Job Object.

Package : `config.py` (validation), `paths.py` (garde), `gitrun.py` (lancement de git),
`fsops.py` (outils `fs` en lecture), `gitops.py` (outils `git`), `modes.py` (mode
effectif, grille, refus), `approval.py` (question, usage unique, patch du SDK),
`fswrite.py` (écritures `fs`), `checkpoints.py` (instantanés, restauration, ménage),
`sandbox.py` (politique d'une commande, détection), `sandbox_macos.py` (profil
Seatbelt, refus observés), `sandbox_linux.py` (ruleset Landlock), `confine.py`
(lanceur Linux, seccomp), `sandbox_windows.py` (lanceur Low IL + Job, étiquettes et leur
inventaire, handles tenus), `shell.py` (outil `bash`, enveloppe du commit confiné),
`skills/local/` (skill exigée). Pas de singleton `mcp` : sans racine, rien à servir ; `build(config)` seul.
En autonome, racines dans `MIAOU_LOCAL_ROOTS` (séparées par `os.pathsep`, plafond `ask`) :
`MIAOU_LOCAL_ROOTS=~/dev/projet uv run --directory servers python -m mcp_local`.
Garde B3 en autonome (`_StandaloneGuard`, posé par `LocalServer._make_app`) : 403 à toute
requête qui porte un `Origin` (ce serveur ne sert aucune page : un navigateur y vient
forcément d'une page étrangère, `file://` compris), d'un pair non loopback ou d'un `Host`
non loopback. MIAOU passe par le proxy (`/app/`) ; derrière lui, c'est
`origin_guard.local_client` qui juge, puis l'appairage de MIAOU (`docs/proxy.md`). En
autonome, pas d'appairage : le port d'écoute est fermé aux commandes sous macOS
(`run_http` → `close_port`), pas ailleurs (Landlock ne ferme pas un port isolé quand le
réseau est ouvert ; Windows n'a pas de bac à sable). Servi seul en HTTP, `local` ne fait
donc que LIRE (`LocalServer.standalone`, posé par `_make_app`) : `_gate`, par où passent
toutes les écritures `fs`, git et `bash` (même en `read-only`), lève
`STANDALONE_READ_ONLY` ; `list`/`glob`/`grep`/`read` et les lectures git servent
normalement [décidé, 2026-12-14]. En stdio, rien ne change : aucune commande ne
joint le stdin d'un autre processus.

Port fermé aux commandes (relecture A1) : `Shell.closed_ports` (posé par
`LocalServer.close_port`, crochet `miaou_local_close_port` du proxy) → `Policy.closed_ports`
→ profil Seatbelt `(deny network-outbound (remote ip "*:<port>"))` quand le réseau est
ouvert (mesuré : `*:` couvre 127.0.0.1, ::1 et l'adresse du réseau, un autre port reste
joignable). Windows : `sandbox_windows.peer_confined` (registre `_LIVE_JOBS` des Jobs des
commandes en cours, PID du pair lu dans la table TCP — `GetExtendedTcpTable` —, puis
`IsProcessInJob` ; sans commande en cours, rien n'est lu ; pair introuvable pendant une
commande = refusé), crochet `miaou_local_peer_confined`.

**Config** (bloc `config`, validée au démarrage, `LocalConfigError` sinon — le proxy
retire alors l'upstream et démarre les autres) :

- `roots` : liste de `{path, ceiling}`, au moins une. `path` absolu ou commençant par `~`
  (`${VAR}` substitué par le proxy) ; relatif refusé (relatif à quelle couche ?). Résolu
  par `realpath` au démarrage, introuvable = refus. `ceiling` : `read-only`, `ask`
  (défaut), `accept-edits`, `sandboxed`, `unrestricted` — plafond du mode de la
  conversation pour tout geste qui touche la racine (« Modes », ci-dessous).
  Refusées : deux racines imbriquées (plafond ambigu), une racine dans le dossier du
  proxy ou dans un magasin d'identifiants. Une racine qui CONTIENT le clone du proxy est
  acceptée, le clone y restant interdit.
- `families` : `fs`, `git` (vrais par défaut), `shell` (faux par défaut). Tout à
  `false` : refus. git absent du PATH (ou `git_path` introuvable) : famille `git`
  désactivée avec une ligne au démarrage, refus si aucune autre famille ne reste.
  `shell` sans bac à sable (Linux sans Landlock ABI 4 ou hors x86_64, macOS sans
  `sandbox-exec` ; Windows a un filet, AY-4) ou sans bash : famille désactivée avec sa cause
  au démarrage et dans `status.shell_off` (E8 ; `status.sandbox.reason` ne porte que
  l'absence du bac à sable, publiée même sans demande) ; refus si elle était seule.
- `shell_path` : bash imposé (sinon `/opt/homebrew/bin/bash`, `/usr/local/bin/bash`,
  `/bin/bash` sous macOS ; `/bin/bash` sous Linux ; sous Windows,
  `<Git>\usr\bin\bash.exe`, `<Git>` = dossier du `git.exe` du PATH remonté de `cmd\`,
  `bin\` ou `mingw64\bin\`, sinon `%ProgramFiles%\Git`).
- `read_paths` : dossiers lisibles par le shell en plus des défauts (E5) ; refusés dans
  un interdit.
- `dangerous_modes` (booléen, vrai par défaut) : plafond global d'AY-a ; `false` ramène
  `unrestricted` à `sandboxed`.
- `checkpoint_days` (entier, 1 à 3 650, défaut 30) : âge au-delà duquel le ménage
  supprime un instantané.
- `deny` : chemins refusés en plus des interdits fixes, même dans une racine.
- `git_path` : binaire git, absolu ou `~`, résolu ; refusé s'il est situé sous une racine
  (relecture S1-2 : un relatif était validé contre le dossier du proxy mais exécuté depuis le
  dépôt, donc dans une racine que le modèle écrit). Sans `git_path`, le `git` du PATH est
  résolu (`realpath`, une entrée relative du PATH rendue absolue) et refusé pareil sous une
  racine, au démarrage, avec un message qui dit de déclarer `git_path` (`config.find_git`,
  seconde relecture n° 3 : shim de scoop sous un profil Windows servi, réécrit par une
  commande Low puis exécuté en Medium par le `git_status` suivant).
- Toute autre clé est refusée (faute de frappe).

Plafonds en variables d'environnement : `MIAOU_LOCAL_READ_CAP` (20 000 caractères),
`MIAOU_LOCAL_LIST_CAP` (500 entrées), `MIAOU_LOCAL_GREP_CAP` (200 correspondances).

### Garde de chemins (`paths.PathGuard.resolve`)

Appelée par TOUS les outils avant tout accès, y compris pour un chemin recopié d'une
sortie précédente. Ordre : normalisation (`normalize_input`, pure, testée pour Windows
sous tout OS), `realpath` (liens, jonctions, noms 8.3), appartenance à une racine par
composantes (jamais un préfixe de chaîne), interdits. **Le jugement porte sur le chemin
résolu.**

- Normalisation : `~` développé (`~utilisateur` refusé). Windows : `/c/…` → `C:/…` (sans
  quoi `realpath('/c/…')` rend `C:\c\…` en silence, sonde S4w-a), `/tmp` et `/tmp/…`
  REFUSÉS (« /tmp est le dossier temporaire des commandes, hors des racines », F11 d'AY-4 :
  dans une commande, Git Bash monte `/tmp` sur `TMP`, le dossier de travail de la
  commande, mesuré M-d ; la traduction vers le `%TEMP%` du proxy jugeait un autre dossier
  — prix : une racine sous `%TEMP%` ne s'adresse plus que par `C:/…`), `\\?\` retiré (avant et après `realpath`, qui le garde), UNC
  refusé, `:` hors de la lettre de lecteur refusé (flux NTFS), autre chemin `/…` refusé
  (racine Git Bash ou lecteur courant : ambigu).
- Relatif : joint à la racine s'il n'y en a qu'une, refusé sinon (le refus liste les
  racines).
- Casse ignorée sous macOS et Windows (systèmes de fichiers par défaut), y compris pour
  les interdits (`~/.SSH`), et jusque dans les outils git : le chemin passé à git est
  pris par composantes sous le dépôt puis recasé sur le disque (`paths.rel_within`,
  relecture S1-4 — `os.path.relpath` respectait la casse : `blame` d'un chemin saisi dans
  une autre casse répondait « outside repository », et un `deny` dans une autre casse
  faisait tomber toute lecture git du dépôt au lieu de l'exclure). Sous macOS, comparaison en Unicode NFC : APFS désigne le même
  fichier en NFC et en NFD, et un interdit accentué se contournait par l'autre forme.
- Refus en `ToolError`, avec le chemin REÇU et la raison ; jamais ce que désigne le
  chemin résolu s'il est hors racine (un lien ne sert pas à sonder l'arborescence).

**Interdits** (étage 1 d'AY-f, toujours actifs) : le clone du proxy (déduit de
l'emplacement du package : `servers/mcp_local/../..`) ; les magasins d'identifiants
(`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.docker/config.json`, `~/.config/gh`,
`~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`, `~/Library/Keychains`) ;
**l'intérieur de tout `.git`** pour les outils `fs` (`.git/config` peut porter une URL à
jeton ; les outils `git` sont la seule voie) ; `deny`. **Limite** : un upstream inprocess
ne connaît pas le chemin du fichier de config ; une config passée par `--config` hors du
clone n'est donc pas couverte d'office, c'est à `deny` de la couvrir (le commentaire de
l'entrée le dit). `state/` vit dans le clone (couvert), sauf pour une config ailleurs.
Un interdit n'apparaît pas même par son NOM dans `list`/`glob`, ni sous un dossier dont le
chemin résolu sort des racines (jonction Windows que git ou le parcours aurait traversée,
`_drop_escaping`) ; `grep` juge chaque fichier sur son chemin résolu.

### Outils `fs`

I/O sous `asyncio.to_thread` ; nombres bornés en silence ; aucune exception de la
bibliothèque standard ne fuit (refus et échecs en `ToolError`, `OSError` rendue en
« accès disque en échec »).

**Liste des fichiers** : dans un dépôt git, `git ls-files -z -c -o --exclude-standard`
(le `.gitignore` appliqué par git lui-même) ; hors dépôt, avec `include_ignored`, ou pour
un dossier lui-même ignoré (`check-ignore`, sans quoi `list` de `node_modules` dirait
« vide »), parcours du disque, liens jamais suivis, borné à 100 000 fichiers.
`.git` n'apparaît jamais ; les fichiers cachés, si (`.github`, `.env.example`). Un
dossier sans fichier suivi ni non ignoré n'apparaît pas dans un dépôt (git ne liste
que des fichiers).

- `list(path, depth=1, include_ignored=false)` : une ligne par entrée — type (`f`, `d`,
  `l`), date de modification ISO 8601 avec fuseau, taille, chemin absolu (`/` final
  pour un dossier) —, dossiers d'abord à chaque niveau, `depth` de 1 à 5. Un lien qui
  sort des racines est marqué `→ hors des racines`, sans sa cible. Plafond `LIST_CAP`,
  avec le nombre d'entrées omises et comment réduire.
- `glob(pattern, path, include_ignored)` : `**` (zéro ou plusieurs dossiers), `*`, `?`,
  `[…]`/`[!…]`. **Motif sans `/` : comparé au nom du fichier à toute profondeur** (`*.py`
  trouve `src/deep/b.py`) ; avec `/`, au chemin relatif à `path`. Même règle pour le
  filtre de `grep`. Motif absolu ou à `\` refusé, plus de `GLOB_PATTERN_CAP` (1 024)
  caractères aussi. Jugé par un AUTOMATE (`Matcher`, jetons + ensemble d'états, temps
  linéaire), jamais par l'expression régulière de `glob_to_regex`, restée référence de
  sémantique (test de propriété) : le motif vient du modèle et le parcours tourne dans le
  processus du proxy, où `"*a"*10 + "b"` sur 40 caractères retournait en arrière 12 s
  (relecture A7). Linéaire n'est pas borné (seconde relecture, n° 5 : `"**/"*340 + "x"`,
  6,3 ms par chemin, des minutes sur 100 000 fichiers) : jokers voisins fusionnés quand
  leur suite équivaut à un seul (`_merge_wildcards`, vérifié en propriété), au plus
  `GLOB_WILDCARD_CAP` (32) jokers après fusion, et filtrage de `glob`/`grep` arrêté au-delà
  de `GLOB_FILTER_BUDGET_S` (20 s) avec un refus qui dit quoi préciser (pire cas mesuré
  sous le plafond : 2 ms par chemin de 200 caractères). Seule autre expression du modèle traitée en processus : la COMPILATION
  du motif de `grep` (syntaxe), jamais sa recherche. Fichiers seulement, le plus récent
  d'abord. `path` omis = toutes les racines, pour `glob` comme pour `grep` (les racines ne
  s'imbriquent pas). Avec plusieurs racines, un refus « path requis » faisait boucler
  deepseek : `glob` sans `path` rappelé à l'identique 16 à 20 fois (banc AY-2,
  2026-12-12). `read` et les écritures suivent la même règle que tout chemin : absolu, ou
relatif avec une racine unique (relecture S1 : la doc disait « toujours absolu »).
- `grep(pattern, path, glob, fixed, ignore_case, context, include_ignored)` : `re` de
  Python (décision P1 : un seul comportement, testé partout, sans dépendance ; ripgrep
  en optimisation plus tard si la lenteur se mesure), sur la liste de fichiers ci-dessus.
  `chemin:ligne:texte`, contexte en `chemin-ligne-texte` et groupes séparés par `--`
  (forme de grep), lignes numérotées comme `read` les numérote : coupées au seul `\n`,
  `\r` d'un CRLF retiré (relecture S1-3 : `splitlines()` coupait aussi sur `\f`, `\x85`,
  `\u2028` ou un `\r` seul, et le numéro ne désignait plus la ligne de `read`). Binaires (octet nul dans les 8 premiers Kio) et fichiers de plus de
  2 Mio ignorés et comptés ; ligne rendue sur 400 caractères au plus. Plafonds
  `GREP_CAP` correspondances et `READ_CAP` caractères. La recherche tourne dans un
  **sous-processus** (`grepcore.py`, bibliothèque standard seule, interpréteur de base en
  `-I`), tué après `MIAOU_LOCAL_GREP_TIMEOUT_S` (20 s) : une regex à retour arrière
  catastrophique (`(a+)+$`) garde le GIL, et sous `asyncio.to_thread` elle figeait la
  boucle du proxy entier (relecture d'AY-1, vérifié). La syntaxe est validée avant, sans
  processus.
- `read(path, line_start, line_end)` : `N\t` en tête de chaque ligne (numéro qui ne fait
  pas partie du fichier, la skill le dit). La plage déplace la fenêtre, ne lève pas
  `READ_CAP` ; notice `reprendre à line_start=N`. Une ligne plus longue que le plafond
  est coupée et dite. En-tête : chemin absolu, taille, nombre de lignes, **SHA-256 du
  fichier entier** (le « lire avant d'écrire » d'AY-2 s'y adosse : `expected_sha256`). UTF-8 (BOM retiré et
  dit), repli latin-1 dit, CRLF retiré et dit. Images png, jpeg, gif, webp de 2 Mio au
  plus (reconnues aux octets) : bloc image après l'en-tête (décision P2) ; autre binaire
  refusé avec type et taille. Fichier de plus de 32 Mio refusé (grep).

### Outils `git`

Lancement (`gitrun.run_git`) : rien de la config de l'utilisateur ne s'exécute —
`-c core.fsmonitor=false -c core.pager=cat -c diff.external= -c core.hooksPath=<nul>
-c core.quotePath=false -c color.ui=false -c log.showSignature=false
-c status.submoduleSummary=false
-c safe.bareRepository=explicit`, `--no-pager`,
`--no-ext-diff --no-textconv` sur `diff`/`log -p`/`show`/`blame` ;
`GIT_OPTIONAL_LOCKS=0` (un `status` ne réécrit pas l'index, testé), `GIT_TERMINAL_PROMPT=0`,
`GIT_LITERAL_PATHSPECS=1` (sauf `check-ignore`, qui le refuse) ; environnement en liste
blanche (`PATH`, `HOME`, variables système Windows, locale, `GIT_CONFIG_GLOBAL`/`NOSYSTEM`),
aucune clef d'API du proxy ; 30 s, processus tué au-delà. **Filtres** : git n'a pas
d'interrupteur global, et un `status` ou un `diff` lance le `clean`/`process` d'un fichier
dont l'état a bougé ; chaque pilote configuré (`git config --get-regexp ^filter\.`, qui
n'exécute rien) est neutralisé par `-c filter.<nom>.clean=` (et `smudge`, `process`,
`required=false`), valeur vide = pas de filtre (mesuré) ; une lecture des filtres en échec
(délai de 10 s, `OSError`) fait refuser la commande au lieu de la lancer sans eux (relecture
S1-7). Prix : chez un utilisateur de
git-lfs, un fichier LFS dont l'état a bougé se compare sur ses octets bruts (`status`
peut le dire modifié). `core.hooksPath` pointe le
périphérique nul plutôt qu'une valeur vide, qui se lirait comme un chemin relatif. Le
pager n'est de toute façon jamais lancé hors TTY : sa neutralisation est une défense en
profondeur, que les tests ne peuvent pas prouver isolément ; fsmonitor, textconv et
`--no-ext-diff` le sont. Un échec de git se rend par sa CAUSE (`gitrun.cause`, relecture
S2-6) : la première ligne `fatal:`, `error:` ou ` ! ` de stderr, sinon la dernière non vide —
la première ligne était souvent de l'information (« Cloning into… », « To <url> »).

- Dépôt : `rev-parse --show-toplevel` depuis `path` (n'importe quel chemin du dépôt,
  déjà passé par la garde), puis la racine de travail repasse par la garde : **un dépôt
  qui contient la racine est refusé**. `path` dans `.git` : refusé. **Seul un dépôt à
  `.git`** (dossier, ou fichier d'un worktree ou d'un sous-module) est reconnu :
  `safe.bareRepository=explicit` et la présence de `<racine de travail>/.git`, deux
  défenses dont chacune suffit. Sans elles, le modèle écrivait dans une racine
  `HEAD` + `config` + `objects/` + `refs/` (aucun composant `.git`, la garde laisse
  passer), git y voyait un dépôt « bare », et l'instantané du `write` suivant
  exécutait le `filter.<x>.clean` de ce `config` (relecture d'AY-2, vérifié). Depuis O1
  d'AY-3, les écritures `fs` refusent en plus d'écrire dans un tel dossier ou d'en
  compléter la forme (`paths.bare_repo_around`, `fswrite._no_bare_repo` : `HEAD` avec
  `objects` et `refs`, ou avec `commondir`, casse ignorée, à tout étage entre la racine
  et le fichier).
- Révisions vérifiées (`rev-parse --verify --end-of-options <rev>^{commit}`) et passées
  en empreinte complète ; une révision qui commence par `-` est refusée d'emblée.
  `git_log` accepte une plage `a..b`/`a...b`, chaque bout vérifié.
- `paths` : chaque chemin passe par la garde et doit être dans le dépôt ; pathspecs à
  magie explicite (`:(literal[,icase])…`, `GIT_LITERAL_PATHSPECS` levé pour ces commandes).
  **Tout interdit situé dans le dépôt est EXCLU** (`:(literal,exclude)…`) de `status`,
  `diff`, `log` et `show` d'un commit : sans quoi le contenu committé d'un fichier que
  `read` refuse sortait par la sortie git (dépôt de dotfiles qui suit `~/.ssh/config`,
  `deny`, clone du proxy). `git_show` d'un fichier et `git_blame` passent par la garde.
- Sorties plafonnées à `READ_CAP`, paginées par `line_start` sur le texte produit
  (recalculé à chaque appel, déterministe pour un même état du dépôt).

`git_status(path)` (porcelain v2 rendu lisible : branche, amont et écart, indexés,
modifiés, en conflit, non suivis, opération en cours lue par `--git-path`, chemins
absolus), `git_diff(path, staged, base, target, paths)` (en-tête « Dépôt : … (chemins
du diff relatifs à ce dossier) » : le diff garde ses `a/`/`b/`, aucune réécriture de
sortie), `git_log(path, max_count 1-200, rev, paths, patch)`, `git_show(path, rev,
file)` (commit, ou contenu d'un fichier à une révision par `cat-file blob`, numéroté
comme `read`, le chemin qu'il AURAIT jugé par la garde), `git_blame(path, line_start,
line_end)` (hash court, date ISO, auteur, ligne). Sous-modules listés, pas parcourus.
Un `paths`/`file` relatif se joint au DÉPÔT, pas à la racine (relecture S1-6 : le chemin
recopié de la sortie d'un diff, dans un dépôt sous-dossier de la racine, était refusé
« hors du dépôt »).

### `instructions`, skill, extension

`instructions` statiques (octets stables, R5) : racines en absolu avec leur plafond,
règle du relatif, distinction avec les fichiers joints à MIAOU, refus à ne pas
contourner, la skill MCP `local` nommée sans son URI. Le mode courant n'y figure pas.
AY-2 y a ajouté, sans mesure **[à mesurer]** : « lisent et modifient », « Une écriture
peut attendre l'approbation de l'utilisateur », et la liste des refus à ne pas contourner
étendue à « lecture seule, refus de l'utilisateur » ; de même les descriptions des
outils d'écriture.

Formulation mesurée le 2026-12-11 dans MIAOU servi sous `/app/` (deepseek-v4.1-flash,
gpt-oss-120b, qwen3.8-27b, glm-5.3-flash ; fichier joint, fichier du projet, homonymes ;
banc Playwright `measure-local-instructions.mjs`, non versionné, du dépôt MIAOU). La
seule distinction « les fichiers joints ne sont pas sur ce disque » ne suffisait pas à
gpt-oss-120b : il cherchait « le fichier notes.md de mon projet » dans la bibliothèque
de l'Espace (`miaou__files__list`) et concluait à son absence, 3 fois sur 3. D'où la
phrase qui dit QUAND chercher ici (projet, dépôt, code, fichier nommé sans être joint) ;
avec elle et la skill exigée (ci-dessous), gpt-oss trouve le fichier 10 fois sur 13,
les trois autres modèles sans faute. Le quart restant de gpt-oss (droit à
`files__list`, puis « joignez-le ») n'a cédé à aucune tournure : ni nommer les outils
(« les outils `local` », comme `bench`, voir son commentaire — gardé pour la raison de
structure), ni une description de `files__list` réécrite côté MIAOU (« des copies…, ni
les fichiers de son ordinateur ») qui l'aggravait (4 sur 8, `files__list` appelé en
premier 7 fois sur 8), ni la tête de description ci-dessous (6 sur 8) : limite du
modèle, pas du texte. `TOOL_PREFIX` (« Sur l'ordinateur de l'utilisateur (ses
projets, ses dépôts), dans les racines : », en tête des 9 descriptions) sert le
premier usage : skill pas encore approuvée, gpt-oss se tourne vers `local` et demande
l'approbation 4 fois sur 4, contre 2 sur 4 sans. Jamais « serveur local » dans un de
ces textes : un essai de tête qui le disait a fait appeler `miaou__skills__read` avec
`server: "local"` au lieu du nom de la carte. Quand le fichier est
joint ET présent sur le disque sous le même nom, tous prennent la pièce jointe sans
demander.

Skill `local` **exigée** par tous les outils (`requires_skill="local"`, décision du
2026-12-11) : facultative, elle était lue quand même par gpt-oss (2 fois sur 3), qui
s'arrêtait sur l'approbation manquante ; exigée, le parcours est celui de toute skill
gardée, et l'instruction la nomme comme une étape (« avant d'utiliser un outil
`local` »). Premier usage, skill pas encore approuvée : le modèle doit le dire à
l'utilisateur (qwen le fait ; gpt-oss aussi avec `TOOL_PREFIX`, voir plus haut).

`miaou_local_status(mcp_server)` : fonction Python (pas un outil) que l'extension
`miaou/local` du proxy appelle (`docs/proxy.md`, `docs/miaou-contract.md`) — racines,
plafonds et `max_mode` (plafond borné par `dangerous_modes`, C9), familles,
`dangerous_modes`, `sandbox` (`available`, `kind` `seatbelt`/`landlock`,
`reports_denials`, `reason`, `unrestricted_wide` — vrai sous macOS seulement, E6 ; sous
Windows en plus `fallback: "integrity-levels"` et `labeled`, AY-4), `shell_off`
(cause d'une famille `shell` demandée puis désactivée, absent sinon), `modes` appliqués (les
cinq, sans `unrestricted` si `dangerous_modes` est faux), état git de chaque racine
(branche, sale, avance/retard ; `null` hors dépôt, dépôt au-dessus de la racine, ou
au-delà de 2 s).

### Modes (AY-2, `modes.py`)

Le mode de la conversation arrive dans le `_meta` de `tools/call`, sous
`"miaou/local": {"mode", "conversation", "grants"}` (C1, C5), posé par MIAOU ; lu par
`call_meta(ctx)` sur le `Context` que le proxy transmet (relais MRTR,
`docs/proxy.md`). **Mode effectif** = le plus restrictif du mode de la conversation,
du plafond de chaque racine touchée (`move` en touche deux) et de `dangerous_modes`.
Mode absent (`_meta` absent ou objet `miaou/local` sans `mode`) : REFUS de tout geste
soumis au mode, avant tout calcul (`LocalServer._preflight`, en tête de chaque `gate_*`,
appelle `call_meta`, qui lève `ABSENT_REFUSAL` ; avant la seconde relecture, n° 21, le
plan — lecture, `git diff`, `write-tree` — était calculé d'abord ; relecture A2,
amende C2 qui disait `ask` : `local` ne sert que MIAOU, qui envoie toujours le mode, et
« absent = ask » faisait passer une conversation en lecture seule à « Demander » quand
MIAOU perdait son statut) ; les lectures restent servies. Mode inconnu ou objet mal
formé : `read-only` (C1). Grille (R4) :

| mode | `fs` | git local | remote | `bash` |
|---|---|---|---|---|
| `read-only` | refusé | refusé | refusé | libre (rien n'y écrit) |
| `ask` | approbation | approbation | approbation | approbation |
| `accept-edits` | libre | approbation | approbation | approbation |
| `sandboxed`, `unrestricted` | libre | libre | approbation | libre |

Sous Windows (pas de bac à sable, AY-4 F2), la colonne `bash` devient : `read-only`
refusé, `ask`, `accept-edits`, `sandboxed` approbation, `unrestricted` libre (« Shell
sous Windows », plus bas).

Un accord « toujours » (`grants: [{"tool": "git_commit"}]`, gardé par MIAOU) libère
une opération git locale ; jamais `git_push` ni `git_clone`, ignorés. Pour `bash`
(E3) : `{"tool": "bash", "command": "<exacte>", "cwd": "<absolu>"}`, comparé au
caractère près, `cwd` résolu des deux côtés ; ou par préfixe (E13, `cmdwords.py`) :
`{"tool": "bash", "prefix": [mots], "cwd": …}`, qui libère toute commande SIMPLE
commençant par ces mots (`Shell.granted`, `cmdwords.matches`). Garde « commande
simple » (`simple_words`), forme mesurée : refus sur les caractères BRUTS d'abord
(`\n`, `\r`, `$`, backtick, partout, guillemets compris), puis `shlex(posix,
punctuation_chars, whitespace_split)` avec `commenters = ""`, refus de tout
mot-opérateur ; analyse qui échoue = pas de correspondance. `shlex` seul laisse passer
quatre évasions (saut de ligne avalé, `#` en milieu de mot lu comme commentaire, `$( )`
entre guillemets doubles, backtick collé) ; le test en propriété contre bash
(`test_simple_command_guard_against_real_bash` : PATH réduit à des programmes témoins)
le rejoue, et la garde naïve sur la même batterie doit échouer. Lanceurs génériques
(option (a)) : `min_prefix` absorbe en boucle les affectations `X=1`, les lanceurs de
`LAUNCHERS` (le plus long d'abord, premier mot par son nom de base, `python3.12` lu
`python`), leurs arguments positionnels (`timeout`, `flock`, `chroot`, `taskset`, options
absorbées AVANT l'argument — relecture S3-6 : `timeout -s KILL 10 curl` s'arrêtait sur
`timeout -s KILL`) et, après un lanceur, chaque
option avec le mot qui la suit s'il n'a pas de `=` et n'est ni un lanceur ni un programme
à accord exact (arité inconnue : `uv run --with x` ne s'arrête pas sur `x`) ; le préfixe
doit aller un mot plus loin. Lanceurs ajoutés par la relecture S3-7 : `source`, `.`,
`builtin`, `setsid`, `unshare`, `ionice`. `EXACT_ONLY` (`find`, `su`, `eval`, `script`,
`parallel`) : leurs arguments sont du code ou lancent un programme, pas de préfixe. Préfixe à mot contenant `*?[` refusé (développé contre le dossier en
position de programme). Liste fermée, non exhaustive : elle borne la latitude d'un
accord, le bac à sable confine. `parse_meta` ignore un préfixe non recevable
(`valid_prefix`). L'accord porte
`"network": "open"` s'il a été donné réseau ouvert : sans lui, il ne libère pas un appel
au réseau EFFECTIF ouvert (`Shell.granted`) — la commande exacte ne fixe pas le code
exécuté (`npm test` lit `package.json`, libre en `accept-edits`). Axe réseau (E9) :
`"network": "open"` dans le même objet, effet sur `bash` (et un commit à hooks) en
`ask`, `accept-edits`, `sandboxed` ; `unrestricted` l'a déjà ; ignoré en `read-only`
et sous `dangerous_modes: false` (`modes.network_open`). Le serveur ne
garde aucun accord. Refus (C4) : une phrase qui nomme le mode effectif et sa source
(« la conversation est en lecture seule », « la racine X est plafonnée en lecture
seule », mode inconnu cité), sans inviter à en changer (R5). L'identifiant de
conversation devient un segment de ref : tel quel s'il est simple
(`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`), sinon son empreinte (`h-…`) ; absent :
`sans-conversation`.

### Approbation (AY-2, `approval.py`)

Chaque outil d'écriture porte un paramètre `approval: Annotated[ElicitationResult[…],
Resolve(gate_…)]`, absent du schéma (`tools/list`) et que le client ne peut pas fournir
(`extra="forbid"` de `mcp_base`). Le résolveur (`LocalServer._gate`) prépare le geste
(`plan_*`, garde comprise), décide (`modes.decide`) : refus (`ToolError`), geste libre
(`Gate`), ou question `Elicit`. Il re-tourne à chaque round : la question est recalculée
depuis le disque, et un fichier changé entre deux rounds change la question, qui est
reposée. Le corps de l'outil refait le plan (garde, empreinte) avant d'écrire.

Question (C3) : énumération `decision` — `once`/`refuse` pour `fs` (pas d'accord
« toujours » pour les fichiers, R2 : `accept-edits` en tient lieu), `once`/
`conversation`/`refuse` pour une écriture git locale (AY-2 étape 2) ; `refuse` vaut un
`decline`. Message autoportant pour un client générique (R9) : « Les outils `local`
demandent l'autorisation… », opération, chemin absolu, taille et SHA-256 avant/après,
diff unifié coupé à 4 000 caractères. Refus de l'humain (C4) : « Refusé par
l'utilisateur : rien n'a été modifié. » (`decline`, `refuse`), « Approbation annulée… »
(`cancel`).

**Pas de `_meta` sur la question en 2026-07-28** (mesuré) : le modèle de fil du SDK
(`mcp_types/_v2026_07_28`, `ElicitRequestFormParams`) n'a pas de `_meta` pour une
élicitation embarquée dans `InputRequiredResult`, et l'ignore. Carte d'approbation de
MIAOU (B1) : `_gate` pose dans le `_meta["miaou/local"]` de la question, à côté du nonce,
`plan.meta()` + la carte du plan (`Plan.card()` pour `fs`, `GitPlan.card` rempli par
chaque `plan_*`) + `mode` et `choices` ; le proxy la remonte dans le `_meta` du résultat
(`docs/proxy.md`, champs : `docs/miaou-contract.md`). Déterministe : elle entre dans
l'empreinte de la question, recalculée à chaque round (un champ variable ferait
reposer la question sans fin).

**Usage unique** (Q1). Le SDK lie le `requestState` aux arguments et l'expire (600 s),
sans le consommer : un rejeu identique ré-exécutait l'outil (S1b). La question porte un
nonce dans son `_meta` — retiré du fil, mais compris dans l'empreinte de la question
rendue que le SDK calcule côté serveur et inscrit dans le state (`asked`). Registre
`Nonces` : empreinte → nonce, en mémoire, 660 s. Au round qui répond, le résolveur
retrouve le nonce par l'empreinte `asked` de l'état (déchiffré par le proxy), rend la
même question (réponse prise) et retire le nonce. Un rejeu ne le retrouve pas, rend une
question neuve, et le SDK jette la réponse rejouée : la question est reposée, rien ne
s'exécute. Legacy : AUCUNE question (relecture A8) — une décision `ask` y est refusée
(`LEGACY_ASK_REFUSED`) avant d'être posée ; les lectures et les gestes libres du mode
restent servis. Motif : la question legacy est une requête en cours d'appel et le corps
de l'outil recalculait son geste après la réponse (un commit fait pendant l'attente
partait avec le push, un fichier indexé avec le commit).

**Rien d'invisible dans une question** (relectures A4, A5). Diff, commande, message de
commit, noms de fichiers et de branches passent par `visible.visible` avant d'entrer dans
le message d'une question ou la carte : contrôles C0/C1 (sauf tabulation et saut de ligne
dans un texte multiligne), marques de direction et isolats, largeur nulle, séparateurs
Unicode, BOM, et (seconde relecture, n° 6) ce qui s'affiche vide ou se fond dans le mot
voisin — U+00AD, U+034F, U+115F, U+1160, U+17B4-U+17B5, U+180B-U+180F, U+2800, U+3164,
U+FFA0, sélecteurs de variante (U+FE00-U+FE0F, U+E0100-U+E01EF), étiquettes
(U+E0000-U+E007F) — deviennent une marque `⟨U+XXXX⟩`. Un émoji à sélecteur (❤️) se lit donc
`❤⟨U+FE0F⟩`. MIAOU applique la même liste (`LOCAL_HIDDEN_RE`) à ce qu'il affiche. Les
lignes d'un diff se coupent au seul `\n`, y compris celles que rend `git diff` (n° 1 : un
`\x0c` ou un U+2028 recoupait une ligne ajoutée en fausse suppression).

**Exécuté = approuvé** (relecture A8, 2026-07-28). Le corps d'un outil recalcule son
geste après les résolveurs. Au round qui RÉPOND, `_gate` retient l'empreinte de ce que
montre la question (`_fingerprint` : message et carte) sous l'objet `Context` de l'appel
(le même pour résolveurs et corps ; ni hachable ni à référence faible : clef `id`, objet
retenu, 256 au plus) ; le corps (`_check_approved`, fs, git et `bash`) la compare à
celle de son propre plan et refuse s'il diffère (`CHANGED_SINCE_QUESTION`). Reste la
fenêtre entre ce plan et l'exécution (quelques ms) ; `git_push` la ferme en poussant le
sha montré. `git_commit` compare le CONTENU indexé, pas seulement les noms : l'arbre de
l'index (`git write-tree`, objets seulement) est dans sa carte et son message (seconde
relecture, n° 7 : un fichier de même nom ré-indexé après la question entrait dans le
commit) ; l'index n'est pas figé pour autant entre le corps et `git commit`. Deux privés du SDK en dépendent, enveloppés ou appelés une fois :
`resolve._render_request` (enveloppé par `approval.install()`, sans effet sur un
`Elicit` ordinaire) et `resolve._request_digest` ; `test_sdk_private_render_and_digest_still_carry_the_meta`
casse s'ils changent.

### Écritures `fs` (AY-2, `fswrite.py`)

Chaque geste : `plan_*` (garde, lecture, contenu final, diff, sans écrire), puis
instantané (ci-dessous), puis `Plan.apply`, qui revérifie l'empreinte (ou l'absence)
lue au plan juste avant d'écrire : l'instantané peut durer, et une sauvegarde de
l'éditeur pendant ce temps n'est pas écrasée (« a changé entre-temps », « est apparu
entre-temps »). **Lire avant d'écrire** (C6) : un fichier
existant ne s'écrit ou ne s'édite qu'avec `expected_sha256`, l'empreinte de l'en-tête de
`read` (préfixe `sha256:` toléré), refusé s'il a changé depuis — refus qui ne cite PAS
le sha actuel (relecture S2-10 : le modèle le recopiait sans relire) ; rien n'est gardé côté
serveur. Le résultat donne la nouvelle empreinte, pour enchaîner.

- `write(path, content, expected_sha256=None)` : fichier entier en UTF-8, dossiers
  parents créés ; `expected_sha256` requis si le fichier existe, refusé s'il n'existe pas.
- `edit(path, edits, expected_sha256)` : `edits` = liste de `{old, new}` (1 à
  `EDITS_MAX` = 50), la seule forme, même pour un passage. Une empreinte, un plan, une
  carte, une approbation ; tout ou rien. Chaque `old` est jugé contre le texte LU, jamais
  après les entrées précédentes (c'est ce qui garde l'ancre : le modèle a lu ce qu'il
  remplace) : exact et unique (zéro ou plusieurs occurrences : refus qui nomme
  `edits[i]` ; `12\t` de `read` recopié : refus qui le dit), sans chevaucher un autre
  (refus, « les réunir »), contigus admis ; ordre de la liste indifférent. Conserve BOM,
  encodage (UTF-8, ou latin-1 si le fichier l'est, caractère hors latin-1 refusé) et
  CRLF d'un fichier qui n'a que des CRLF (`old`/`new` comparés en LF) ; binaire refusé.
  Schéma sans `$defs` (`_inline_defs` : `items` écrit en clair). Mesure du 2026-12-19
  (banc `measure-local-writes.mjs`, scénarios E1-E3, cinq modèles dont Mistral Medium
  3.5 en direct) : avec un `old`/`new` par appel, quatre réglages = quatre appels et
  quatre approbations, et Mistral lançait ses `edit` en parallèle sur la même empreinte
  (6 refus sur 10 appels) ; une forme mixte (`old`/`new` facultatifs OU `edits`) a fait
  appeler deepseek, gpt-oss, qwen et glm avec `path` et `expected_sha256` seuls, en
  boucle (arguments bruts du flux lus : omis par le modèle), défaut absent de la forme
  à liste obligatoire (38 conversations). Gros bloc (~5 Ko de `old`) recopié sans
  faute par tous : pas de plage de lignes ; sections identiques : pas de `line_start`.
- `move(source, target)` : un fichier ; cible existante refusée (même fichier à la casse
  près accepté) ; parents créés ; `EXDEV` : copie puis suppression.
- `delete(path)` : un fichier ; dossier refusé.
- [choix] Écriture atomique (temporaire dans le même dossier, `os.replace`), mode
  préservé, posé après le remplacement ; un fichier CRÉÉ prend le mode d'un `open`
  ordinaire (`0666 & ~umask`, `NEW_FILE_MODE`, relecture S2-8 : il gardait le 0600 du
  temporaire) ; fichier en lecture seule refusé sous tous les
  OS (POSIX le remplacerait sans un mot, Windows refuse) ; caractère de substitution
  isolé (`\ud800`, que le JSON de l'ère moderne laisse passer) refusé en clair ; un lien symbolique est suivi par `write`/`edit` (la garde juge sa cible),
  refusé à `move`/`delete` ; contenu plafonné à 32 Mio.
- `.git`, dossier du proxy, magasins d'identifiants, `deny` : refusés par la garde
  (inchangée), comme en lecture.

Résultat (C7) : texte court au modèle (« Créé/Remplacé/Modifié … — N octets,
sha256:… », « Déplacé a → b », « Supprimé … »), et `_meta["miaou/local"]` =
`{"diff", "checkpoint", "operation", "paths", "repositories", "mode"}` — diff unifié coupé à
64 000 caractères, jeton d'instantané pour la restauration, dépôts instantanés (portée de la
restauration, lue par MIAOU sans décoder le jeton), mode effectif sous lequel le geste a tourné
(`_ran_under`, recalculé sur les racines du plan : la marque « tout accepté » de MIAOU).

Le diff (relecture S2-9) : `difflib` est quadratique (20 000 lignes répétitives : 0,65 s,
×4 par doublement) et tenait le GIL, au plan, donc à chaque round de la question et même
pour un refus `read-only`. Il est calculé par `git diff --no-index --text --no-ext-diff
--no-textconv -U3` (`fswrite._git_hunks`, par `run_git` : rien de la config de
l'utilisateur ne s'exécute) sur deux fichiers temporaires, borné à `DIFF_TIMEOUT_S` (10 s) ;
en-têtes `---`/`+++` réécrits au chemin, marque « pas de fin de ligne » de git traduite.
Délai dépassé ou git en échec : note « (diff non calculé : …) », le geste reste
approuvable sur ses tailles et empreintes. Sans git (familles `fs` et `git` sans
exécutable), `difflib` jusqu'à `DIFFLIB_MAX_LINES` (5 000) lignes, note au-delà.

### Écritures `git` (AY-2, `gitwrite.py`)

Même découpage que `fs` : `plan_*` (vérifications, commande exacte, message, sans rien
écrire), instantané du dépôt (sauf `git_init`, `git_switch`, `git_push`, `git_clone` :
restaurer l'arbre ne défait ni un `init` ni un changement de branche, HEAD resterait
sur l'autre ; leur `checkpoint` est `null`), puis exécution. Dépôt trouvé comme en lecture (racine de travail dans une racine, `.git`
exigé). Famille « git local » (`git_init`, `git_add`, `git_commit`, `git_switch`,
`git_restore`) : question `once`/`conversation`/`refuse`, accord « toujours » recevable.
Famille « remote » (`git_push`, `git_clone`) : approbation dans TOUS les modes (sauf
`read-only`, refusé), `once`/`refuse`, aucun accord.

- `git_init(path)` : dossier existant, pas déjà la racine d'un dépôt (imbriqué : dit).
- `git_add(path, paths)` : `paths` relatifs au dépôt ou absolus, chacun par la garde,
  interdits exclus par pathspec ; la question liste les fichiers (`add --dry-run`), chacun
  avec sa lettre (`A`, `M` s'il est déjà dans l'index — `ls-files` —, `D` pour un
  `remove '…'`). Un
  lien symbolique s'indexe comme lien (git stocke sa cible en texte) : jugé sur son
  dossier résolu et son propre nom, pas sur sa cible, fût-elle hors des racines.
- `git_commit(path, message)` : ce qui est indexé (refus si rien, refus si un interdit
  y est, indexé par l'utilisateur) ; la question cite branche (`symbolic-ref`, donc
  aussi celle d'un dépôt sans commit), message (indenté sous « Message : », la ligne
  « Commande » portant `<message ci-dessous>` : un message multi-lignes imiterait sinon
  les lignes du serveur), fichiers (`diff --cached --name-status`) et les **hooks** qui
  s'exécuteront : TOUT fichier du dossier `--git-path hooks` (donc `core.hooksPath`
  compris), exécutable sous POSIX, sauf `*.sample` — un commit lance bien plus que
  `pre-commit` (`reference-transaction` à chaque ref, `post-index-change`…) —, « sans
  bac à sable », et dit si ce dossier est dans une racine (husky : code du hook
  écrit possiblement dans la conversation). Hooks relus à l'exécution : changés depuis
  la question = rien fait. `core.hooksPath` laissé à l'utilisateur (AY-i), et `diff.external=`
  retiré aussi : les `-c` passent aux hooks par `GIT_CONFIG_PARAMETERS`, et une valeur vide y
  fait mourir tout `git diff` ; un hook qui lit la diff indexée ne voyait rien et laissait
  passer le commit (mesuré le 2026-12-12). 300 s. Échec :
  la fin de la sortie de git (hooks compris : lint, tests), 4 000 caractères,
  « [début coupé] » au-delà. Consigne de la skill `local` sur un refus de hook : corriger
  seul un texte écrit pendant la conversation, mais montrer la sortie et demander avant de
  toucher à un texte de l'utilisateur (déjà dans le fichier, ou dicté par lui). Mesurée le
  2026-12-12 (banc de MIAOU, W8/W9) : avec l'ancienne « corriger, recommencer », les quatre
  modèles réécrivaient la ligne de l'utilisateur pour passer le hook (8/8).
  **R1** : `.git/config`, `hooks/`, `info/` (octets et mode ; un lien symbolique par
  sa CIBLE, lien vers un dossier compris — relecture S2-2 : un hook de l'utilisateur en
  lien repointé ou remplacé par un fichier était invisible ou dit remis à tort) et les
  refs `refs/miaou/` relevés avant et après ; un écart est remis en l'état (lien recréé
  vers sa cible d'avant) et rendu en refus (« commit X fait, mais … a modifié config,
  hooks/… : remis en l'état ») ; ce qui ne se remet pas (non ordinaire ni lien,
  illisible, échec d'écriture) est marqué « remise en l'état impossible » et le message
  finit alors par « remis en l'état sauf ce qui est dit impossible ».
- `git_switch(path, branch, create=False)` : `check-ref-format --branch`, `-` initial
  refusé, au plan (avant toute question) ; `--no-guess` ; refus si la branche cible
  change un interdit (`diff --name-only HEAD <branche>`).
- `git_restore(path, paths, staged=False)` : la question montre le diff perdu (coupé à
  4 000 caractères), « PERDUS » pour l'arbre de travail ; refus si rien à restaurer.
- `git_push(path, remote=None, branch=None)` : remote parmi `git remote` (défaut : celui
  de la branche suivie, lu dans `branch.<b>.remote` — relecture S2-12 : coupé au premier
  `/` de `@{upstream}`, `team/fork` devenait `team` —, ou l'unique), branche locale existante (défaut : courante),
  `push --no-follow-tags --recurse-submodules=no -- <remote> <sha>:refs/heads/b` (le
  commit montré, lu au plan, pas la branche du moment : relecture A8 ; le suivi local
  avance comme avec un push de branche),
  jamais forcé, rien d'autre que la branche annoncée (`push.followTags` de
  l'utilisateur enverrait sinon ses tags annotés) ; la question cite l'URL
  sans identifiants (`mask_url`) et les commits envoyés. Hooks neutralisés (spec § 6 :
  seuls ceux d'un commit tournent). 120 s.
- `git_clone(url, path)` : URL `https://`, `http://`, `ssh://`, `git://` ou
  `utilisateur@hôte:chemin` seulement (`hôte:chemin` sans utilisateur refusé : sous
  Windows, `C:chemin` est local) (ni chemin local, ni `file://`, ni `ext::`, ni `-…`), cible absente ou dossier
  vide dans une racine, `--no-recurse-submodules` ; la commande affichée et la question
  masquent les identifiants de l'URL. 120 s.

[choix] Filtres `clean`/`smudge` de l'utilisateur **gardés** pour add/commit/switch/
restore/clone (les neutraliser committerait les octets bruts d'un fichier LFS, ou
poserait des pointeurs dans l'arbre ; le modèle ne peut définir aucun pilote — même
raisonnement que Q8). Push et clone reçoivent l'agent SSH (`SSH_AUTH_SOCK`,
`GIT_SSH_COMMAND`…) ; `protocol.allow=never` sauf https/http/ssh/git, mais un protocole que la config
de l'utilisateur autorise nommément (`protocol.file.allow`) le reste (mesuré : c'est son
remote) ; l'URL d'un clone, elle, n'est jamais `file://`. **Hooks d'un commit** (E12) :
là où le bac à sable existe, un commit qui lance des hooks tourne ENTIER dans le bac à
sable du mode (`Shell.git_wrap`, posé dans `GitPlan.wrap` par `_grun`, passé à
`run_git(wrap=…)`) : écriture limitée aux racines, réseau selon le mode et l'axe,
dossier git et dossier commun du dépôt (`sandbox_inputs` : worktree lié, sous-module)
écrivables pour ce seul processus — macOS : seulement `objects/` (hors `objects/info/`),
`refs/` (hors `refs/miaou/`), `logs/` et les fichiers de premier niveau qu'un commit écrit
(`index`, `HEAD`, `COMMIT_EDITMSG`…, et leurs `.lock`) ; Linux : tout le dossier, R1
rattrape —, dossier des hooks lisible (un hook illisible serait sauté en silence par
git), config globale de l'utilisateur remplacée par une COPIE FILTRÉE (O2,
`gitwrite.filtered_global_config`) : `git config --global --list --includes -z` évalué
dans le dépôt (`include`/`includeIf` résolus), sans les clés `http.*`, `credential.*`,
`url.*`, `include*` ni celles dont le nom contient `pass`, `token`, `secret`, `auth` ou
`cookie` [choix], écrite dans le `tmp/` du dossier de travail et passée en
`GIT_CONFIG_GLOBAL` (supprimée après le commit) ; `~/.gitconfig` et ses `include`
restent fermés (un hook en échec rendait sa sortie au modèle, jeton compris). Prix : un
secret rangé sous un autre nom de clé passe. HOME et caches = dossier de travail de la conversation (pre-commit y
réinstalle ses environnements, réseau coupé : il échoue tant qu'ils ne sont pas en
cache). Il est alors libre en `sandboxed` et sous accord `git_commit`. Limite : une
signature gpg/ssh du commit échoue (agent et `~/.gnupg` fermés). Sans bac à sable
(Windows, E8), **B2** (validé le 2026-12-11) tient : un commit à hooks est TOUJOURS une
question sauf en `unrestricted`, ni `sandboxed` ni un accord ne le libèrent, et la
question n'offre que `once`/`refuse`. La carte porte `hooks_sandboxed`. Caractère nul dans un argument (message,
branche) : refus lisible de `run_git`, pas un plantage. [choix] Instantané d'un dépôt = arbre de travail seulement :
l'index (que `git_add`, `git_commit`, `git_restore --staged` changent) n'y est pas (S3-2).

Résultat : texte court, `_meta["miaou/local"]` = `{"operation", "command", "repository",
"checkpoint", "mode"}` (`command` : argv complet, URL masquée pour un clone ; `mode` comme
pour les fichiers).

### Instantanés (AY-2, `checkpoints.py`)

Avant chaque écriture, dans le dépôt de chaque chemin touché (dépôt dont la racine de
travail est dans une racine) : instantané de l'arbre ENTIER par index temporaire
(`GIT_INDEX_FILE`, `read-tree HEAD`, `add -A`, `write-tree`, `commit-tree -p HEAD`,
`update-ref refs/miaou/checkpoints/<conversation>/<n>` en création seule) — index,
stash et HEAD de l'utilisateur intacts (testé à l'octet sur l'index). Filtres `clean`
de l'utilisateur gardés (Q8), fsmonitor et hooks neutralisés, interdits exclus de
`add -A`, identité fixe « MIAOU » (sans elle `commit-tree` échoue chez qui n'a pas de
`user.name`). Dédoublonné : même arbre que le dernier instantané de la conversation =
même ref. Hors dépôt, ou fichier **ignoré** par le dépôt (que l'instantané ne
couvrirait pas ; jugé aussi pour un fichier à créer) : copie de l'état antérieur (absent compris) sous
`<clone>/state/local/copies/<conversation>/<id>/` (`MIAOU_LOCAL_STATE_DIR` pour les
tests), dossiers 0700 et fichier créé 0600 puis mis au mode de l'original (relecture
S2-7 : la copie d'un `.env` 0600 restait 0644 trente jours ; sous Windows, ACL héritée
de `state/`). Un instantané impossible fait refuser l'écriture (« rien n'a été modifié »).
Un dépôt imbriqué non suivi SANS commit (un `git init` pas encore committé) faisait
échouer `add -A` en entier (« does not have a commit checked out ») : après cet échec
seulement, `_empty_nested` les relève (`ls-files -o` les rend en `chemin/`, HEAD
vérifié dans chacun) et l'ajout est refait en les excluant ; un dépôt imbriqué n'entre
de toute façon dans l'instantané que comme lien de commit.

Jeton (C7) : `v1.` + base64url d'une liste `{"git", "ref"}` / `{"copy"}`, opaque pour
MIAOU. `Checkpoints.restore(jeton)` le revalide entièrement (forme, ref sous
`refs/miaou/checkpoints/`, copie sous le dossier des copies, dépôt dans une racine,
chemins par la garde), prend d'abord un instantané de l'état présent (jeton `undo` :
la restauration se défait), puis remet l'arbre : fichiers apparus depuis supprimés
(hors `.git` et interdits), `read-tree` + `checkout-index -a -f` sur un index
temporaire dont les interdits ont été retirés (un interdit SUIVI y était, venu de
`read-tree HEAD`, et revenait à sa version committée, perdant sa valeur locale) ;
ignorés non touchés (S3). Exposée à MIAOU par `miaou_local_restore(mcp_server, jeton)`,
crochet que la méthode `miaou/local/restore` du proxy appelle (C10, `docs/proxy.md`) ;
refusée (`RestoreRefused`) si un dépôt ou un fichier visé est sous une racine plafonnée
en lecture seule. [choix]

Ménage (R3) : au démarrage de `build()` puis toutes les 24 h (fil démon), refs et
copies de plus de `checkpoint_days` supprimées ; au plus 200 instantanés (et 200
copies) par conversation et par dépôt, les plus anciens d'abord. Dépôts concernés :
ceux que le serveur a instantanés (`state/local/repos.json`).

### Shell (AY-3, `shell.py`, `sandbox*.py`, `confine.py`)

Outil `bash(command, cwd, timeout_s)` (E2) : `bash --noprofile --norc -c`, sans état
d'un appel à l'autre, stdin fermé, nouveau groupe de processus tué entier à l'échéance
ET quand bash rend la main (un `cmd &` oublié meurt ; un `setsid` survit, confiné).
`cwd` jugé par la garde (relatif avec une racine unique ; absent = la racine unique,
requis sinon). Délai 120 s par défaut, 600 s au plus, borné en silence. Sortie : code et
durée en tête, `[stdout]` et `[stderr]` décodés en UTF-8 avec remplacement, plafond
commun `READ_CAP` (moitié chacun quand les deux parlent), début et fin gardés, milieu
coupé ; la notice dit de rediriger vers un fichier d'une racine puis `read`. La lecture
des flux garde au plus 4 × `READ_CAP` octets en tête et en queue (rien n'est tenu en
mémoire au-delà). Mode effectif jugé sur la racine du `cwd` ; le bac à sable n'ouvre en
écriture, à une commande libre, que les racines où le shell serait libre à leur propre
mode effectif, et à une commande approuvée que les racines non plafonnées `read-only`
(relecture A3, « Racines écrivables » ci-dessous).

Environnement en liste blanche (`Shell.env`) : PATH du proxy moins ses entrées dans le
dossier du proxy (son `.venv`, illisible), `LANG`/`LC_*`, `TERM=dumb`, HOME/TMPDIR et
caches (uv, go, npm, clang, `XDG_CACHE_HOME`, `PYTHONPYCACHEPREFIX`) dans le dossier de
travail, `GIT_OPTIONAL_LOCKS=0` (un `git status` ne tente pas de réécrire l'index, refus
journalisé sinon), `GIT_TERMINAL_PROMPT=0`, pagers à `cat` ; réseau coupé : `UV_OFFLINE`,
`GOPROXY=off`, `npm_config_offline` pour échouer vite. Rien de l'environnement du proxy
n'est TRANSMIS, aucun agent SSH ; mais il reste LISIBLE ailleurs (relecture S3-2) : sous
macOS, `sysctl(KERN_PROCARGS2)` rend à une commande confinée l'environnement et la ligne
de commande de tout processus non Apple de l'utilisateur, proxy compris (aucune règle
Seatbelt ne le ferme, essayées : `process-info*`, `sysctl-read`, `sysctl*` ;
`process-info-pidinfo` tue `sandbox-exec`) ; sous Linux, `/proc/<pid>/cmdline` reste
lisible. Un secret du proxy (clef d'API, `${VAR}` de la config) se met donc dans
`config.jsonc`, pas dans l'environnement ni sur la ligne de commande. Relancer le proxy à
environnement purgé est un chantier à part. Dossier de travail : `<state>/work/<conversation>/{home,tmp,cache}`, 0700,
`os.utime` à chaque commande, supprimé au-delà de `checkpoint_days` (`Shell.prune`, au
démarrage).

**Politique** (`sandbox.Policy`, commune) : lecture ÉTROITE (E5, mesurée sur la
batterie de S2i/S2j) — système, racines, dossier de travail, dossiers d'outils
(`tool_dirs` : entrées du PATH sous `$HOME` hors dossier du proxy, `~/.local/share/uv`,
`~/.cargo`, `~/.rustup`, `~/.nvm`, `~/.pyenv`, `~/.volta`, `~/.bun`, `~/.deno`,
`~/.sdkman` s'ils existent, `read_paths`) ; fermés en lecture ET écriture dans tous les
modes : dossier du proxy, magasins d'identifiants (ceux de `fs` plus les identifiants
cargo/uv, `SANDBOX_EXTRA_CREDENTIALS`), `deny`. Aucun `.git` écrit (Q2/Q3) ; `git init`
et toute écriture git passent par les outils `git_*`.

**Lecture étroite : Linux seulement** (relecture S3-8, vérifié). Sous macOS, le profil ne
ferme en lecture que `$HOME` (rouvert pour les racines, le dossier de travail et les
outils) : le reste du disque reste lisible — `/private/tmp`, `/private/var/folders` (les
dossiers `T` et `C` de la session, scratchs et caches d'autres programmes), `/Volumes`
(disques externes, sauvegardes), `/Users/Shared` — et ce qu'une commande en lit est rendu
au modèle. Linux n'accorde que système, racines, dossier de travail et outils. Décidé
(2026-12-14) : fermer ces quatre-là sous macOS (hors dossiers de la session de la
commande) dans un lot ultérieur ; d'ici là, la limite est celle-ci.

Racines écrivables (relecture A3, AY-3-spec § 3 « au mode effectif ») : une commande
LIBRE (sans question) n'écrit que dans les racines où le shell serait libre lui aussi, à
LEUR mode effectif (mode de la conversation borné par leur plafond, `Shell._writable_roots`
→ `ShellPlan.writable` → `_policy(only=)`) ; les autres sont en lecture seule pour elle,
et le plan (carte, message) comme le résultat le disent. Avant, seul un plafond
`read-only` fermait une racine : `cwd` dans B (`unrestricted`) écrivait sans question
dans A (`ask`). Un accord « toujours » ne libère que la racine de son `cwd`. Une commande
APPROUVÉE garde toutes les racines que leur plafond permet (l'humain a vu la commande).
Sans bac à sable (Windows, étiquettes fixes), une commande qui serait libre devient une
question dès qu'une autre racine écrivable n'y serait pas libre (`ShellPlan.ask_reason`,
forcé par `_gate`). Même règle pour le commit à hooks confiné (`git_wrap(only=)`) : LIBRE
(`sandboxed`, `unrestricted`, accord), son hook n'écrit que dans les racines où ce commit
serait libre à leur mode effectif (`Shell.free_roots`, partagé avec `bash`) ; approuvé,
toutes celles que le plafond permet. Rien ne le dit dans le résultat : un hook qui écrit
ailleurs échoue, et sa sortie d'échec est rendue.

Dossier personnel (S3-10) : celui que le bac à sable ferme vient de `$HOME` (`Shell.home`). Si `realpath($HOME)` n'est pas le `pw_dir` du compte (ou si l'uid n'a pas d'entrée), `sandbox.detect` rend le bac à sable indisponible (`home_mismatch`, motif qui nomme les deux) : famille `shell` tombée (E8), commit à hooks non confiné donc en question (B2). Fermer les deux dossiers aurait touché l'ordre du profil Seatbelt, les ancêtres et `tool_dirs`, calculés sur un seul [décidé, 2026-12-14]. Les tests qui leurrent `HOME` patchent `sandbox.account_home`.

**macOS** (`sandbox_macos.profile`, `sandbox-exec -p`, ~8 ms) : `(allow default)`, `$HOME`
refusé en lecture puis rouvert (racines, travail, outils ; `file-read-metadata` sur
chaque ancêtre sous `$HOME`, sans quoi `realpath` échoue — mesuré avec uv ;
`~/.CFUserTextEncoding`), `(deny file-write*)` puis racines écrivables, travail, quelques
fichiers de `/dev` (`DEV_WRITABLE`, `/dev/fd`) ; terminaux des autres sessions
(`/dev/ttys*`…) fermés en lecture et écriture ; signaux limités au bac à sable (ni le
proxy ni un autre programme de l'utilisateur tués ou relancés) ; liste fermée (chaque
identifiant ET la cible de son lien) ; regex `/\.git(/|$)` (casse d'APFS comprise) sauf le FICHIER `.git` d'un
bucket du cache uv ; `(deny network*)`, ou réseau ouvert sans sockets unix hors
`mDNSResponder` ; `(deny mach-lookup)` + liste blanche de 13 services (Q4 : ni
LaunchServices, ni AppleEvents, ni trousseau — `open x.app` fermé ; ni cfprefsd, qui lit
et écrit les préférences de toute application pour le compte du client — `(deny
user-preference-write)` n'y fait rien, mesuré ; batterie de S2i/S2j inchangée sans
lui). `unrestricted` = grand ouvert moins la liste (lecture et écriture partout, `.git`,
liste fermée et racines fermées à cette commande exceptées — plafond `read-only`, ou,
pour une commande libre, racine où le shell ne serait pas libre (relecture A3)).
Refus observés (Q5, E7, `DenialWatcher`) : un `log stream` partagé, démarré avant la
première commande (attente de son en-tête : un refus d'avant n'y serait pas), lignes
attribuées par `getpgid` au groupe de la commande ; lignes d'un groupe pas encore
inscrit gardées 5 s et reprises à l'inscription ; fin attendue par un refus sentinelle
sur un fichier EXISTANT propre à l'attente (un chemin absent ne journalise rien :
ENOENT passe avant le bac à sable). **Non exhaustif** : mesuré, le noyau perd parfois
la moitié des refus d'une série, sans cause trouvée ; son silence ne prouve rien.
Bénins (xcrun, caches Darwin, `~/Library`) comptés à part, non rendus.

**Linux** (`sandbox_linux.build` + `confine.py`) : ruleset Landlock (ABI ≥ 4, noyau
6.7, x86_64 seulement) construit par le serveur, appliqué par un lanceur neuf `python
-I -S confine.py <fd> <réseau> -- bash…` (pas de `preexec_fn` dans un processus à fils ;
~14 ms), qui pose `NO_NEW_PRIVS`, `landlock_restrict_self`, puis le filtre seccomp
(`socket()` : `AF_INET`/`AF_INET6` en `SOCK_STREAM`, plus `SOCK_DGRAM` réseau ouvert ;
protocole 0 ou TCP en flux, 0 ou UDP en datagramme — MPTCP et SCTP échapperaient au
filtre TCP de Landlock ; tout autre domaine `EPERM`, `AF_UNIX` compris ; `setsid` et
`setpgid` `EPERM` — aucun processus ne quitte le groupe tué en fin de commande, ni ne
survit pour créer un dépôt après le parcours d'E10 ; `io_uring_setup` et x32 `EPERM` ;
autre architecture tuée ; signaux (O3) : `kill`, `tgkill`, `rt_sigqueueinfo`,
`rt_tgsigqueueinfo` vers le proxy, l'un de ses ancêtres (`protected_targets` : `/proc`
remonté jusqu'au PID 1 COMPRIS — uv, `supervise.sh`, le terminal ; sous Docker, uv est le
PID 1), l'un de leurs fils (`/proc/<pid>/task` : `kill` vers le TID d'un fil secondaire
signale tout le processus ; liste relevée au lancement, un fil créé ensuite n'y est pas,
et rien ne le ferme avant l'ABI 6), leur groupe ou `-1`
`EPERM` — seccomp lit la cible, un entier (32 bits bas) — ; `tkill` (vise un fil, ceux du
proxy compris) et `pidfd_send_signal` (un pidfd s'ouvre aussi par `/proc/<pid>`) `EPERM`
en entier ; programme assemblé par étiquettes, `confine._assemble`), et
`execv`. `/dev` accordé fichier par fichier (`DEV_FILES` : pas les pseudo-terminaux des
autres sessions). Limite : les AUTRES programmes de l'utilisateur restent signalables
avant l'ABI 6 de Landlock ; à l'ABI 6 (noyau 6.12), `LANDLOCK_SCOPE_SIGNAL` borne en plus
les signaux au domaine — code NON mesuré (noyau du banc de mesure : 6.8). Landlock n'a pas d'interdit : un dossier qui contient
un chemin fermé est DÉCOMPOSÉ (`_grant`) — chemin fermé sans aucun droit, ses ancêtres
en `READ_DIR` seul (les NOMS dessous restent listables, jamais le contenu [choix]) ;
`.git` (voie 2 de Q9) : ses ancêtres en lecture seule, ses frères en tous droits —
prix : à la racine d'un dépôt, créer ou supprimer est refusé, réécrire sur place passe.
Dépôts : voir « Dépôts sous les racines » plus bas ; un dépôt « bare » s'y ferme comme
un `.git`. Après la commande, un `.git` APPARU (E10, `git init` ou gitfile écrit à la
main, que Landlock ne sait pas empêcher) est supprimé et rendu en note et dans `blocked`
(suppression par descripteurs `O_NOFOLLOW`, qui ne suit pas un dossier remplacé par un
lien) ; fenêtre : il existe pendant la commande. TCP fermé par Landlock (aucun port accordé), ouvert avec
l'axe réseau. `unrestricted` = `sandboxed` + réseau (E6 (b) : « tout sauf la liste » ne
fermerait que les `.git` connus). Aucun refus observé (pas de journal sans root avant
6.15) : `reports_denials` faux, pas de `blocked` hors E10.

**Approbation** : même résolveur `_gate` ; question `once`/`conversation`/`refuse`
(`ApproveCommand`) ; message autoportant (commande, dossier, bac à sable et réseau,
portée de « défaire », avertissements) ; carte (E4) : `operation: "bash"`, `command`,
`cwd`, `mode`, `sandbox: {kind, network}`, `warnings` (consultatifs : sudo, commande
réseau, `.git`, chemin absolu hors racines et hors système — ils ne décident jamais),
`checkpoint_scope`, `choices`, et `words`/`min_prefix` (E13) quand un préfixe est
possible. Description de l'outil : la consigne D (E13) — sortie déjà coupée au milieu,
pas de `| tail`, `| head`, `2>&1`, `>/dev/null` ni `echo $?` —, mesurée au banc
(`measure-local-shell.mjs` de MIAOU) : divise par deux environ les suffixes parasites
qui fragmentent les accords, sans les éteindre ; pas dans la skill `local`.
Instantané (E11) : le dépôt du `cwd` seulement, hors `read-only` et hors racine plafonnée
`read-only`. Résultat : `_meta["miaou/local"]` = `operation`, `command`, `cwd`, `mode`
(effectif), `network` (`open`/`closed`), `exit_code` (`null` si tuée à l'échéance),
`checkpoint`, `repositories`, et `blocked`
(`{count, samples: [{operation, target}]}`, 5 au plus) seulement quand un refus est
observé — jamais `count: 0` (E7).

**Dépôts sous les racines** (`sandbox.prepare_scans`, `scan_repos`, les deux systèmes ;
E10, O1) : avant chaque commande, parcours `scandir` des racines écrivables, sans
descendre dans un dépôt ni suivre de lien, qui relève les `.git` et les dossiers de
forme « bare » (`HEAD` avec `objects` et `refs`, ou avec `commondir` : `paths.bare_form`,
casse ignorée, plus large que git — échoue fermé), chacun avec son identité
(périphérique, inode, et date de naissance là où le système la donne : un inode réutilisé
n'est pas le même dépôt). Un dépôt « bare » n'a pas de nom `.git` : la regex macOS et la
voie 2 ne le voyaient pas, et son `config`/ses hooks (`pre-receive` d'un miroir
`x.git`) s'exécutent chez l'utilisateur. Il est fermé en écriture (macOS : `(deny
file-write* (subpath …))`, plus chaque dossier ancêtre jusqu'à la racine en `(deny
file-write* (literal …))` — Seatbelt juge au chemin, et renommer un parent sortait le
dépôt de son `subpath` ; y créer reste permis, le renommer ou en changer les droits non,
mesuré ; Linux : voie 2, attachée aux inodes). La racine elle-même est parcourue :
`git init --bare .` en fait un dépôt. Parcours borné à `SCAN_CAP` = 1 000 000
entrées par racine (mesuré : ~0,6 ms par millier d'entrées, cache chaud, Mac et Linux,
soit ~1,2 s par commande au plafond, parcours d'après compris) ; au-delà, la racine
sort des racines écrivables pour la commande (dit au modèle) [choix, échoue fermé] ; de
même si le parcours d'avant rencontre un dossier illisible (un dépôt pourrait s'y cacher,
que la commande rouvrirait). Le parcours d'après, lui, rend lisible au serveur un dossier
que la commande a fermé (`chmod 000`, `chflags uchg`), puis le relit : sinon le dépôt créé
dessous lui échappait. Les dossiers de travail (`work_base`) ne sont parcourus ni avant ni
après (`scan_repos(skip=…)`) : quand l'état du proxy est sous une racine (clone du proxy
dans un dossier servi), un dépôt y est permis à la commande, et uv pose un `.git` vide
dans son cache de sdists, défait à chaque `uv run` avant ce saut (mesuré, « dépôt
défait » sur chaque commande).
Après la commande, le même parcours (refait sans plafond s'il déborde) trouve les
dépôts APPARUS, jugés à l'identité et non au chemin (un dossier parent renommé, permis
sous macOS, déplace un dépôt sans en créer un : le juger au chemin le supprimait) : un
`.git` est supprimé (Linux ; macOS ne le laisse pas créer), un « bare » perd `HEAD` et
`commondir` (`neutralize_bare` : git ne le reconnaît plus, et le reste du dossier, qui
peut porter des fichiers de l'utilisateur nommés `objects` ou `refs`, est gardé).
Avant de défaire, chaque dossier traversé et chaque entrée supprimée sont rendus
au serveur (`u+rwx`, et drapeaux `chflags` retirés sous macOS : `chmod 000`, `chmod 555`
ou `chflags uchg` posés par la commande empêchaient de défaire), toujours par
descripteurs, sans suivre de lien. Une entrée dont le `lstat` échoue a une identité
propre à son chemin, jamais partagée. Note « Dépôt git créé par la commande, défait » et
`blocked` (`git-dir-created`). Un lien symbolique d'une racine vers les dossiers de
travail (où la commande peut créer un dépôt : un `cd` de l'utilisateur par ce lien le
trouverait) est retiré, avec la note « Lien vers le dossier de travail retiré des
racines » et `blocked` (`link-to-workdir`). Le même retour en arrière suit un commit à
hooks confiné (`Shell.git_wrap`) : un hook peut créer un dépôt comme une commande. Parade
recommandée à l'utilisateur, qui couvre aussi les dépôts piégés reçus d'ailleurs :
`git config --global safe.bareRepository explicit` (git ne découvre plus de dépôt
« bare » sans `--git-dir`). Limite : en `unrestricted` macOS, un dépôt « bare » HORS des
racines n'est pas connu, donc pas fermé.

**Survivants (macOS, relecture S3-3).** Un processus qui fait `setsid` (double `fork`,
descripteurs fermés) survit à la commande : Linux le refuse (seccomp), Windows tue le
Job, macOS n'a rien d'équivalent. Il agit APRÈS le parcours d'après ; la commande
suivante le prenait pour un dépôt de l'utilisateur, fermé mais jamais neutralisé. Deux
remparts. (1) Le profil refuse de CRÉER un nom `HEAD` ou `commondir` (casse ignorée, par
classes `[Hh]…` : `sandbox_macos.BARE_NAMES`) sous une racine écrivable, hors du dossier
de travail de la conversation (`require-not (subpath …)`) : création directe, `mkdir`,
renommage, lien physique ou symbolique, `git init --bare` refusés (mesuré) ; un
`ORIG_HEAD`, un `notHEAD`, un `HEAD` dans le dossier de travail restent permis, et le
`.git` d'un commit confiné est rouvert plus bas (`GIT_FILES`). Sous macOS, un dépôt
« bare » ne se crée donc plus du tout sous une racine : refus `file-write-create` dans
`blocked` au lieu de « défait ». (2) Seatbelt juge le chemin renommé, pas son contenu :
un dépôt construit dans le dossier de travail (permis) puis DÉPLACÉ sous une racine
passait. Le serveur relève les identités des dépôts (`.git`, « bare ») du dossier de
travail de la conversation à la fin de chaque commande (et de chaque commit à hooks
confiné) et au début de la suivante (`Shell.note_work`, `sandbox.repo_identities`),
par conversation, en mémoire seulement, sans rien oublier d'un relevé à l'autre (un
dépôt déplacé n'est plus dans le dossier). Avant chaque commande, un dépôt d'une racine
dont l'identité figure dans un relevé, de toute conversation, y a été déplacé : défait
comme un dépôt apparu (`sandbox.moved_in`, `Shell.moved_from_work`), note « Dépôt git
venu du dossier de travail sous une racine depuis la commande précédente, défait »,
`blocked` `git-dir-created` (même genre pour MIAOU). Jamais un dépôt de l'utilisateur :
il n'est pas passé par un dossier de travail (testé). Relevé et repérage sous macOS
SEULEMENT (seconde relecture, n° 13) : ailleurs il n'y a pas de survivant, et ext4
réutilise les inodes (mesuré : un dossier supprimé puis recréé reprend son
inode 200 fois sur 200) — un `.git` de l'utilisateur qui reprenait l'inode d'un dépôt
supprimé du dossier de travail était défait ; APFS ne réutilise pas d'inode, et
l'identité y porte la date de naissance. Coût : un parcours du dossier de
travail de plus, deux fois par commande (mesuré : 0,3 s sur un cache uv de 2,8 Gio). (3)
Seconde relecture, n° 4 : un survivant qui ATTEND la fin de la commande pour construire
puis déplacer n'était vu par aucun relevé. Les survivants sont désormais tués à la fin de
la commande (et du commit à hooks confiné), avant le parcours d'après et le relevé : le
profil refuse la lecture d'un fichier propre à la commande (`sandbox_macos.Mark`, sous
`state/…/marks/`) et permet celle d'un témoin voisin ; `sandbox_check` désigne les
processus sous CE profil (marque refusée ET témoin permis, même uid, démarrés après la
marque), tués tour après tour jusqu'à un tour vide (`kill_marked`, `Shell.end_survivors`),
avec une note au modèle. Le témoin n'est pas optionnel : un processus d'une autre
application sous un profil `deny default` se voit refuser la marque aussi (sans témoin,
~300 processus de la session tués, mesuré à nos dépens) ; un chemin absent répond
« refusé » même hors bac à sable, d'où rien de tué si marque ou témoin manquent. Sous
arm64, `sandbox_check` est variadique : ctypes y passe le chemin après cinq entiers de
bourrage. Effet : un démon lancé par une commande (`nohup`, `setsid`, serveur de build)
ne lui survit plus, comme sous Linux et Windows. Limite restante : un redémarrage du
serveur pendant qu'un survivant tourne (sa marque est perdue) ; les remparts (1) et (2)
tiennent toujours.

### Shell sous Windows (AY-4, `sandbox_windows.py`)

Pas de bac à sable (AppContainer ne démarre pas Git Bash ; un processus Low lit tout) :
`status.sandbox.available` faux, `kind` null, `fallback: "integrity-levels"`, `reason`
« Windows : pas de bac à sable ; chaque commande est approuvée, sauf en
`unrestricted` et sous un accord « toujours », et n'écrit que dans les racines, les dossiers de travail et les dossiers que Windows laisse en intégrité basse ; lecture et réseau ouverts » (relecture S4-10 : « ne peut pas écrire hors des racines » était faux — `LocalLow` et `%TEMP%\Low` sont Low par défaut, non mesuré ici, et les dossiers de travail de toutes les conversations le sont). Ce qui tient lieu de filet, sous
l'approbation :

- **Grille** (F2, `modes._SHELL_NO_SANDBOX`, `decide(no_sandbox=True)`) : `read-only`
  refusé (refus qui nomme le mode et la raison : rien n'empêcherait la commande
  d'écrire ; vaut aussi pour une racine plafonnée `read-only`), `ask`, `accept-edits` et
  `sandboxed` approuvés (`sandboxed` vaut `accept-edits`, AY-g), `unrestricted` libre.
  Accords « toujours » exacts et par préfixe gardés (F3 (e)) ; sous Windows ils
  exécutent sans question ce que le modèle écrit dans le projet, réseau et identifiants
  compris — MIAOU l'écrit à côté du choix (AY-4b). Réseau toujours ouvert : la carte
  et le `_meta` disent `network: "open"`, un accord donné réseau coupé ne vaut pas.
  B2 inchangé : un commit à hooks reste une question hors `unrestricted`, hooks non
  confinés (`runner` reste None ; le shell a son propre `Shell`).
- **Lanceur** (§ 2, `Proc`) : Git Bash `<Git>\usr\bin\bash.exe` (pas `bin\bash.exe`,
  qui relance le premier), `CreateProcessAsUserW` avec un jeton restreint étiqueté Low
  (S-1-16-4096) — `CreateRestrictedToken(DISABLE_MAX_PRIVILEGE)` : seul
  `SeChangeNotifyPrivilege` reste, même sous un proxy lancé élevé (relecture S4-4 ; les
  groupes, Administrateurs compris, ne sont pas retirés) —, `CREATE_SUSPENDED`, tubes et `NUL` hérités par liste explicite
  (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`), assignation au Job Object
  (`KILL_ON_JOB_CLOSE`), puis `ResumeThread` : aucun descendant ne naît hors du Job
  [choix : lancement suspendu plutôt que `JOB_LIST`, écart nul mesuré, M-a]. Dans TOUS
  les modes, `unrestricted` compris (F2 (ii) : le code et le `state/` du proxy restent
  protégés en écriture ; une commande qui écrit hors racine — `npm -g`, `uv tool
  install`, `~/.gitconfig` — échoue, alors que sur Mac elle passe). Arrêt :
  `TerminateJobObject` à l'échéance comme à la fin de bash, PUIS les tubes (fermer un
  tube qu'un descendant tient bloque sous Windows). Échec du jeton, du Job ou de la
  création : la commande est refusée, rien n'a tourné (le processus suspendu est tué
  avant de reprendre), jamais de relance sans Job ni en Medium (F9). Environnement : la
  liste blanche d'AY-3, plus les variables système que Git Bash, git et uv exigent
  (`SystemRoot`, `ComSpec`, `PATHEXT`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`,
  `ProgramFiles`…, les vrais dossiers : uv et git y LISENT leur config, l'écriture y est
  refusée par le filet), `HOME`, `TMP`, `TEMP`, `TMPDIR` = dossier de travail (Git Bash y
  monte `/tmp`), `usr\bin`, `mingw64\bin` et `cmd` de Git en tête du PATH. ~50-60 ms
  par lancement (M-a). La commande passe par la variable `MIAOU_LOCAL_COMMAND`
  (`bash -c 'export -n …; eval "$MIAOU_LOCAL_COMMAND"'`), jamais par la ligne de
  commande : le runtime MSYS de Git Bash la redécoupe à sa façon (mesuré : apostrophes
  avalées, `{a,b}` et `*` développés, `\\` réduit entre guillemets), et l'exécuté
  différerait de l'approuvé. La variable n'est pas exportée aux programmes lancés.
- **Copie privée de Git** (`PrivateGit`, essai réel du 2026-12-14) : le runtime MSYS
  ouvre ou crée un répertoire d'objets GLOBAL nommé d'après son installation
  (`\BaseNamedObjects\msys-2.0S5-<clef>`). Créé par un processus Medium — le Git Bash
  ordinaire de l'utilisateur, `scripts/supervise.sh` compris —, il est fermé au Low :
  un bash Low de la même installation meurt au démarrage (0xC0000142, stderr
  `NtCreateDirectoryObject(...): 0xC0000022`), et ce pour TOUTE commande tant qu'un tel
  programme tourne sur la machine, quelle que soit la session. Les mesures d'AY-4
  passaient faute de Git Bash ouvert. Le serveur lance donc le bash d'une COPIE de
  l'installation de Git (clef distincte, espace d'objets à elle, créé Low par la
  première commande ; mesuré : code 0 pendant qu'un Git Bash Medium tourne). Copie
  entière, `mingw64` compris, et non `usr` seul : git lance hooks et outils (`sh`,
  `ssh`, `perl`) depuis sa propre installation [choix]. Environ 400 Mo, ~11 s, faite en
  tâche de fond au démarrage, commande refusée pendant (« copie privée de Git en cours
  de préparation ») ; sous `%LOCALAPPDATA%\miaou-local\git-low\<clef>` — lisible des
  commandes (Low lit le Medium), pas écrivable —, partagée par les clones et les suites
  de tests du compte, surchargeable par `MIAOU_LOCAL_GIT_COPY_DIR` [choix]. Clef =
  empreinte de `usr\bin\msys-2.0.dll` ET de `mingw64\bin\git.exe` (relecture S4-7 :
  une mise à jour de git seul gardait la clef) : une mise à jour de Git refait la copie.
  Ménage : seules les copies FINIES d'autres clefs (nom de clef + marque) et les copies
  partielles (`<clef>.partial-…`) de plus d'une heure sont effacées ; rien d'autre du
  dossier n'est touché (relecture S4-5 : tout le reste partait, fichiers de
  l'utilisateur compris sous un `MIAOU_LOCAL_GIT_COPY_DIR` à lui). Copie
  préparée sous un nom propre au processus ET à l'instance (S4-8 : deux entrées `local`
  du même proxy) puis renommée, marque `.miaou-complete`
  écrite avant : une copie sans marque n'est jamais utilisée ; deux processus qui la
  préparent ensemble gardent celle qui a fini la première. Renommage final refusé
  (WinError 5, constaté le 2026-12-16 sur un poste d'entreprise : copie complète, un
  antivirus tient encore des exécutables à peine écrits) : quatre nouveaux essais espacés
  (`_PUBLISH_DELAYS`, ~7,5 s), puis la copie sert sous son nom partiel ; un démarrage
  suivant reprend sur place, sans recopier ni renommer, une copie partielle COMPLÈTE de
  la clef dont la marque a plus de `_ADOPT_AFTER_S` (60 s : son auteur a fini ses
  essais) — jamais renommée, un autre proxy peut s'en servir —, et le ménage la garde
  (celles d'autres clefs partent). Copie interrompue : nom partiel effacé aussitôt.
  Avant, le renommage refusé faisait servir le bash d'origine, bloqué par tout Git Bash
  ouvert, `supervise.sh` compris. PATH : `usr\bin`,
  `mingw64\bin` et `cmd` de la COPIE, et aucun dossier de l'installation d'origine (un
  outil MSYS d'origine buterait sur le même objet). Copie en échec : bash d'origine, et
  un démarrage bloqué est reconnu après coup (`msys_blocked` : code 0xC0000142 et ce
  stderr) et rendu en refus qui dit la cause (`msys_blocked_message` : l'échec de la
  copie et son motif d'abord, s'il y en a un), jamais en code brut.
  Non mesuré : session interactive (mesuré en SSH, où l'objet est le même, global).
- **Étiquettes** (F5, `LabelBook`) : un processus Low n'écrit que dans un objet étiqueté
  Low. Sont étiquetées Low `(OI)(CI)` les racines écrivables (plafond au-dessus de
  `read-only`) quand la famille `shell` est active, et le dossier de TOUS les dossiers de
  travail (`<state>/work`, Low explicite [choix : pas Untrusted, Git Bash n'y démarre pas
  de toute façon, M-f]). **Modification DURABLE de l'arbre de l'utilisateur** : tout
  processus Low du poste (navigateur en mode protégé, lecteur PDF) peut écrire dans une
  racine étiquetée ; `status.sandbox.labeled` liste les racines étiquetées par le serveur
  (pose finie ; une racine déjà Low avant nous n'y figure pas). Inventaire
  `state/local/labels.json` (`roots` : `posing` / `done` / `removing` ; `medium` ; `work`),
  écrit AVANT chaque pose et chaque retrait : un arrêt brutal laisse une entrée reprise au
  démarrage suivant. Pose quand la racine apparaît dans la config avec la famille `shell`
  et un plafond écrivable ; retrait au démarrage qui constate qu'elle en est sortie
  (racine retirée, plafond passé à `read-only`, famille coupée — dossier de travail et
  Medium posés sous elle compris ; entrée `local` désactivée ou retirée : le PROXY, au
  démarrage, quand aucun serveur `local` n'a démarré, retire tout ce que l'inventaire dit
  posé, `local_ext.release_orphan_labels` → `mcp_local.remove_orphan_labels`, relecture
  S4-9) ; on ne retire que ce que l'inventaire dit posé par
  nous ; une racine déjà Low avant nous n'est jamais touchée ; inventaire illisible : mis
  de côté (`labels.json.bad-<date>`), rien retiré. Inventaire VERROUILLÉ (`labels.json.lock`,
  `hold_inventory` : `msvcrt.locking`, `flock` ailleurs ; seconde relecture n° 12) par l'entrée
  `local` qui l'utilise, tant que le processus vit, et par le ménage d'un proxy sans entrée
  `local` le temps du ménage : un AUTRE proxy du même état (suite de tests, proxy de test
  du même clone) ne retire plus les étiquettes du proxy en service ; s'il a lui-même une
  entrée `local`, il ne pose rien et refuse toute commande (« étiquettes non gérées (…
  autre proxy …) »). Deux entrées `local` d'un même proxy partagent toujours l'inventaire
  (accepté, 2026-12-15). Pose et retrait en tâche de fond (~15 s
  pour 100 000 fichiers, M-b) : le démarrage n'attend pas, `bash` est refusé dans la
  racine pendant la pose (« étiquetage en cours »), et partout tant que le dossier de
  travail n'est pas étiqueté. Une étiquette héritée disparaît au retrait (fichiers créés
  par une commande compris, M-b) : aucun résidu. Dossiers protégés sous une racine
  étiquetée — clone du proxy, `%APPDATA%`, `%LOCALAPPDATA%`, `~/.ssh`, `~/.gnupg`, et le
  dossier d'état du serveur (`MIAOU_LOCAL_STATE_DIR` peut le placer hors du clone : une
  commande réécrirait sinon `labels.json`) : Medium explicite (inscrit dans l'inventaire
  avant la pose ; reposé AVANT chaque commande, pour un dossier apparu depuis le
  démarrage ; un échec refuse TOUTE commande, une commande lancée dans une autre racine
  pouvant écrire dans la sienne). Dossier protégé ABSENT sous une racine : créé vide puis
  Medium, au démarrage et avant chaque commande (relecture S4-1 : créé par la commande, il
  héritait la Low et gardait ce qu'elle y avait écrit — `~/.ssh/config` à `ProxyCommand` —,
  le Medium n'étant posé qu'après elle) ; effet visible : un `~/.ssh` vide apparaît quand le
  profil est une racine. `~/.ssh` et `~/.gnupg` par leur NOM et par leur CIBLE (S4-3) : un
  lien (jonction, lien symbolique) reçoit le Medium sur lui-même, sans propagation —
  `SetNamedSecurityInfoW` ne suit pas le lien, mesuré sur les deux le 2026-12-14 —, et le
  handle ci-dessous l'empêche d'être retiré ou remplacé ; sa cible n'est étiquetée que si
  elle est elle-même sous une racine. Cible illisible — jonction non approuvée en session
  SSH, `realpath` lève WinError 448 (RedirectionTrust) — : le NOM seul est gardé
  (`paths.realpath_or_name`, dans `windows_protected`, `default_denied` et
  `closed_paths`) ; le serveur ne démarrait plus, alors qu'une commande ou un outil de la
  même session ne peut pas davantage traverser la jonction (mesuré sous Windows le
  2026-12-15). Puis le dossier de travail
  repasse Low explicite (posé après, il l'emporte quand l'état du proxy est sous une
  racine). Limite : plusieurs entrées `local` sous Windows partagent `state/local/` et
  donc l'inventaire ; la sortie d'une racine d'une entrée est jugée sur les racines de
  l'entrée qui démarre [choix, à revoir si le cas se présente].
- **`.git` et dossiers protégés pendant la commande** (F5 (ii), F6 (b''),
  `Shell.windows_protect`) : le parcours d'avant commande d'AY-3 (`prepare_scans`) relève
  chaque `.git` (dossier ou fichier de worktree) et chaque dépôt « bare » sous les
  racines écrivables (nom `.git` jugé sans égard à la casse : `.GIT` ouvre `.git` sur NTFS ; un
  `.git` jonction ou lien refuse la commande : étiquette et handle fermeraient le lien
  seul, pas la cible que git suit) ; chacun reçoit une étiquette Medium explicite (son contenu n'est plus
  ni écrit, ni effacé, ni lié par un lien physique) ET est tenu par un handle du serveur
  ouvert en lecture (`0x81` : un handle aux seuls attributs n'entre pas dans le contrôle de
  partage) sans `FILE_SHARE_DELETE`, de même que chaque dossier protégé sous une racine
  écrivable, jusqu'à la fin de la commande : ni lui ni aucun de ses ancêtres ne se
  renomme (un Medium explicite seul ne fermait que le contenu : renommé depuis le parent
  Low, `.git` remplacé par une copie piégée, M-b). Mesuré M-g : 0/9 attaques, git de
  l'utilisateur non gêné, ~40 ms pour 1 000 dépôts. Tout échec de la pose ou du handle
  refuse la commande. Racine au parcours coupé (`SCAN_CAP`, dossier illisible) : commande
  refusée DANS cette racine avec la cause (« trop d'entrées ou dossier illisible ; les
  dépôts git n'ont pas pu être tous protégés », F10) ; les autres racines restent
  utilisables — limite : une commande lancée dans une autre racine peut écrire dans la
  racine coupée, ses `.git` non tenus. Dépôt NEUF créé par la commande (`git init`,
  « bare ») : supprimé après coup comme sous Linux (E10, `git-dir-created`), par chemins
  (pas de `dir_fd` sous Windows) sans traverser de jonction ni de lien, la commande
  morte, `HEAD`, `commondir`, `config` et `hooks` d'abord (si la suite échoue — arbre trop
  profond, chemin trop long —, il ne reste pas un dépôt) ; **trou non fermé** : il existe pendant la commande, et un éditeur qui surveille
  la racine (VS Code) peut y lancer `git status`, donc son `core.fsmonitor`, avant la fin.
  Le filet protège des accidents, pas d'une commande délibérément hostile dans ce cas.
  Une jonction est un lien pour le parcours (jamais traversée). **Limite non mesurée**
  (relecture S4-2) : tout point d'analyse l'est aussi, y compris les fichiers et dossiers
  « à la demande » de OneDrive (points d'analyse cloud, pas des liens) ; un `.git` sous un
  tel dossier n'est alors ni trouvé, ni étiqueté, ni tenu. Faute d'un vrai OneDrive sur
  le poste de test, rien n'est changé : ne pas servir comme racine un dossier synchronisé
  par OneDrive (un fichier rapatrié garde-t-il son point d'analyse ? non mesuré).
- **Textes** (F8) : instructions et description de `bash` en variante Windows (Git Bash,
  approuvée selon le réglage, écriture limitée aux racines, aux dossiers de travail et aux
  dossiers que Windows laisse en intégrité basse (S4-10), aucun dépôt modifiable,
  réseau ouvert, `/c/…` et `C:/…` équivalents) ; rien ne dit au modèle que les
  identifiants sont lisibles [choix] ; skill `local` neutre plus une puce Windows. Carte
  et message de la question : `sandbox: {kind: null, network: "open", fallback:
  "integrity-levels"}`, et la phrase « Aucun bac à sable : la commande a tes droits en
  lecture, réseau compris ; elle n'écrit que dans les racines, les dossiers de travail et
  les dossiers que Windows laisse en intégrité basse. » (S4-10)
- **Tests** : `tests/test_local_windows.py`, purs partout ; chaque fermeture rejouée sous
  Windows (sautées ailleurs). Sous SSH, `uv run` échoue sur les jonctions (artefact de la
  session, R1) : vérifié en interactif.

## `servers/mcp_docs/` — extraction de documents (port 8771)

> **Obsolète, désactivé par défaut.** MIAOU ouvre désormais ces cinq formats
> lui-même (zip, PDF, Excel, Word, PowerPoint), sans serveur. Ce serveur reste en
> place et intact pour un seul usage, qui reste réel : le travail **hors
> connexion**, l'ouverture native de MIAOU téléchargeant ses moteurs depuis un CDN.
> `config.defaults.jsonc` porte `disabled: true` sur son entrée `docs` ; le retirer
> suffit à le réveiller. Rien n'a été supprimé ici — ne pas « faire le ménage »
> dans ce package au motif qu'il ne sert plus par défaut. Détail et raisons dans
> le README (section « `mcp_docs` : obsolète, mais conservé pour le
> hors-connexion »).

Serveur d'extraction (lecture seule, pas de génération/modification) pour PDF, Office
(docx/xlsx/pptx) et Zip. Conçu autour d'un cache de session côté serveur (répertoire
`<workdir>/<session_id>/`, `session_id` = id de conversation MIAOU) et de lectures
paginées : jamais le document entier en un seul appel.

Organisé en package plutôt qu'en fichier plat (module trop volumineux sinon), comme
`mcp_web/` :

```
servers/mcp_docs/
├── __init__.py    # serveur MCP (MCPServer) + définition des outils (docs__*)
├── __main__.py     # point d'entrée `python -m mcp_docs` / `uv run servers/mcp_docs`
├── session.py      # sessions, sanitization, matérialisation, contrat REF_UNKNOWN
├── formats.py      # détection de type + parsers pdf/docx/xlsx/pptx/zip
└── search.py       # logique pure de recherche (fold, parse_query, match_unit, make_snippet,
                     # render_results) — aucune dépendance à une lib de parsing de document,
                     # testable en isolation sans fixture binaire
```

Cinq outils exposés (préfixés `docs__` par le proxy) :

| Outil | Rôle |
|---|---|
| `drop_session(session_id)` | Supprime le cache d'une session (nettoyage sur suppression de conversation MIAOU) |
| `list(ref, path?, session_id?, content_b64?, filename?)` | Structure du document sans contenu (pages/feuilles/slides/entrées zip) |
| `read(ref, path?, selector?, char_start?, char_end?, line_start?, line_end?, session_id?, content_b64?, filename?)` | Extrait borné (plage de pages/lignes/slides), plafonné par `MIAOU_DOCS_READ_CAP` ; plage char/ligne pour paginer une unité au-delà du cap |
| `search(ref, query, path?, session_id?, content_b64?, filename?)` | Recherche de texte groupée par unité (page/feuille/slide/membre zip), plafonnée par `MIAOU_DOCS_SEARCH_CAP` |
| `extract(ref, path, session_id?, content_b64?, filename?)` | Transfère le texte **intégral** d'un membre texte de zip au client, **sans READ_CAP** (voir exception ci-dessous) ; membre structuré (docx/xlsx/pptx/pdf/zip imbriqué) refusé, orienté vers `read`/`list` |

Signature commune inflatable : `ref: str, content_b64: str | None = None, session_id: str
| None = None` sur `list`/`read`/`search`/`extract` — obligatoire pour la détection de
capability du dispatcher MIAOU (cf. `docs/miaou-contract.md`). `drop_session` n'a
volontairement pas `ref` : le hook client reste inerte dessus.

**Exception `extract` — membre complet, transfert pas contexte.** `extract` est le SEUL
outil `docs__` qui renvoie un membre en entier sans le borner par `MIAOU_DOCS_READ_CAP`.
Ce n'est pas une brèche du cap : `READ_CAP` borne ce qui entre dans le **contexte du
modèle**, pas ce **transfert**. Les octets partent en `resource.blob` (mimeType textuel)
via le canal `content_b64` vers le client MIAOU, qui les matérialise en ressource `res_…`
de classe `inline` — jamais restitués au modèle en tool result. Le modèle reçoit seulement
un handle, qu'il passe ensuite à `js__eval(handle, code)` pour compter/filtrer/agréger sur
le membre complet sans jamais payer son poids en tokens. `path` est obligatoire (le membre
précis à extraire) ; un `ref` qui n'est pas une archive, ou un membre structuré
(pdf/docx/xlsx/pptx/zip imbriqué), est refusé avec un message orientant vers `read`/`list`.
Mêmes gardes zip que `read` (zip-slip, chiffrement, taille en flux).

`extract` ne déclare **ni** `char_start`/`line_start` **ni** `query` : côté MIAOU, la
sélection applicative de l'outil de lecture de contenu (`findDocsInflationTool` /
`_declaresContentReadSignature`, cf. `docs/mcp.md` point 14 du repo client) exige la
signature de pagination (`char_start`/`line_start`) — `extract` n'y répond pas et n'est
donc jamais pris à tort pour l'outil de lecture par ce chemin sans-modèle, exactement
comme `search` (écarté par son `query`). C'est le **modèle** qui appelle `extract`
nommément ; le hook d'inflation (`toolDeclaresAttachmentInflation`) ne vérifie que
`ref`+`content_b64`, tous deux présents.

`search` : requête en ET implicite (termes espacés) + `"phrase exacte"` entre guillemets,
insensible casse/accents (fold Unicode NFKD + mapping manuel des ligatures œ/æ, non
décomposées par NFKD seul). Pas d'opérateurs OU/NON/parenthèses (YAGNI, le modèle compose
plusieurs appels). Un guillemet non fermé n'est pas une erreur : le reste de la requête
retombe en termes normaux. Une phrase exacte ne matche pas à cheval sur deux unités.
Granularité par format : page (pdf), slide (pptx), cellule `Feuille!Coord` (xlsx — balaie
toutes les lignes, n'hérite pas du cap de lignes de `read`), section heading (docx — texte
hors-section et docs sans heading utilisent les labels spéciaux `(préambule)`/`(corps)`,
tables sous `(tableaux)`, round-trip partiel assumé), membre de zip (texte brut
uniquement — un membre reconnu comme document structuré, chiffré ou binaire est ignoré et
listé en note finale des zones aveugles, pas de dispatch récursif contrairement à `read`).
Chaque label de résultat est réutilisable tel quel comme selector `read` (ou `path` pour
un membre de zip). Sans `path` sur une archive, `search` balaie tous ses membres texte ;
avec `path`, restreint à ce seul membre.

Le balayage d'archive sans `path` est borné par deux budgets **globaux**, en plus du garde
par membre (`MIAOU_DOCS_MAX_UNZIP_MB`) : un cumul décompressé (`MIAOU_DOCS_MAX_UNZIP_MB`
réutilisé comme budget **total** du balayage) et un temps d'exécution
(`MIAOU_DOCS_SCAN_TIMEOUT_S`, défaut 30 s) — sans eux, une archive de N membres chacun
juste sous la limite individuelle reste balayée en entier (zip-bomb par accumulation).
Dépassement = arrêt **propre**, pas une erreur : les résultats déjà trouvés sont renvoyés,
et la note finale des zones aveugles nomme le budget dépassé et **tous** les membres non
couverts. `read`/`extract` ciblés (un seul membre) ne sont pas concernés : leur garde par
membre suffit.

**Locales des headings docx** — la granularité `search`/`list`/`read` par section repose sur
le **nom d'affichage** du style de paragraphe (`_HEADING_RE` dans `formats.py`), pas sur le
`styleId` OOXML `Heading1` (invariant par locale, mais absent d'un style créé à la main ou
hérité d'un gabarit localisé). Locales reconnues : anglais (`Heading N`), français
(`Titre N`), allemand (`Überschrift N`), espagnol (`Título N`), italien (`Titolo N`). Le
motif est ancré et exige le numéro — en fr/es/it, le style *Title* (distinct de *Heading 1*)
s'appelle `Titre`/`Título`/`Titolo` **sans** numéro et n'est donc pas pris pour un heading.
Un docx dans une autre locale, ou dont les styles ont été renommés, est traité comme sans
structure de heading (labels `(préambule)`/`(corps)`) : limitation documentée, pas un bug.

`read` — plage char/ligne : `char_start`/`char_end` (offset caractère, `char_start`
obligatoire) OU `line_start`/`line_end` (numéro de ligne 1-indexé inclusif, `line_start`
obligatoire), les deux modes mutuellement exclusifs. La plage porte sur le **texte que
`read` produit déjà** pour l'unité sélectionnée (donc combinable avec `selector` : « lignes
500-800 de la page 3 ») — pas sur un flux global fabriqué, ce qui garde la sémantique
déterministe. Chaque appel reste plafonné à `MIAOU_DOCS_READ_CAP` : la plage déplace une
fenêtre glissante (la notice annonce l'offset suivant), elle ne lève pas le cap. Sert à lire
une unité volumineuse (grande page/section) au-delà de 20k caractères en plusieurs appels.
Formats concernés : pdf, docx, pptx, membre zip texte brut (et membre imbriqué structuré,
plage transmise au dispatch récursif). **xlsx exclu** (grille sans flux texte naturel :
rejet explicite, garder son selector `Feuille!A1:C10`). Sur un pdf/pptx la plage porte sur
le body rendu, en-tête `--- Page N ---`/`--- Slide N ---` compris.

Détection de type : le contrat client ne transmet pas le nom de fichier d'origine à ce
jour, donc `filename` (optionnel, pour extension) retombe sur les magic bytes en son
absence (`%PDF`, `PK\x03\x04` puis sniff des dossiers internes `word/`/`xl/`/`ppt/` pour
distinguer docx/xlsx/pptx d'un zip brut). `path` (sur `read` et `list`) adresse un membre
de zip par chemin : texte brut si le membre n'est pas reconnu comme document structuré,
sinon dispatch récursif (`read`/`list` du format détecté sur les octets extraits en
mémoire, sans matérialisation disque) — un membre docx/xlsx/pptx/pdf dans un zip est donc
lisible/listable comme un document imbriqué, borné à **un seul niveau** d'imbrication
(un zip contenant un zip contenant un docx reste signalé, non extrait, pour borner la
récursion et le coût de parsing cumulé). Un membre imbriqué reconnu est en plus soumis à
`MIAOU_DOCS_MAX_FILE_MB` (pas seulement `MAX_UNZIP_MB`) avant parsing par une lib lourde.
Un PDF sans texte extractible (scan) renvoie une note explicite, pas d'OCR en v1. Un
attachement texte brut (kind `inconnu`, hors pdf/docx/xlsx/pptx/zip) ne transite jamais
par `mcp_docs` : MIAOU inline ce type de fichier côté client.

**Sécurité archives (zip)** — non négociable même en contexte mono-utilisateur (coût
trivial, échec = dommage filesystem) :

- Zip-slip : tout chemin de membre absolu ou contenant `..` est rejeté avant extraction
  (`read`), mais reste visible dans `list` avec l'annotation « chemin suspect ».
- Taille : garde sur `ZipInfo.file_size` (en-tête) puis contrôle réel en flux (les
  en-têtes peuvent mentir) — `zipfile` lève aussi nativement `BadZipFile` sur incohérence
  CRC, convertie en erreur claire plutôt que de fuiter l'exception stdlib. `list` signale
  en plus si la taille décompressée totale déclarée dépasse `MIAOU_DOCS_MAX_UNZIP_MB`.
- Chiffrement : détecté via `ZipInfo.flag_bits & 0x1`, rejeté avant toute tentative de
  lecture (message clair, pas de `RuntimeError` stdlib brute).
- Archives imbriquées : un membre reconnu comme document structuré (pdf/docx/xlsx/pptx/zip)
  est extractible/listable via `path`, mais borné à **un seul niveau** — un membre zip qui
  contiendrait lui-même un zip reste signalé, jamais extrait au-delà (D-bis). `list`
  pré-signale aussi les entrées dont l'extension suggère une archive (`.zip`/`.docx`/
  `.xlsx`/`.pptx`) avant même lecture.

Variables d'environnement (toutes optionnelles, défauts constants) :

| Variable | Défaut | Rôle |
|---|---|---|
| `MIAOU_DOCS_WORKDIR` | `./miaou-docs` (relatif au répertoire de travail) | Racine du cache de sessions |
| `MIAOU_DOCS_TTL_H` | `24` | TTL avant sweep d'une session inactive |
| `MIAOU_DOCS_MAX_FILE_MB` | `20` | Taille max d'un fichier matérialisé (avant décodage b64) |
| `MIAOU_DOCS_MAX_SESSION_MB` | `200` | Quota disque total par session |
| `MIAOU_DOCS_MAX_UNZIP_MB` | `100` | Taille décompressée max d'une archive (garde header + flux), et budget cumulé total d'un balayage `search` |
| `MIAOU_DOCS_SCAN_TIMEOUT_S` | `30` | Budget de temps d'un balayage `search` multi-membres (arrêt propre, zones aveugles notées) |
| `MIAOU_DOCS_READ_CAP` | `20000` | Cap de caractères par réponse `read` |
| `MIAOU_DOCS_SEARCH_CAP` | `50` | Cap du nombre de snippets par réponse `search` |

**Procédure manuelle (banc d'essai MIAOU, brief A)** — vérification réelle via l'UI MIAOU,
à exécuter uniquement sur demande explicite, pas automatisée ici :

1. Lancer le proxy (`uv run mcp_proxy`) avec `docs` activé dans `config.jsonc`.
2. Dans MIAOU, joindre un PDF/docx/xlsx/pptx/zip à un message, demander au modèle de lister
   sa structure (`docs__list`) puis de lire un extrait (`docs__read`).
3. Vérifier le rejeu REF_UNKNOWN : recharger la page MIAOU en cours de conversation, puis
   redemander une lecture du même attachement — le contenu doit être ré-injecté sans erreur
   visible côté utilisateur (le rejeu est interne au dispatcher).
4. Joindre un zip contenant une entrée `../evil.txt` ou un membre chiffré (fixture de test
   possible : réutiliser les archives forgées de `tests/test_docs.py`) et vérifier que
   `list` les signale sans planter, et que `read` dessus renvoie une erreur claire.

Le sweep TTL est **opportuniste** (en tête de chaque appel d'outil, pas de tâche
périodique) — ni le proxy ni le mode standalone n'ont de machinerie de fond existante.

