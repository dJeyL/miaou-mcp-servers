# miaou-mcp-servers

Serveurs MCP de banc d'essai pour [MIAOU](https://github.com/dJeyL/miaou), un client de
chat web pour API OpenAI-compatible. Ces serveurs permettent de tester l'agrégation MCP
de MIAOU : connexion, invocation d'outils, rendu des résultats non-text.

## Serveurs disponibles

| Serveur | Port | Description |
|---|---|---|
| `servers/mcp_bench.py` | 8766 | Banc d'essai : echo, add, DNS, image PNG, resource JSON ; sert une skill exigée par ses outils |
| `servers/mcp_weather.py` | 8767 | Météo réelle via wttr.in (resource JSON) |
| `servers/mcp_web/` | 8768 | Téléchargement d'URL (HTML→texte, text/* et JSON/XML, binaire base64) et recherche web/images multi-moteurs (Brave → Ollama → DuckDuckGo, ordre configurable), package |
| `servers/mcp_secret_demo.py` | 8772 | Démonstration des secrets volatils : un mot de passe saisi dans MIAOU, testé au démarrage ([détail](#mot-de-passe-saisi-dans-miaou-secret-volatil)) |
| `servers/mcp_local/` | 8773 | Fichiers, dépôts git et commandes de l'ordinateur, dans des dossiers choisis ; écritures sous le mode de la conversation choisi dans MIAOU — **désactivé par défaut** ([détail](#fichiers-et-dépôts-git-de-lordinateur-serveur-local)) |
| `servers/mcp_docs/` | 8771 | Extraction PDF/Office/Zip, paginée, sessions par conversation — **obsolète, désactivé par défaut** ([pourquoi](#mcp_docs--obsolète-mais-conservé-pour-le-hors-connexion)) |
| `mcp_proxy/` | configurable | Proxy qui agrège les serveurs ci-dessus, leurs outils et leurs skills (extension Skills de MCP) |

### `mcp_docs` : obsolète, mais conservé pour le hors-connexion

**MIAOU ouvre désormais tous ces formats lui-même** — archives zip, PDF, classeurs
Excel, documents Word et présentations PowerPoint — sans aucun serveur. Ce serveur
n'est donc plus la voie normale d'ouverture d'un document, et il est **désactivé
par défaut** dans `config.defaults.jsonc` depuis ce constat.

Il n'est pas retiré pour autant, et ce n'est pas du conservatisme : l'ouverture
native de MIAOU télécharge ses moteurs (pdf.js, mammoth, SheetJS, fflate) depuis
un CDN au premier document d'un format donné. **Hors connexion, elle ne peut pas
s'amorcer** — là où ce serveur, tournant en local, le fait très bien. C'est le
seul usage qui lui reste, et il est réel : quiconque travaille déconnecté a une
raison de le réactiver, en retirant `disabled` de son entrée `docs`.

Sur deux points, le natif fait d'ailleurs mieux que ce serveur, et les réactiver
ensemble ne les met pas à égalité : `python-docx` détecte les titres par le **nom
d'affichage** du style (cinq locales codées en dur — un document polonais ou aux
styles renommés passe pour « sans structure »), là où MIAOU lit le `styleId`
OOXML, invariant ; et `python-pptx` **n'itère pas dans les formes groupées**, d'où
la moitié du texte perdue sur un organigramme, que MIAOU retrouve. La doctrine
côté MIAOU dit donc au modèle de **préférer le natif** quand les deux sont
branchés.

Rien n'a été supprimé de `servers/mcp_docs/` : le code, les tests et les
dépendances restent en place. Seul le défaut de configuration a changé.

## Prérequis

**Avec uv** (recommandé — les dépendances sont gérées automatiquement) :
```bash
uv --version
```

**Avec pip** :
```bash
pip install -r requirements.txt
```

## Démarrage rapide

### Serveurs unitaires

```bash
uv run servers/mcp_bench.py                   # HTTP 127.0.0.1:8766
uv run servers/mcp_weather.py                 # HTTP 127.0.0.1:8767
MIAOU_SECRET_DEMO_PASSWORD=miaou uv run servers/mcp_secret_demo.py  # HTTP 127.0.0.1:8772

# mcp_web et mcp_docs sont des packages (pas des scripts plats) — lancement différent :
uv run --directory servers python -m mcp_web  # HTTP 127.0.0.1:8768
uv run --directory servers python -m mcp_docs # HTTP 127.0.0.1:8771
MIAOU_LOCAL_ROOTS=~/dev/projet uv run --directory servers python -m mcp_local  # HTTP 127.0.0.1:8773, lecture seule (écritures : via le proxy)

uv run servers/mcp_bench.py --transport stdio # mode stdio
```

### Proxy (agrège tout sur un seul port)

```bash
uv run mcp_proxy
kill -USR1 <pid>   # redémarre sur place (même pid, code relu)
```

`SIGUSR1` arrête le proxy en douceur (5 s pour les requêtes en cours) puis le relance
par `exec`, même pid et même terminal. Ça ne repasse pas par `uv run` : une dépendance
modifiée demande un vrai relancement. Sous `scripts/supervise.sh`, le proxy sort plutôt
en 43 et le superviseur le relance, `uv run` compris. Les sessions MCP en cours sont perdues, et avec
`--with-dev-auth` les jetons émis par le serveur d'autorisation de développement. Sous
Windows, faute de `SIGUSR1`, le proxy tourne sans ce redémarrage (le redémarrage demandé
depuis MIAOU sous `supervise.sh`, lui, ne dépend d'aucun signal).

La config se lit en couches : `config.defaults.jsonc` (versionné, la base, à ne pas
éditer), puis `config.site.jsonc` et `config.jsonc` s'ils existent, chacun ne portant que
ce qu'il change. Ce sont des JSONC : du JSON qui admet les commentaires `//` et `/* */`
et la virgule finale. Chacun peut aussi s'écrire en `.json`, strict ; si les deux
existent, le `.jsonc` est lu et le `.json` ignoré, avec un avertissement au démarrage.
`--config` lit le fichier nommé, tel quel. Un `config.jsonc` minimal pour donner une clef Brave à la recherche :

```json
{ "mcpServers": { "web": { "config": { "search": { "brave": { "api_key": "<clef>" } } } } } }
```

Les objets fusionnent clé par clé, `null` retire une clé, tout le reste remplace —
tableaux compris (JSON Merge Patch, RFC 7386). Une valeur peut citer l'environnement :
`"${BRAVE_API_KEY}"`, `"${VAR:-défaut}"`, `$$` pour un `$` littéral. `config.site.jsonc`
n'existe pas dans ce dépôt : c'est la couche d'un fork, pour les valeurs communes d'une
organisation — absente en amont, elle ne crée jamais de conflit de merge.

```bash
uv run mcp_proxy --print-config     # config effective, secrets masqués
uv run mcp_proxy --migrate-config   # allège un config.json copié de l'ancien config.sample.json
```

`--migrate-config` retire de `config.jsonc` ce que les couches précédentes portent déjà,
et tous ses `_comment`, après l'avoir sauvegardé en `config.jsonc.bak` ; la config
effective ne change pas. Un `.jsonc` commenté est refusé (la réécriture perdrait les
commentaires) : l'alléger à la main d'après `--migrate-config --diff`. Il liste ce que la base apporte et que `config.jsonc` n'avait
pas — un serveur retiré de l'ancienne copie y revient actif, à neutraliser par
`"disabled": true`. Le proxy le propose au démarrage tant que `config.jsonc` répète la
base, sans jamais réécrire le fichier de lui-même.

`config.defaults.jsonc` active bench, weather et web par défaut en inprocess. La
recherche de web (`search`, `image_search`) essaie Brave, Ollama puis DuckDuckGo
dans l'ordre de `config.search.order` ; un moteur à clef sans clef
(`config.search.brave.api_key` / `BRAVE_API_KEY`, `config.search.ollama.api_key` /
`OLLAMA_API_KEY`) est écarté au démarrage, DuckDuckGo n'en demande pas. Si l'ordre
ne cite que des moteurs non configurés, web refuse de démarrer et le proxy l'écarte
en servant les autres serveurs. docs est désactivé, parce qu'il est devenu obsolète
(voir plus bas) : retirer `disabled` suffit à le réveiller. Les anciens serveurs
`mcp_ddg` et `mcp_brave` ont été supprimés (remplacés par cette recherche) : un
`config.jsonc` qui patchait encore leurs entrées `duckduckgo`/`brave` fait refuser le
démarrage avec un message qui dit quoi retirer.

## Configuration MIAOU

Dans MIAOU → Paramètres → Serveurs MCP → Ajouter :

```
bench       → http://127.0.0.1:8766/mcp   (streamable-http)
weather     → http://127.0.0.1:8767/mcp   (streamable-http)
web         → http://127.0.0.1:8768/mcp   (streamable-http)
docs        → http://127.0.0.1:8771/mcp   (streamable-http, obsolète — voir plus bas)
proxy       → http://127.0.0.1:8765/mcp   (streamable-http)
```

Via le proxy, les outils apparaissent préfixés : `bench__echo`, `web__fetch_url`,
`web__search`, `web__image_search`, `docs__list`, `docs__read`, etc.

## Options CLI

Tous les serveurs acceptent :

```
--transport http|stdio    Transport (défaut: http)
--host ADDR               Adresse d'écoute (défaut: 127.0.0.1)
--port PORT               Port (défaut: selon le serveur)
```

Le proxy accepte en plus :

```
--config FICHIER            Fichier de configuration ; répétable, les suivants patchant
                             les précédents. Remplace la chaîne par défaut :
                             config.defaults.jsonc → config.site.jsonc → config.jsonc,
                             chacun lu s'il existe
--print-config              Affiche la config effective (secrets masqués), puis quitte
--migrate-config            Allège le dernier fichier de la chaîne de ce que les
                             précédents portent déjà (sauvegarde <fichier>.bak), puis quitte
--diff                      Avec --migrate-config : le diff de l'allègement, sans écrire
--proxy [http://]host:port  Force http_proxy/https_proxy/all_proxy (+ majuscules) vus
                             par tous les serveurs servis, même si déjà définis dans
                             l'environnement ou config.jsonc ("http://" ajouté si absent)
--noproxy                   Force l'absence de proxy pour tous les serveurs servis,
                             même si http_proxy/https_proxy/all_proxy sont définis ailleurs
                             (incompatible avec --proxy)
--auth                      Force l'activation de l'auth OAuth entrante (exige la
                             clé "auth" dans config.jsonc)
--no-auth                   Force sa désactivation, même si config.jsonc porte une
                             clé "auth" (incompatible avec --auth)
--with-dev-auth [PORT]      Lance aussi le serveur d'autorisation de développement
                             dans ce process (défaut 8787) et pointe l'auth dessus
--dev-auth-auto-approve     Avec --with-dev-auth : pas d'écran de consentement
--tokens-file FICHIER       Jetons OAuth des upstreams (défaut : state/tokens.json)
--open                      Ouvre l'URL d'autorisation dans le navigateur (le lien
                             reste affiché, c'est lui la référence)
--debug-auth                Trace le parcours OAuth sortant (valeurs sensibles masquées)
--log-timestamps            Date et heure en tête de chaque ligne du journal (défaut : clé
                             "log_timestamps" de la config ; --no-log-timestamps les retire)
--log-llm-headers           Statut et en-têtes de chaque réponse des backends du relais LLM
                             dans le journal (défaut : clé "log_llm_headers" de la config ;
                             --no-log-llm-headers les retire)
```

`uv run mcp_proxy --help` fait foi.

Le journal est en couleurs sur un terminal seulement, sauf si la variable `NO_COLOR` est posée.

## Configuration du proxy (`config.jsonc`)

```json
{
  "port": 8765,
  "host": "127.0.0.1",
  "mcpServers": {
    "bench":      { "type": "inprocess", "module": "mcp_bench" },
    "web": {
      "type": "inprocess",
      "module": "mcp_web",
      "config": {
        "search": {
          "order": ["brave", "ollama", "ddg"],
          "brave":  { "api_key": "your-key-here" },
          "ollama": { "api_key": "your-key-here" }
        }
      }
    },
    "docs": { "type": "inprocess", "module": "mcp_docs" }
  }
}
```

`type` absent → `stdio`. `port` est obligatoire, `host` optionnel.
`miaou_dist` (clé racine, facultative) → le proxy sert MIAOU sous `/app/` (voir plus bas).
`self_update` (clé racine, `false` par défaut) → le proxy propose à MIAOU de se mettre à jour (voir plus bas).
`lifecycle` (clé racine, `true` par défaut) → le proxy dit à MIAOU si sa config a changé et accepte d'être redémarré par lui (voir plus bas) ; `false` pour un déploiement qui ne s'en sert pas (image Docker).
`log_timestamps` (clé racine, `false` par défaut) → date et heure en tête de chaque ligne du journal.
`log_llm_headers` (clé racine, `false` par défaut) → statut et en-têtes de chaque réponse des backends du relais LLM dans le journal.
`"disabled": true` sur une entrée → upstream ignoré au démarrage.
L'ancienne orthographe `_disabled` reste lue si `disabled` est absente ; elle n'est plus celle qu'on écrit — dans ce fichier, un souligné en tête signale ailleurs (`_comment`) une clé ignorée, ce que cet interrupteur n'est justement pas. Le proxy le signale au démarrage, une ligne par bloc concerné, pour que la migration se voie plutôt que de traîner indéfiniment ; une config déjà en `disabled` ne dit rien.
`env` sur une entrée inprocess → variables d'environnement injectées avant l'import.
Nom d'une entrée : lettres, chiffres, `-` et `_`, sans `__` ni `_` final (il préfixe les outils, `<nom>__<outil>`, et les URI de skills) ; un autre nom fait refuser le démarrage.
`timeout` sur une entrée stdio ou http → délai accordé au serveur pour démarrer et négocier, en secondes (défaut 20 en stdio, 30 en http) ; à relever pour un serveur lent à démarrer. Le proxy attend le plus lent de ses serveurs avant de répondre.
`call_timeout` sur une entrée stdio ou http → borne d'un appel d'outil en secondes (défaut 300) ; au-delà, l'appel est abandonné et rendu en erreur.
Un secret d'upstream stdio va dans `env` (masqué en entier par `--print-config`), jamais dans `args` (jamais masqués).
`"type": "http"` + `url` → serveur MCP **distant** en streamable-http (cf. `docs/proxy.md`).
Avec un serveur stdio ou http, le proxy négocie la révision MCP 2026-07-28 et se replie
sur `initialize` si le serveur ne la parle pas ; `"protocol_era": "legacy"` sur l'entrée
impose `initialize` d'emblée (défaut : `"auto"`). Les skills d'un tel serveur sont
relayées s'il négocie 2026-07-28 et déclare l'extension Skills ; `"legacy"` les coupe.
Un bloc `auth` sur une entrée `http` → le proxy devient **client OAuth** de ce
serveur et détient les jetons à la place de MIAOU (parcours à dérouler une fois,
via `/authorize/<nom>` ; jetons dans un fichier séparé, jamais dans `config.jsonc`).
Tant qu'un tel serveur n'est pas autorisé, ses outils restent **listés** et
refusent à l'appel en indiquant le lien d'autorisation ; l'outil `status` fait le
point sur tous les serveurs agrégés.

Pour un serveur externe (subprocess stdio) :
```json
{
  "external": {
    "command": "uv",
    "args": ["run", "servers/mcp_bench.py", "--transport", "stdio"]
  }
}
```

Les chemins relatifs des `args` sont résolus depuis le répertoire de travail du proxy.
Pour un serveur qui vit dans **un autre dépôt**, passer son dossier à uv avec
`--directory` :

```json
{
  "external": {
    "command": "uv",
    "args": [
      "run", "--directory", "/chemin/vers/autre-projet",
      "mon_serveur.py", "--transport", "stdio"
    ]
  }
}
```

soit la commande complète `uv run --directory /chemin/vers/autre-projet mon_serveur.py`.
`--directory` fait deux choses d'un coup :

- uv y découvre le projet (`pyproject.toml` / `uv.lock`) et utilise donc **ses**
  dépendances et son venv, pas ceux du proxy ;
- le subprocess y voit son répertoire de travail — ce dont dépend tout serveur à cache
  disque relatif, comme `MIAOU_DOCS_WORKDIR` (`./miaou-docs`) ou `MIAOU_WEB_WORKDIR`
  (`./miaou-web`), qui se créeraient sinon dans le dossier du proxy.

Une entrée stdio accepte aussi `cwd`, qui pose le répertoire de travail du subprocess
sans rien passer à uv — celui-ci découvre alors le projet depuis ce même répertoire, ce
qui revient au même pour un lancement `uv` (vérifié : même venv, même cwd). `cwd` reste
utile pour une commande qui n'est pas uv (`python`, `node`, un binaire) :

```json
{
  "external": {
    "command": "python",
    "args": ["mon_serveur.py", "--transport", "stdio"],
    "cwd": "/chemin/vers/autre-projet"
  }
}
```

Corollaire à ne pas manquer : le projet externe résout **ses** versions, indépendamment
de celles du proxy. Un serveur bâti sur `mcp.server.fastmcp` doit donc borner sa
dépendance (`"mcp>=1.28.1,<2"`) — un `mcp>=1.28.1` non borné y installe mcp 2.x, où ce
module n'existe plus, et le subprocess meurt au démarrage (le proxy le signale alors
`unavailable — Connection closed`).

Rappel de périmètre : un subprocess stdio n'hérite qu'une whitelist restreinte de
variables d'environnement (`HOME`, `PATH`, `SHELL`, …). Tout ce dont le serveur externe
a besoin — clefs d'API, `MIAOU_*_WORKDIR` — doit être posé explicitement dans son `env`.

### Servir MIAOU (clé `miaou_dist`)

Le proxy peut servir MIAOU lui-même, à `http://127.0.0.1:8765/app/` (`/` y redirige) :
c'est ce qui permet de l'installer comme une application, ce qu'un fichier ouvert en
`file://` ne permet pas. La clé désigne le **dossier** `dist/` d'un clone de MIAOU,
relatif au fichier `config.jsonc` :

```json
{ "port": 8765, "miaou_dist": "../miaou/dist", "mcpServers": { … } }
```

Seul ce dossier est servi (un dossier qui contient `config.json`, `config.jsonc` ou `.git` est refusé),
`/app/` reste public même avec le bloc `auth`, et chaque chargement revalide le fichier :
un `git pull` de MIAOU est vu au rechargement suivant. Un dossier introuvable est signalé
au démarrage sans l'empêcher. Attention, l'adresse compte : `file://`,
`http://127.0.0.1:8765` et `http://localhost:8765` sont trois origines distinctes pour le
navigateur, chacune avec ses propres réglages et conversations (l'export/import de MIAOU
fait passer de l'une à l'autre).

Image Docker : copier le `dist/` de MIAOU dans le dossier `miaou_dist/` du dépôt
(versionné vide) avant `docker compose build`, et poser `"miaou_dist": "miaou_dist"` dans
`config.jsonc`. Sans copie, l'image se construit quand même. Détail : `docs/proxy.md`.

### Relayer une API de LLM (clé `llm`)

MIAOU appelle son LLM depuis le navigateur, ce qui le limite aux API qui acceptent
toute origine et tout `User-Agent`. Le proxy peut servir de relais vers des API
OpenAI-compatibles : chaque backend de `llm.backends` se sert sous
`http://127.0.0.1:8765/llm/<slug>`, l'URL de base à donner à MIAOU.

```json
{ "llm": { "backends": {
    "openrouter": { "disabled": false },
    "interne": {
      "base_url": "https://llm.example.org/v1",
      "request_headers": { "Authorization": "Bearer ${INTERNE_API_KEY}", "User-Agent": "miaou-proxy" }
    }
} } }
```

Seuls les en-têtes que la config cite passent, dans les deux sens : `true` recopie
la valeur reçue (la clef saisie dans MIAOU, pour `Authorization`), une chaîne pose
une valeur fixe, `false` retire. Les listes de base (`Content-Type`, `Accept`, en-têtes
de quota en réponse) sont dans `config.defaults.jsonc`, et un exemple `openrouter` y
est prêt, désactivé. `"disabled": true` neutralise un backend sans le retirer.

Pour voir ce qu'un backend envoie réellement (en-têtes de quota propres à lui, par
exemple), `--log-llm-headers` ou `"log_llm_headers": true` affiche dans le journal tous
les en-têtes de ses réponses, y compris ceux qui ne passent pas. Pour les transmettre à
MIAOU, `response_headers` accepte un `*` final : `"*": true` pour tous, `"x-ratelimit-*": true`
pour une famille.

Le relais ne répond qu'à MIAOU **servi par ce proxy** sous `/app/` (clé
`miaou_dist`), par `127.0.0.1` ou `localhost` : avec une clef d'API dans la config,
n'importe quelle page ouverte dans le navigateur pourrait sinon la dépenser. MIAOU
ouvert en `file://` est refusé. Détail : `docs/proxy.md`.

### Mise à jour depuis MIAOU (clé `self_update`)

Un proxy lancé depuis un clone git peut se mettre à jour à la demande de MIAOU : il
vérifie toutes les 5 min si la branche distante que suit le clone est en avance, MIAOU le
propose, et le proxy avance alors son clone en fast-forward jusqu'au commit affiché, puis
sort en 42. `scripts/supervise.sh` le relance par `uv run` (comme après un `SIGUSR1`,
sur lequel le proxy supervisé sort en 43), qui installe au passage les
dépendances modifiées. Deux clefs sont nécessaires : `"self_update": true` dans la
config, et `MIAOU_PROXY_SUPERVISED=1` dans l'environnement, que pose `supervise.sh`
(sans elle, la mise à jour est visible mais refusée : rien ne relancerait le proxy).

```bash
scripts/supervise.sh                                # uv run mcp_proxy, relancé après chaque mise à jour
scripts/supervise.sh uv run mcp_proxy --port 8765   # ou la commande de son choix
```

Un fichier suivi modifié localement bloque la mise à jour (les fichiers non suivis,
`config.jsonc` et `uv.lock`, qu'uv réécrit derrière un index de paquets interne, ne gênent pas). Une mise à jour qui ne change que `miaou_dist` ne redémarre
pas le proxy. Détail : `docs/proxy.md`.

Sous `supervise.sh`, MIAOU sait aussi redémarrer le proxy sans mise à jour, et le
proxy lui dit si sa config a changé depuis son démarrage (et si elle redémarrerait :
une config invalide refuse le redémarrage au lieu de laisser un proxy arrêté).
`"lifecycle": false` retire les deux : MIAOU n'en parle plus.

### Mot de passe saisi dans MIAOU (secret volatil)

Plutôt que d'écrire un mot de passe dans `config.jsonc`, le bloc `config` d'un serveur
`inprocess` peut le remplacer par un marqueur, `{"volatile": "<clef>"}` :

```json
"mon_api": {
  "type": "inprocess",
  "module": "mcp_example_api",
  "config": { "login": "moi", "password": { "volatile": "Mot de passe SSO" } }
}
```

La valeur se saisit alors dans MIAOU, ouvert depuis ce proxy (`http://127.0.0.1:<port>/app/`,
clé `miaou_dist`) : le proxy la tient **en mémoire seulement**, la substitue au marqueur et
construit le serveur, qui la teste auprès de son service. Un mot de passe faux est refusé,
et jamais retesté. D'ici là, le serveur est listé avec ses outils, qui refusent tout appel.
Le proxy oublie la valeur à chaque redémarrage : c'est au client de la renvoyer. Pour
l'essayer : l'entrée `secret_demo` de `config.defaults.jsonc` (serveur `mcp_secret_demo`,
qui attend `miaou`), à réactiver dans `config.jsonc` par
`"mcpServers": {"secret_demo": {"disabled": false}}`. Détail : `docs/proxy.md` ;
contrat avec le client : `docs/miaou-contract.md` ; serveur qui s'en sert :
`docs/servers.md`.

### Fichiers et dépôts git de l'ordinateur (serveur `local`)

Le serveur `mcp_local` donne au modèle les fichiers et les dépôts git de dossiers
choisis, les **racines**, et de rien d'autre. Il est **désactivé par défaut** : l'activer,
c'est accepter que le modèle lise tout ce que les racines contiennent, secrets compris
(`.env`…) — la frontière est le choix des racines, pas une liste de noms interdits.

```json
"local": {
  "disabled": false,
  "config": {
    "roots": [ { "path": "~/dev/mon-projet", "ceiling": "accept-edits" } ],
    "families": { "fs": true, "git": true, "shell": false }
  }
}
```

La lecture (`list`, `glob`, `grep`, `read`, `git_status`, `git_diff`, `git_log`,
`git_show`, `git_blame`) n'exécute rien de la config git du dépôt. Les écritures (`write`,
`edit`, `move`, `delete`, `git_add`, `git_commit`, `git_switch`…) obéissent au **mode de la
conversation**, choisi dans MIAOU de « Lecture seule » à « Tout accepter » ; un geste que
le mode ne couvre pas est soumis à l'utilisateur par une question (élicitation MCP, que le
proxy relaie), et `git_push` et `git_clone` le sont toujours. `ceiling` plafonne le mode
pour une racine, `"dangerous_modes": false` retire « Tout accepter » et l'accès réseau des
commandes. Une écriture de fichier ou un commit est précédé d'un instantané de ce qu'il
touche, une commande d'un instantané du dépôt git de son dossier de travail s'il y en a un
(rien d'autre : un fichier hors de ce dépôt ou ignoré n'est pas couvert) : MIAOU le défait
depuis sa trace. Une commande lancée sans question n'écrit que dans les racines où elle
l'aurait été ; les autres restent en lecture seule pour elle.

