# SeedRelay V2 — configuration générique pour Unraid et Docker Compose

**Statut :** version bêta `2.0.0-beta.1`. Aucune topologie d'hôte
spécifique n'est codée en dur par défaut.

## Contrat : une topologie explicite, pas de disque présumé

Un utilisateur peut avoir 1 ou 12 disques, plusieurs pools, des shares
`Films`, `Movies`, `Series`, `Anime`, etc. Les dossiers visibles dans
Unraid et à l'intérieur de Docker sont arbitraires : ils doivent être
reliés explicitement. **Aucun disque n'est automatiquement sélectionné
par le programme.**

- `config.json` : politique PIM/Cleaner, sécurité, API, secrets par **fichier**.
- `topology.json` (facultatif) : exactement les trois champs
  `native_roots`, `pins`, `mappings`. Un exemple minimal modifiable :
  `production/v2/examples/topology.example.json`.
- Les montages Docker `Path` sont configurés séparément dans Unraid
  ou les `volumes` Compose. Les variables ne peuvent pas créer un
  montage Docker.
- Le fichier de topologie doit être un fichier ordinaire dans **le
  même dossier que config.json**, accessible dans le conteneur sous
  `/config` en lecture seule. Chemin relatif, symlink, fichier
  extérieur à ce dossier et champs inattendus sont refusés.
- Avant un nettoyage destructif, vérifier que toutes les racines de
  shares, tous les backends de pins et toutes les destinations possibles
  de Downloads sont déclarés. Les disques exclus des **nouvelles
  allocations** peuvent toujours contenir des fichiers historiques.
  Une topologie partielle doit être rejetée par le contrôle de shares.

### Priorité, de la plus faible à la plus forte

1. `config.json` complet (fonctionne seul ; rétrocompatible).
2. `SEEDRELAY_TOPOLOGY_FILE=/config/topology.json` : remplace
   **entièrement** les trois rubriques `native_roots`, `pins`,
   `mappings`, et non une fusion ambiguë.
3. Variables facultatives du template : elles remplacent seulement
   leurs champs respectifs. Variable **vide** = garder le JSON.

Les valeurs fusionnées subissent **la validation complète existante**
avant tout démarrage. La configuration réellement utilisée est enregistrée
de façon atomique dans `/state/runtime/effective-config.json` (mode
0600). Le moteur PIM Node et Cleaner Python lisent donc la même
configuration. Une modification en cours d'exécution exige un
redémarrage propre ; aucune configuration différente n'est injectée dans
une transaction ouverte.

## Variables disponibles dans Unraid et Compose

| Variable | Format | Exemple | Champ modifié |
|---|---|---|---|
| `SEEDRELAY_CONFIG_FILE` | chemin sous /config | `/config/config.json` | fichier de base |
| `SEEDRELAY_TOPOLOGY_FILE` | chemin sous /config, facultatif | `/config/topology.json` | topologie entière |
| `SEEDRELAY_NATIVE_ROOTS` | liste séparée par virgules | `/storage/disk1,/storage/disk3,/storage/fast-pool` | racines physiques (pas les bind mounts) |
| `SEEDRELAY_PIM_ENABLED` | `true` ou `false` | `false` | moteur PIM |
| `PIM_POST_IMPORT_CATEGORIES_FILE` | chemin absolu facultatif sous `/config` | `/config/post-import-categories.json` | Catégories seeding après PIM `DONE` |
| `SEEDRELAY_CLEANER_ENABLED` | `true` ou `false` | `false` | Cleaner |
| `SEEDRELAY_CLEANER_MIN_RATIO` | décimal positif ou nul | `1` | Ratio minimum |
| `SEEDRELAY_CLEANER_MIN_SEED_DAYS` | décimal positif ou nul | `30` | Durée effective de seeding minimum (jours) |
| `SEEDRELAY_CLEANER_RATIO_OPERATOR` | `>` ou `>=` | `>=` | Comparaison du ratio |
| `SEEDRELAY_CLEANER_DAYS_OPERATOR` | `>` ou `>=` | `>` | Comparaison des jours |
| `SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN` | entier positif ou `unlimited` | `unlimited` dans l'exemple | Groupes maximum par passage |
| `SEEDRELAY_CLEANER_DRY_RUN` | `true` ou `false` | `true` | simulation |
| `SEEDRELAY_CLEANER_SCHEDULE` | `HH:MM` | `04:40` | heure locale |
| `SEEDRELAY_NOTIFICATIONS_ENABLED` | `true` ou `false` | `false` | notifications Unraid |
| `SEEDRELAY_TIMEZONE` | zone IANA | `Europe/Paris` | horloge du planificateur |
| `SEEDRELAY_QBIT_URL` | URL http(s), sans identifiants | `http://qbittorrent:8080` | Connexion qBittorrent |
| `SEEDRELAY_QBIT_USERNAME` | texte | `seedrelay` | Utilisateur qBittorrent |
| `SEEDRELAY_RADARR_URL` | URL http(s), sans identifiants | `http://radarr:7878` | Connexion Radarr |
| `SEEDRELAY_SONARR_URL` | URL http(s), sans identifiants | `http://sonarr:8989` | Connexion Sonarr |

