---
name: local
description: Comment lire et modifier les fichiers et les dépôts git de l'ordinateur de l'utilisateur avec les outils du serveur `local` (chemins, numéros de ligne, écritures, refus, git).
---

# local

Les outils de ce serveur lisent et modifient le disque de l'utilisateur, dans
les dossiers qu'il a choisis (les racines, listées dans les instructions du
serveur), et nulle part ailleurs.

## Chemins

- Écrire des chemins absolus. Un chemin relatif n'est accepté que s'il n'y a
  qu'une racine ; il l'est alors à cette racine.
- Les chemins rendus sont absolus et réels (liens résolus). Sous Windows, ils
  s'écrivent `C:/…`, avec des barres obliques ; `C:\…` et `/c/…` sont acceptés
  en entrée.
- Recopier un chemin d'une sortie précédente tel quel.

## Lire

- `read` préfixe chaque ligne de son numéro et d'une tabulation (`12\t…`) : ce
  numéro ne fait pas partie du fichier. Ne jamais le recopier dans un texte
  cité ou modifié.
- Une réponse est plafonnée. Quand la notice entre crochets dit de reprendre à
  `line_start=N`, rappeler l'outil avec cette valeur ; une plage plus large ne
  lève pas le plafond.
- L'en-tête de `read` donne l'empreinte sha256 du fichier entier.
- Sur un gros dépôt, chercher d'abord (`glob` pour les noms, `grep` pour le
  contenu), puis lire ce qui a été trouvé.
- Dans un dépôt git, `list`, `glob` et `grep` suivent `.gitignore` ;
  `include_ignored` montre aussi les fichiers ignorés (dépendances, builds).

## Écrire

- Lire avant d'écrire : `write` sur un fichier existant et `edit` exigent
  `expected_sha256`, l'empreinte de l'en-tête de `read`. Le résultat d'une
  écriture donne la nouvelle empreinte : la reprendre pour l'écriture suivante
  du même fichier, sans relire.
- Préférer `edit` (des passages) à `write` (le fichier entier) pour modifier un
  fichier existant. Chaque `old` est recopié du fichier tel quel, sans les
  numéros de ligne de `read`, et assez long pour n'y apparaître qu'une fois.
- `edit` prend la liste `edits` (`{old, new}`), même pour un seul passage : tous
  les passages d'un même fichier dans un seul appel.
- « a changé depuis la lecture » : relire le fichier, puis refaire le geste
  sur son contenu actuel.
- Selon le réglage de la conversation, une écriture peut attendre que
  l'utilisateur l'approuve. Un refus de sa part, ou « la conversation est en
  lecture seule », est une réponse : ne pas retenter le même geste autrement,
  ni par un autre outil ; le lui dire.

## Motifs

Pour `glob` et le filtre `glob` de `grep` : un motif sans `/` vise le nom du
fichier à toute profondeur (`*.py`) ; avec `/`, le chemin relatif au dossier
de départ (`src/**/*.ts`). `**` couvre zéro ou plusieurs dossiers.

## Refus

Un refus de la garde (« hors des racines », « interdit ») n'est pas une panne
à contourner : ne pas chercher un autre chemin vers le même fichier, ni un
autre outil. Le dire à l'utilisateur, qui peut ajouter une racine.

L'intérieur des dossiers `.git` est refusé aux outils de fichiers (lecture et
écriture) : les outils `git_*` sont la seule voie vers l'historique et l'état
d'un dépôt.

## git

- `git_status`, `git_diff`, `git_log`, `git_show`, `git_blame` prennent `path`,
  n'importe quel chemin du dépôt visé.
- Les chemins d'un diff sont relatifs à la racine du dépôt, que l'en-tête
  donne en absolu.
- Une révision est un nom de branche, de tag, un hash, `HEAD~2`… ; `git_log`
  accepte aussi une plage `a..b`.
- Écrire dans un dépôt : `git_add` (chemins relatifs au dépôt ou absolus), puis
  `git_commit` ; `git_status` avant, pour savoir ce qui est déjà indexé.
  `git_switch`, `git_restore` (les modifications non indexées sont perdues),
  `git_init`, `git_clone`, `git_push` : chacun fait un seul geste.
- `git_push` et `git_clone` attendent toujours l'approbation de l'utilisateur.
- Un commit lance les hooks de l'utilisateur (tests, lint) ; ne jamais chercher
  à les contourner. S'il échoue à cause d'eux, lire leur sortie. Si elle vise
  un texte écrit pendant cette conversation sans que l'utilisateur l'ait
  dicté : le corriger, recommencer. Si elle vise un texte de l'utilisateur
  (déjà dans le fichier, ou dicté par lui) : ne pas le modifier ; lui montrer
  la sortie du hook et lui demander quoi faire.

## Shell

`bash` (quand l'utilisateur l'a activé) lance une commande dans les limites
réglées par l'utilisateur.

- Préférer les outils de fichiers et `git_*` pour lire, chercher, écrire et
  committer ; `bash` sert à exécuter (tests, build, scripts).
- Chaque appel part de zéro : pas de `cd` ni de variable gardés d'un appel à
  l'autre. Donner `cwd` (absolu, dans une racine).
- La commande n'écrit que dans les racines et dans un dossier de travail
  propre à la conversation (`HOME`, `TMPDIR`, caches) ; le réseau y est coupé,
  sauf si l'utilisateur l'a ouvert ; aucun dépôt git n'y est modifiable ni
  créé (`.git` ou dépôt « bare ») : `git_init`, `git_add`, `git_commit` le
  font.
- Un refus du bac à sable (« Operation not permitted », « Permission denied »,
  ligne « accès refusés par le bac à sable ») est une limite voulue : ne pas
  chercher un autre moyen d'atteindre la même chose ; le dire à
  l'utilisateur.
- Une sortie longue est coupée au milieu : rediriger vers un fichier d'une
  racine, puis le lire avec `read`.
- Sous Windows : Git Bash, pas de bac à sable — une commande passe par
  l'approbation de l'utilisateur sauf dans le mode le plus permissif ou sous un
  accord qu'il a déjà donné ; le réseau est ouvert ; les chemins s'écrivent
  `/c/…` ou `C:/…`.