La famille `shell` (outil `bash`, désactivée par défaut) lance des commandes dans les
racines. Sous macOS (Seatbelt) et Linux x86_64 à noyau 6.7 ou plus (Landlock et seccomp),
elles tournent dans un **bac à sable** : écriture limitée aux racines et à un dossier de
travail par conversation, aucun magasin d'identifiants connu lisible (`~/.ssh`,
`~/.aws`…), pas de réseau sauf ouverture dans MIAOU. L'environnement et la ligne de
commande du proxy restent lisibles d'une commande : un secret du proxy se met dans
`config.jsonc`, pas dans une variable d'environnement. Sous **Windows, il n'y a pas de bac à sable** : une commande lit tout ce que
l'utilisateur peut lire et le réseau reste ouvert ; seule l'écriture est bornée (intégrité
basse et Job Object) aux racines, aux dossiers de travail et aux dossiers que Windows laisse
en intégrité basse (`LocalLow`, `%TEMP%\Low`) ; « Lecture seule » n'en lance aucune, et chaque
commande est approuvée sauf en « Tout accepter » ou sous un accord « toujours ». Ce filet a trois effets durables sur la
machine : les racines sont marquées en intégrité basse (marque retirée quand une racine
sort de la config) ; quand le profil est sous une racine, `~/.ssh` et `~/.gnupg` sont
créés vides s'ils manquent, pour rester en intégrité moyenne ; et une copie privée de Git
(~400 Mo) est faite sous `%LOCALAPPDATA%\miaou-local\git-low`, Git Bash ne pouvant pas
démarrer en intégrité basse quand un Git Bash ordinaire tourne déjà. Git pour Windows est
requis.