**Sécurité des seuils zéro :** une combinaison `ratio=0` et
`min_seed_days=0` est autorisée en simulation, mais refusée
lorsque Cleaner peut supprimer réellement des torrents. Les
surcharges `current`/`superseded` sont également prises
en compte. Voir [les modules et la rétention](v2-module-settings.md)
pour les cas précis et les opérateurs.

Les booléens doivent être **exactement** `true` ou `false` en
minuscules : `1`, `yes`, `TRUE` sont refusés. Ne jamais mettre de
tokens qBittorrent/Arr/Telegram dans les variables. Les secrets restent
dans les fichiers protégés de `/config/secrets`. La configuration
des notifications Unraid ne crée ni bot Telegram ni permission
supplémentaire ; le relais hôte reste facultatif et distinct.

**Attention :** modifier `SEEDRELAY_NATIVE_ROOTS` sans changer les
backends correspondants dans `topology.json` et les montages `Path`
ne crée pas de disques utilisables. Un backend hors racine est rejeté.

## Installation dans le template Unraid

Le fichier `production/v2/seedrelay.xml` fournit :
- des chemins configurables `/config`, `/state`, `/data`,
  `/media/movies`, `/media/tv`, `/pim-pins/movies`,
  `/pim-pins/tv` ;
- un exemple facultatif de montage de disque physique (`disk1`),
  **à éditer ou remplacer** ;
- les variables ci-dessus via les champs du template.

Dans **Docker → Edit → Add another Path**, ajouter **un Path par
disque/pool physique utile**, par exemple :

| Chemin de l'hôte Unraid | Chemin dans le conteneur |
|---|---|
| `/mnt/disk2` | `/storage/disk2` |
| `/mnt/disk5` | `/storage/disk5` |
| `/mnt/my-pool` | `/storage/my-pool` |

Créer de la même façon tout share média ou répertoire de pins
supplémentaire avec un chemin logique choisi dans le fichier de
topologie. Il n'y a **pas de nombre maximal arbitraire de disques
ou de bibliothèques dans le schéma**. Les noms des labels du template
sont des **exemples** : un utilisateur peut choisir n'importe quels
shares et répertoires compatibles.

**Limitation de l'interface Unraid :** son template XML contient des
entrées statiques. Il n'offre pas un tableau dynamique `stores[]`
éditable cellule par cellule. Il faut donc éditer `topology.json`
dans le dossier de configuration, puis ajouter/modifier les `Path`
correspondants dans Unraid. Modifier seulement la variable
`SEEDRELAY_NATIVE_ROOTS` **ne suffit pas**. Il serait trompeur de
prétendre une configuration 100 % graphique à ce stade.

## Installation Docker Compose

Fichiers génériques livrés :

- `production/v2/compose.yml` : conteneur, options de sécurité, montages
  logiques paramétrables ;
- `production/v2/.env.example` : valeurs exemples des chemins hôte,
  UID/GID, calendrier et variables ;
- `production/v2/compose.physical.example.yml` : exemple de montages
  physiques supplémentaires ;
- `production/v2/examples/topology.example.json` : correspondances
  physiques et logiques, sans secrets.

Après adaptation du dossier appdata, des shares et des pools :

```sh
cp production/v2/.env.example production/v2/.env
cp production/v2/compose.physical.example.yml production/v2/compose.physical.yml
# Éditer ces fichiers ainsi que /config/config.json et /config/topology.json.
docker compose --env-file production/v2/.env \
  -f production/v2/compose.yml \
  -f production/v2/compose.physical.yml config
```

Pour des bibliothèques supplémentaires, ajouter le montage logique
et le pin dans l'override Compose et leurs entrées dans
`topology.json`. Le fichier d'exemple est conçu pour être
personnalisé, **pas** pour être exécuté tel quel sur n'importe quel
serveur. Les UID/GID Compose peuvent être personnalisés dans
`.env`; sur Unraid, adapter les ExtraParams du template si les
permissions exigent autre chose que 99:100.

## Sécurité et validations

- `validate` contrôle la configuration fusionnée, **sans
  supposer que les dossiers physiques existent**.
- L'audit du scanner vérifie les montages physiques et refuse les
  correspondances absentes/ambiguës.
- Sur Unraid, `production/v2/host/unraid-share-audit.py` compare en
  lecture seule la topologie configurée avec les shares, les disques
  réellement montés, les pools et les fichiers déjà présents.
  Une différence bloque le feu vert à la migration.
- Les contrôles d'inode/device, hardlinks, pins sur le même disque,
  versions de guards, références Arr/qBit, symlinks et filesystem
  restent obligatoires. Aucune valeur d'environnement ne désactive
  ces protections.
- L'activation de `Cleaner enabled=true` avec
  `dry_run=false` **ne doit jamais se faire sans QA spécifique**
  et sans confirmation de la couverture des montages.