Le serveur ne sert que MIAOU servi par le proxy (`/app/`, clé `miaou_dist`), **appairé** :
au démarrage, le proxy écrit un code dans son journal, que MIAOU demande une fois et
échange contre une clef durable, posée ensuite sur chaque requête. Sans cette clef, rien
ne passe : ni une page web, ni MIAOU ouvert en `file://`, ni un programme de la machine
(une commande `bash` en est un). Seul, il se lance avec ses racines dans
`MIAOU_LOCAL_ROOTS`, sans aucun accès navigateur ; en HTTP, faute d'appairage, il ne fait
alors que lire. Toutes les clés (`deny`, `read_paths`, `shell_path`, `git_path`,
`checkpoint_days`) : commentaire de l'entrée dans `config.defaults.jsonc` ; détail :
`docs/servers.md` ; contrat avec le client : `docs/miaou-contract.md`.

### Exiger une autorisation OAuth (clé `auth`)

Absente par défaut : le proxy ne demande alors aucun jeton, exactement comme avant.
La renseigner fait de lui un *Resource Server* OAuth 2.1 — il refuse les appels sans
jeton valide et indique où s'authentifier.

```json
{
  "auth": {
    "issuer_url": "http://127.0.0.1:8787",
    "resource_url": "http://127.0.0.1:8765/mcp",
    "authorization_servers": ["http://127.0.0.1:8787"],
    "required_scopes": []
  }
}
```

Seul `issuer_url` (le serveur d'autorisation dont on accepte les jetons) est
obligatoire. `resource_url` est l'identité publique de ce proxy, celle que le client
renvoie et à laquelle son jeton doit être destiné ; dérivée de l'adresse d'écoute si
omise. `disabled: true` neutralise le bloc sans le supprimer, et `--no-auth` fait
de même à la volée.

Un jeton présenté est vérifié pour de bon : signature contre les clefs publiques de
l'émetteur, expiration, et **destinataire** — un jeton parfaitement valide mais émis
pour un autre serveur est refusé, ce qui empêche qu'un jeton obtenu ailleurs serve
ici. `jwks_uri` et `algorithms` (défaut `RS256`) permettent de forcer la clef et les
algorithmes acceptés ; sans eux, les clefs sont découvertes auprès de l'émetteur.

### Éprouver le parcours en local (`dev_auth_server.py`)

Exiger une autorisation suppose un serveur qui en délivre. `dev_auth_server.py` en
fournit un, utilisable en local, pour voir tourner le parcours complet — un client
s'enregistre, on l'autorise, il obtient un jeton et appelle les outils :

```bash
uv run dev_auth_server.py                  # port 8787, écran de consentement
uv run dev_auth_server.py --auto-approve   # sans écran, pour les tests automatisés
```

Puis, dans `config.jsonc` du proxy : `"auth": {"issuer_url": "http://127.0.0.1:8787"}`.

Pour éviter deux terminaux, le proxy sait le lancer lui-même — il tourne alors dans
le même process, sur son propre port, et la clé `auth` devient inutile :

```bash
uv run mcp_proxy --with-dev-auth             # AS sur 8787
uv run mcp_proxy --with-dev-auth 9001 --dev-auth-auto-approve
```

> **Serveur de développement — jamais en production.** Il n'authentifie personne :
> aucun compte, aucun mot de passe. Toute demande approuvée est accordée, ses clefs
> sont régénérées à chaque démarrage et rien n'est conservé. Face à un vrai service,
> c'est son serveur d'autorisation à lui qu'on renseigne — celui-ci ne sert qu'à
> éprouver le mécanisme.

### Agréger un serveur tiers qui exige une autorisation (clé `auth` d'un upstream)

Les deux sections précédentes protègent *ce* proxy. Celle-ci fait l'inverse : le
proxy devient **client** OAuth d'un serveur MCP distant qui, lui, exige un jeton.
C'est le cas d'un service tiers hébergé qu'on veut agréger au même titre que les
serveurs locaux.

Une clé `auth` posée sur l'upstream suffit. Elle n'a de sens que sur un upstream
`http`, et le proxy refuse de démarrer si on l'écrit ailleurs :

```json
{
  "mcpServers": {
    "acme": {
      "type": "http",
      "url": "https://mcp.acme.example/mcp",
      "auth": {}
    }
  }
}
```

Un objet **vide** est le cas nominal : le proxy découvre le serveur d'autorisation
depuis l'URL du service, s'y **enregistre dynamiquement** (RFC 7591) et mène le
parcours seul. Rien à créer à la main.

Beaucoup d'AS réels ne font pas d'enregistrement dynamique — GitHub notamment, où il
faut déclarer une application et récupérer ses identifiants. On les fournit alors
explicitement, et c'est la **seule** différence entre les deux saveurs :

```json
"auth": {
  "client_id": "Iv1.0123456789abcdef",
  "client_secret": "…",
  "scope": "repo read:org",
  "redirect_uri": "http://127.0.0.1:8765/callback"
}
```

`client_secret` est facultatif : sans lui le client est public et la méthode
d'authentification devient `none` au lieu de `client_secret_post`. `redirect_uri` ne
sert que si l'AS impose une URL déclarée chez lui plutôt que celle du proxy.
`disabled: true` neutralise le bloc sans le supprimer, comme pour l'`auth`
entrante.

`scope`, lui, vaut pour **les deux saveurs** : il demande des droits précis et
s'écrit aussi bien dans un bloc par ailleurs vide. C'est également le champ à
corriger devant un 403 (voir plus bas).

Nuance qui évite une surprise : fournir des identifiants ne supprime pas
l'enregistrement dynamique éventuellement déjà mémorisé. Si l'override disparaît de
la config, le proxy retombe dessus plutôt que d'en refaire un.

**Les jetons ne vivent pas dans `config.jsonc`** mais dans un fichier distinct,
`state/tokens.json` à côté d'elle, réglable par `--tokens-file`. La config reste
donc partageable, et les jetons survivent aux redémarrages — l'autorisation n'est à
accorder qu'une fois.

Le parcours est déclenché **par l'utilisateur, jamais par le modèle**. Tant que
l'autorisation n'est pas accordée, les outils de cet upstream sont listés
normalement mais refusent à l'appel avec le code `AUTHORIZATION_REQUIRED`, qui
indique où l'accorder. `--open` ouvre le lien dans le navigateur par défaut de
l'OS ; le lien affiché reste le mécanisme de référence, l'OS ne garantissant ni le
bon navigateur ni le bon profil.

Pour qu'un client n'ait pas à faire échouer un appel pour découvrir ce besoin,
`tools/list` signale les upstreams à autoriser dans son `_meta` — un client qui
ne connaît pas cette clé l'ignore sans dommage (cf. `docs/auth.md`, « Où l'on
autorise, et à qui on le dit »).

L'outil `status` rend l'état de chaque upstream et distingue deux échecs qu'on
confond volontiers : une **autorisation manquante**, que relancer le parcours
répare, et un **403 par scopes insuffisants** — là le jeton a bien été obtenu, c'est
le service qui refuse ce qu'il permet. Relancer l'autorisation n'y change rien ;
c'est `scope` qu'il faut corriger, dans la limite de ce que l'émetteur sait
accorder.

## Tests

```bash
# Avec uv — commande canonique
uv run --with pytest --with pytest-asyncio --with html2text --with pymupdf \
  --with python-docx --with openpyxl --with python-pptx --with truststore --with pyyaml pytest tests/ -v

# Avec uv — alternative via pyproject.toml (groupe dev) + uv.lock
uv run --group dev pytest tests/ -v

# Avec pip (après pip install -r requirements.txt)
pytest tests/ -v
```

Tous les tests sont unitaires et mockent les appels réseau — aucune clef API requise.

### Appel réel d'un outil (`tests/live_call.py`)

Les tests unitaires ne parlent à aucun serveur réellement lancé. Pour appeler un outil
sur un serveur **réellement lancé**, en parlant le vrai streamable-http comme MIAOU
(`initialize`, `notifications/initialized`, `tools/call`) :

```bash
uv run tests/live_call.py web__search '{"query": "blabla"}'           # proxy, port 8765
uv run tests/live_call.py --port 8768 search '{"query": "chat"}'      # serveur unitaire
uv run tests/live_call.py --list                                      # outils exposés
uv run tests/live_call.py --url http://192.168.42.10:8765/mcp echo '{"text": "hi"}'
```

`--port` vaut 8765 (le proxy) par défaut, `--host` vaut `127.0.0.1` ; `--url` prime sur
les deux. Les arguments JSON sont optionnels (sans eux, appel sans arguments). L'outil est
vérifié contre `tools/list` avant l'appel — un nom inconnu affiche la liste des outils
disponibles plutôt que de partir sur le wire.

Le rendu couvre les trois familles de blocs : `text` brut, `image` et `resource` binaire
résumés (mime + taille base64, jamais le base64 lui-même dans le terminal), `resource`
texte affiché avec son URI, plus le `structuredContent` s'il existe. Codes de sortie :
`0` succès, `1` résultat `isError` ou échec de connexion, `2` erreur d'usage.

Ce script n'est **pas** collecté par pytest : son nom ne commence pas par `test_`. Il vit
dans `tests/` parce que c'est un outil de vérification, pas un module du produit.

## Structure

```
miaou-mcp-servers/
├── mcp_proxy/            # proxy (package, point d'entrée principal)
│   ├── __init__.py       # ré-exporte la surface publique historique
│   ├── __main__.py       # python -m mcp_proxy
│   ├── contract.py       # constantes et exceptions partagées
│   ├── logging.py        # journal au format uvicorn
│   ├── netproxy.py       # override --proxy / --noproxy
│   ├── upstream.py       # InProcess / Stdio / Http
│   ├── config.py         # load_config, build_upstreams
│   ├── layers.py         # chaîne de config, fusion, ${VAR}, --migrate-config
│   ├── configwatch.py    # config modifiée depuis le démarrage, validation avant redémarrage
│   ├── state.py          # state/ : jetons OAuth et cache d'outils
│   ├── server.py         # build_proxy_server, catalogue d'outils
│   ├── skills.py         # skills des upstreams, agrégées (extension Skills)
│   ├── auth_in.py        # Resource Server OAuth (entrante)
│   ├── auth_out/         # client OAuth d'upstreams tiers (sortante), package
│   ├── app.py            # application Starlette
│   ├── webapp.py         # MIAOU servi sous /app/ (clé miaou_dist)
│   ├── llm_relay.py      # relais vers des API de LLM sous /llm/<slug> (clé llm)
│   ├── origin_guard.py   # gardes d'origine : MIAOU servi ici, sur loopback (relais LLM, secrets volatils, serveur local)
│   ├── selfupdate.py     # mise à jour par lui-même : état git du clone, fast-forward
│   ├── updater.py        # extension miaou/self-update (état, application)
│   ├── lifecycle.py      # extension miaou/lifecycle (config modifiée, redémarrage à la demande)
│   ├── local_ext.py      # extension miaou/local (état du serveur local, restauration d'un instantané)
│   ├── volatile.py       # secrets volatils : marqueurs {"volatile": clef} de la config
│   ├── volatile_store.py # extension miaou/volatile-secrets (saisie, validation, oubli)
│   └── entry.py          # CLI, main(), serve_http (SIGUSR1 ou sortie en 43 supervisé, 42 après mise à jour)
├── scripts/
│   └── supervise.sh      # relance le proxy quand il sort en 42 (mise à jour) ou 43 (SIGUSR1, redémarrage demandé)
├── miaou_dist/           # copie du dist/ de MIAOU pour l'image Docker (versionné vide)
├── dev_auth_server.py    # serveur d'autorisation OAuth de DÉVELOPPEMENT (jamais en prod)
├── servers/
│   ├── mcp_base.py       # classe de base + make_opener() proxy-aware + extension Skills
│   ├── mcp_bench.py      # banc d'essai (port 8766)
│   ├── mcp_weather.py    # météo wttr.in (port 8767)
│   ├── mcp_web/          # fetch URL et recherche multi-moteurs (port 8768), package
│   ├── mcp_secret_demo.py # démonstration des secrets volatils (port 8772)
│   ├── mcp_local/        # fichiers, dépôts git et commandes de l'ordinateur (port 8773), package
│   ├── skills/           # skills des serveurs mono-fichier (bench)
│   └── mcp_docs/         # extraction PDF/Office/Zip (port 8771), package — obsolète
├── docs/                 # documentation par domaine, pour qui modifie le code
│   ├── servers.md        # les serveurs en détail (outils, contrats, env)
│   ├── proxy.md          # upstreams, config en couches, override de proxy réseau, /app/
│   ├── auth.md           # auth OAuth entrante et sortante
│   ├── miaou-contract.md # surface de contact avec MIAOU (transport, skills, REF_UNKNOWN)
│   ├── tls.md            # magasin de confiance système (truststore)
│   └── tests.md          # ce que couvre chaque suite
├── tests/
│   ├── __init__.py
│   ├── test_base.py
│   ├── test_bench.py
│   ├── test_weather.py
│   ├── test_web.py
│   ├── test_web_structure.py
│   ├── test_web_search.py           # recherche multi-moteurs de mcp_web
│   ├── test_web_pagemeta.py         # _meta de fetch_url (titre, URL finale, favicon)
│   ├── test_web_hardening.py        # URL invalide, bombe gzip, sonde de favicon, alias
│   ├── test_docs.py
│   ├── test_proxy.py
│   ├── test_proxy_layers.py         # config en couches, state/
│   ├── test_skills.py               # extension Skills des serveurs
│   ├── test_proxy_skills.py         # skills servies par le proxy
│   ├── test_proxy_remote_skills.py  # skills relayées d'upstreams stdio et http
│   ├── test_proxy_era.py            # ère négociée avec les upstreams stdio/http
│   ├── proxy_client.py              # harnais JSON-RPC legacy (non collecté)
│   ├── skills_fixture_server.py     # upstream de test qui sert des skills (non collecté)
│   ├── era_fixture_server.py        # upstream 2.x de test (non collecté)
│   ├── fabricated_skills_server.py  # upstream aux entrées de skills fabriquées (non collecté)
│   ├── legacy_stdio_fixture.py      # faux upstream stdio qui ne parle que initialize (non collecté)
│   ├── volatile_fixture_server.py   # upstream inprocess à secret volatil (non collecté)
│   ├── test_proxy_auth.py           # auth OAuth entrante
│   ├── test_proxy_outbound_auth.py  # auth OAuth sortante
│   ├── test_proxy_webapp.py         # MIAOU servi sous /app/ (dont un vrai uvicorn)
│   ├── test_proxy_llm.py            # relais LLM (dont deux vrais uvicorn : flux SSE, départ du client)
│   ├── test_proxy_selfupdate.py     # mise à jour par lui-même (dépôts git jetables)
│   ├── test_proxy_volatile.py       # secrets volatils (marqueurs, attente, extension)
│   ├── test_proxy_configwatch.py    # config modifiée depuis le démarrage, validation partagée
│   ├── test_proxy_logging.py        # couleurs, NO_COLOR et horodatage du journal
│   ├── test_proxy_lifecycle.py      # extension miaou/lifecycle, relance réelle sous supervise.sh
│   ├── test_secret_demo.py          # serveur de démonstration des secrets volatils
│   ├── test_local_paths.py          # serveur local : garde de chemins
│   ├── test_local_fs.py             # serveur local : outils fichiers en lecture
│   ├── test_local_git.py            # serveur local : outils git en lecture
│   ├── test_local_write.py          # serveur local : écritures de fichiers, modes, approbation, instantanés
│   ├── test_local_gitwrite.py       # serveur local : écritures git, hooks, restauration
│   ├── test_local_shell.py          # serveur local : outil bash et bac à sable (macOS, Linux)
│   ├── test_local_windows.py        # serveur local : bash sous Windows (intégrité basse, Job Object)
│   ├── test_proxy_local.py          # serveur local derrière le proxy, extension miaou/local
│   ├── test_proxy_mrtr.py           # question d'un outil (élicitation) relayée par le proxy
│   ├── elicit_fixture_server.py     # upstream inprocess qui pose des questions (non collecté)
│   ├── procs.py                     # processus de test portables POSIX/Windows (non collecté)
│   ├── secret_mode.py               # protection d'un fichier secret selon l'OS (non collecté)
│   ├── test_dev_auth_server.py      # serveur d'autorisation de développement
│   ├── live_call.py      # appel manuel d'un outil sur un serveur lancé (non collecté)
│   ├── live_auth_probe.py      # ce qu'un upstream répond sans jeton (non collecté)
│   └── live_discovery_probe.py # ce que la découverte OAuth du SDK conclurait (non collecté)
├── config.defaults.jsonc # couche de base de la config (config.site.jsonc, config.jsonc par-dessus)
├── requirements.txt
├── pyproject.toml        # métadonnées + config pytest (asyncio_mode=auto) + groupe dev
├── uv.lock               # lock uv, versionné
├── Dockerfile            # image du proxy (MIAOU copié depuis miaou_dist/)
├── docker-compose.yml
├── LICENSE
└── .gitattributes        # *.sh en LF
```

`CLAUDE.md` (à la racine) est le point d'entrée pour travailler dans le dépôt : forme
du projet, lancement, conventions, et un index des domaines détaillés de `docs/`.

## Sécurité

CORS ouvert, usage local uniquement. En production, placer derrière un reverse proxy
(Caddy, nginx) avec authentification côté serveur, sauf un proxy qui sert `local` : celui-là
s'ouvre directement en loopback, jamais derrière un reverse proxy de la même machine (qui
ferait passer un client du réseau pour un programme local).

Le relais LLM et les secrets volatils sont les deux surfaces gardées par l'origine :
elles ne répondent qu'à MIAOU servi par le proxy lui-même, sur loopback. Les outils du
serveur `local` ont une garde voisine (loopback seulement, aucune autre origine que le
proxy lui-même), puis exigent la clef d'appairage de MIAOU : un programme de la machine
sans `Origin` passe la première, pas la seconde.

Le serveur `local` est le seul qui agit sur l'ordinateur. Il est désactivé par défaut,
ses écritures obéissent au mode de la conversation et ses gestes distants (push, clone)
sont toujours approuvés. Ses commandes sont confinées par le système sous macOS et Linux ;
sous Windows, elles ne le sont qu'en écriture, et lisent donc identifiants et fichiers de
l'utilisateur hors des racines — d'où une approbation par commande hors « Tout accepter ».

Le proxy sait exiger une **autorisation OAuth 2.1** de ses clients (clé `auth` de
`config.jsonc`, désactivée par défaut) : sans jeton valide, il répond 401 en indiquant
où s'authentifier, comme l'attend un client MCP conforme. Il vérifie les jetons, il
n'en émet jamais — c'est le rôle d'un serveur d'autorisation distinct.

`mcp_docs` applique en plus des gardes propres à l'extraction d'archives (zip-slip,
tailles, chiffrement, imbrication) et un contrat d'erreur `REF_UNKNOWN` partagé avec le
dispatcher MIAOU — détails dans `docs/servers.md` et `docs/miaou-contract.md`.

Les secrets volatils ne sont gérés que par MIAOU servi par ce proxy, sur
`127.0.0.1`/`localhost` : l'extension refuse toute autre origine (page tierce, `file://`,
DNS rebinding), faute de quoi n'importe quelle page ouverte dans le navigateur pourrait
provoquer des échecs d'authentification jusqu'au verrouillage du compte. La valeur n'est
jamais écrite, journalisée ni relue.
