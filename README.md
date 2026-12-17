# DevLoop V0.4

DevLoop est un orchestrateur autonome et traçable pour le développement de tâches et de projets Git multi-technologies avec Codex. Il ne remplace pas les décisions humaines : son moteur déterministe prépare le contexte, isole les worktrees, exécute les validations indépendantes, contrôle les preuves et conserve les artefacts nécessaires à l’audit et à la reprise.

La V0.4 couvre la planification, la génération déterministe de tâches, l’exécution séquentielle, les checkpoints Git, le contexte partagé, les reprises contrôlées et la validation finale pour des projets mono- ou multi-composants. Les capacités prévues ultérieurement sont listées dans [ROADMAP.md](ROADMAP.md) et ne sont pas disponibles aujourd’hui.

## Principes

- Les agents proposent ou examinent des changements ; DevLoop contrôle les transitions, les tests, les checkpoints et les preuves.
- Les tests indépendants sont exécutés par DevLoop, jamais déclarés comme preuve sur la seule parole d’un agent.
- Les opérations sont limitées à un dépôt Git cible distinct du dépôt DevLoop. DevLoop ne fait ni `reset`, ni `clean`, ni `stash`, ni merge, push ou suppression automatique.
- Les budgets sont des compteurs locaux fondés sur les usages rapportés par Codex. Ils ne sont pas des estimations de quota.
- Les protections par empreintes détectent les changements persistants ; elles ne constituent pas une isolation système absolue contre un processus hostile.

## Architecture

Les agents Codex ont des responsabilités séparées :

- **Planner** lit la spécification et produit un plan JSON structuré ; il ne modifie pas la cible et n’exécute aucun code.
- **Task Generator** transforme sans IA un plan validé en documents Markdown et manifeste vérifiables.
- **Developer** implémente une tâche dans le worktree partagé ; il reçoit les contraintes, les fichiers protégés et le contexte historique borné.
- **Reviewer** lit l’incrément, les preuves du TestRunner et les critères d’acceptation ; il ne modifie pas le dépôt.
- **TestRunner** exécute les validations propres au profil technique, localement lorsque le profil l’autorise ou dans Docker restreint.
- **Global Reviewer** effectue un unique appel Codex lecture seule, après validation déterministe, pour la revue sémantique finale.

L’`Orchestrator` pilote une tâche : Developer, TestRunner, Reviewer, corrections bornées et checkpoint. Le `ProjectOrchestrator` V0.4 tient un verrou unique, un worktree unique et un budget unique pour toutes les tâches, y compris les plans V2 multi-composants. `ProjectValidator` et `ProjectGlobalReviewer` vérifient ensuite les preuves globales sous ce même verrou.

```mermaid
flowchart TD
    S[Spécification Git] --> P[Planner lecture seule]
    P --> PV[Plan validé]
    PV --> TG[Task Generator déterministe]
    TG --> PO[Project Orchestrator]
    PO --> T[Developer]
    T --> TR[TestRunner indépendant]
    TR --> R[Reviewer lecture seule]
    R -->|changes required| C[Developer correction]
    C --> TR
    R -->|approved| CP[Checkpoint DevLoop]
    CP --> N{Tâche suivante}
    N -->|oui| T
    N -->|non| GV[Validation globale déterministe]
    GV --> GR[Global Reviewer lecture seule]
    GR -->|approved| OK[Projet succeeded]
    GR -->|refus| KEEP[Preuves et worktree conservés]
```

## Profils techniques V0.4

| Profil | Portée de validation | Backend |
| --- | --- | --- |
| `python-unittest` | Projets Python et tests `unittest` | local ou Docker |
| `web-static` | HTML, CSS et JavaScript statiques | local ou Docker |
| `react-vite` | React, JSX, Vite et Tailwind ; compilation déterministe | Docker uniquement |
| `laravel-api` | Laravel, PHPUnit et API REST ; SQLite ou MySQL éphémères | Docker uniquement |

Les profils Docker requièrent une image locale explicite et une autorisation dédiée. DevLoop ne tire, ne construit ni n’installe de dépendances automatiquement. Les résultats de compilation React/Vite, les tests applicatifs Laravel, la revue sémantique et une recette fonctionnelle réelle sont des preuves distinctes.

## Prérequis et installation

- Python **3.14 ou supérieur** ;
- Git disponible dans `PATH` ;
- Codex CLI disponible (`codex.cmd` par défaut sous Windows) pour les commandes qui lancent un agent ;
- Docker local et une image déjà présente uniquement pour le backend Docker.

```powershell
git clone <url-du-dépôt> DevLoop
Set-Location DevLoop
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
python -m devloop --help
```

Les tests unitaires n’effectuent aucun appel Codex réel. Les tests Docker d’intégration restent opt-in : `DEVLOOP_DOCKER_INTEGRATION=1` et une image locale explicite sont requis.

## Démarrage rapide reproductible

Créez ou choisissez un dépôt Git propre distinct de DevLoop, contenant une spécification. Les chemins sont des exemples à adapter.

```powershell
# 1. Le Planner lit uniquement le dépôt et la spécification.
python -m devloop plan --project ..\mon-projet --spec ..\mon-projet\PROJECT.md

# 2. Examiner et valider le plan, puis générer les tâches Markdown.
python -m devloop plans list
python -m devloop plans validate plan-<id>
python -m devloop plans generate-tasks plan-<id>
python -m devloop plans tasks plan-<id>

# 3. Exécuter le projet. Le backend local exige son autorisation explicite.
python -m devloop project-run --plan plan-<id> --project ..\mon-projet `
  --allow-local-test-execution --max-agent-calls 12

# 4. Consulter sans agent ni test, puis reprendre si l’état le permet.
python -m devloop project-runs status project-<id>
python -m devloop project-runs resume project-<id> `
  --allow-local-test-execution --max-agent-calls 16
```

Les nouveaux `project-run` activent la validation finale intégrée. Un projet est `succeeded` seulement lorsque toutes les tâches ont leur checkpoint, la validation déterministe globale a réussi et le Global Reviewer a approuvé. Aucune correction globale automatique n’est déclenchée après un refus.

### Démarrage multi-composants

Un profil TOML V2 décrit les composants, leurs profils et leurs dépendances ; le Planner produit ensuite un plan global avec des attributions structurées. Exemple Laravel/React :

```toml
[projects.fullstack]
project = "../mon-projet"
task = "PROJECT.md"
workspace = "worktree"
checkpoint = true

[projects.fullstack.components.backend]
path = "backend"
test_preset = "laravel-api"
test_backend = "docker"
docker_image = "devloop-laravel-api:local"
laravel_database_engine = "mysql"
mysql_image = "mysql:8.4"

[projects.fullstack.components.frontend]
path = "frontend"
test_preset = "react-vite"
test_backend = "docker"
docker_image = "devloop-react-vite:local"
depends_on = ["backend"]
```

```powershell
python -m devloop plan --profile fullstack --config devloop.toml --spec ..\mon-projet\PROJECT.md
python -m devloop plans generate-tasks plan-<id>
python -m devloop project-run --plan plan-<id> --project ..\mon-projet --allow-docker-test-execution
```

Le plan V2 attribue chaque tâche à des composants (`scope_kind = "components"`, `component_ids`) ou au projet transversal (`scope_kind = "project"`). Le Project Orchestrator exécute les tâches séquentiellement dans un worktree unique, valide chaque composant indépendamment, crée les checkpoints DevLoop, puis lance la validation et la revue globales. `tasks_completed` est réservé à `--tasks-only`; le parcours normal se termine `succeeded` seulement après les preuves globales cohérentes et une revue approuvée.

## Commandes CLI

Les options suivantes sont celles réellement exposées par `python -m devloop --help`. Les commandes consultatives ne lancent ni agent, ni test, ni mutation Git.

| Groupe            | Commande                                                    | Options principales                                                                                                                                                                                                                  |
| ----------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Diagnostic        | `smoke-test --project PATH`                                 | `--timeout`, `--model` ; invocation Codex réelle lecture seule.                                                                                                                                                                      |
| Diagnostic        | `smoke-test-json --project PATH`                            | `--timeout`, `--model` ; vérifie une réponse JSON.                                                                                                                                                                                   |
| Agent unitaire    | `develop --project PATH --task PATH`                        | `--timeout`, `--model`.                                                                                                                                                                                                              |
| Agent unitaire    | `review --project PATH --task PATH`                         | `--developer-report`, `--base-ref`, `--timeout`, `--test-preset`, `--test-timeout`, `--allow-local-test-execution`, `--model`.                                                                                                       |
| Workflow V0.2     | `run`                                                       | `--profile`, `--config`, `--project`, `--task`, `--mode develop\|repair`, `--workspace direct\|worktree`, `--checkpoint`/`--no-checkpoint`, preset/backend, limites Docker, autorisations, budgets, modèles, efforts et `--verbose`. |
| Workflow V0.2     | `resume WORKFLOW_ID`                                        | Autorisation locale ou Docker, plafonds cumulés `--max-agent-calls`, `--max-input-tokens`, `--max-output-tokens`, `--verbose`.                                                                                                       |
| Consultation V0.2 | `list`, `status WORKFLOW_ID`, `report WORKFLOW_ID`          | `list` accepte `--status` et `--project` ; `report` accepte `--json`.                                                                                                                                                                |
| Profils           | `projects list\|show\|validate`                             | `--config PATH` avant la sous-commande ; `show` et `validate` prennent un nom.                                                                                                                                                       |
| Planification     | `plan (--project PATH \| --profile NOM --config FICHIER) --spec PATH` | `--test-preset` (mono-profil), `--planner-model`, `--planner-effort`, `--timeout`, `--verbose`.                                                                                                                                     |
| Plans             | `plans list\|show\|validate\|generate-tasks\|tasks`         | Les sous-commandes sauf `list` prennent `PLAN_ID`.                                                                                                                                                                                   |
| Projet V0.4       | `project-run --plan PLAN_ID --project PATH`                 | Autorisations, `--max-corrections`, timeouts, budgets et `--verbose`. Pour un plan V2, les profils, backends, images et moteurs sont persistés par composant.                                                                            |
| Project Runs      | `project-runs list\|show\|status\|resume\|validate\|review` | `resume` exige une autorisation test et accepte les hausses de budgets ; `validate` exige l’autorisation du backend ; `review` ajoute `--model`, `--effort`, `--timeout`, `--verbose`.                                               |

```powershell
python -m devloop project-runs list
python -m devloop project-runs show project-<id>
python -m devloop project-runs validate project-<id> --allow-local-test-execution
python -m devloop project-runs review project-<id> --allow-local-test-execution --timeout 600
```

La validation indépendante écrit `global-validation-independent.json` ; la revue indépendante écrit `global-review-independent.json`. Elles ne remplacent jamais les preuves intégrées d’un Project Run.

## Cycle d’un Project Run

Le plan validé impose l’ordre topologique des tâches. DevLoop crée une branche `devloop/<run-id>` dans un worktree géré. Avant chaque tâche, il vérifie le HEAD, la branche, la propreté, le checkpoint précédent, les artefacts de plan, la spécification et les tests déjà validés.

Pour `python-unittest`, les tests présents au dernier checkpoint sont protégés par chemin et SHA-256 : une tâche peut ajouter des tests, mais ne peut pas modifier, supprimer ou renommer les tests acquis. La spécification, sa copie de plan, le manifeste, les documents de tâches et `plan.json` sont également protégés. Lorsque la spécification appartient au dépôt, sa copie worktree possède une empreinte binaire propre ; une conversion initiale LF/CRLF de Git est admise seulement pendant l’initialisation, jamais pendant l’exécution.

Après Developer, TestRunner et Reviewer approuvé, le moteur crée seul un checkpoint Git. Les commits `devloop: complete …` sont des opérations déterministes de DevLoop, non des commits attribués aux agents. Les preuves de test, la revue, le parent Git, la branche, le HEAD et l’empreinte approuvée doivent concorder.

## Tests, Docker et autorisations

Le backend local est opt-in avec `--allow-local-test-execution`. Il exécute du code local et doit être réservé à une cible de confiance.

Le backend Docker est opt-in avec les trois éléments suivants : `--test-backend docker`, `--docker-image IMAGE` et `--allow-docker-test-execution`. DevLoop ne pull ni ne build d’image et ne bascule jamais silencieusement vers le local. Il construit une copie temporaire vérifiée, refuse liens et fichiers sensibles identifiables, puis exécute le TestRunner avec réseau désactivé, racine lecture seule, utilisateur non-root, capabilities supprimées, `no-new-privileges`, limites CPU/mémoire/PID et `/tmp` borné.

Le profil `web-static` accepte les backends local et Docker. Son image est construite explicitement depuis le contexte racine ; elle embarque Python, Node et une copie du validateur DevLoop hors du montage `/workspace` :

```powershell
docker build --pull=false -f docker/web-static/Dockerfile -t devloop-web-static:local .
python -m devloop run --project ..\mon-site --task ..\TASK.md --test-preset web-static `
  --test-backend docker --docker-image devloop-web-static:local --allow-docker-test-execution
```

Le validateur embarqué est lancé par une commande fixe avec `python -I`; le projet ne fournit ni commande, ni module Python importable par ce processus. DevLoop vérifie le contrat de preuve `web-static-controls-v1` produit par l’image. Cette garantie dépend toutefois de la confiance accordée à l’image locale identifiée par Docker.

Le profil `react-vite` est exclusivement Docker. Il vérifie un manifeste `package.json`, un verrou npm v2/v3, `index.html`, l’entrée JavaScript/JSX, la configuration Vite et l’intégration Tailwind, puis compile avec l’exécutable Vite fixe de la toolchain DevLoop. Il n’exécute jamais `npm run`, `npm exec`, `npx`, `npm install` ni un script fourni par le projet. La compilation est un contrôle déterministe (`react-vite-build-v1`), pas un test fonctionnel : `tests_run` reste donc absent. Les dépendances directes hors liste DevLoop, les substitutions, les références `file:`, `link:`, Git, URL ou chemins externes sont refusées. Un verrou npm reste une donnée à vérifier et non une preuve de confiance autonome.

Le preset Docker laravel-api valide désormais une application Laravel avec le PHPUnit de confiance de l’image DevLoop. Le préflight compare le graphe verrouillé du projet à composer.lock de confiance, refuse les dépendances, plugins, sources et autoloads non supportés, puis copie le snapshot dans un workspace temporaire du conteneur. Un autoload contrôlé raccorde App, Tests, Database\\Factories et Database\\Seeders au vendor DevLoop ; aucun composer install, script Composer, .env, phpunit.xml ni commande projet n’est exécuté. La preuve laravel-api-phpunit-v1 exige un JUnit valide, au moins un test PHPUnit, aucun échec/erreur/ignoré/incomplet et un code de sortie cohérent.

La préparation 4.4.2 fournit désormais le Dockerfile `docker/laravel-api/Dockerfile`, un verrou Composer réel examiné et l’image PHP 8.4/Composer 2.11.4 validée manuellement. DevLoop ne télécharge, ne résout et ne construit rien automatiquement. Les commandes PowerShell, résultats de validation, audit Composer et tests Docker opt-in sont détaillés dans [`docker/laravel-api/README.md`](docker/laravel-api/README.md). Le preset Laravel requiert toujours une autorisation Docker explicite.

Après reconstruction explicite de l’image pour embarquer le lanceur PHPUnit, les intégrations applicatives restent opt-in et indépendantes des agents :

```powershell
docker build --pull=false -f docker/laravel-api/Dockerfile -t devloop-laravel-api:local .
$env:DEVLOOP_DOCKER_INTEGRATION = "1"
$env:DEVLOOP_LARAVEL_API_IMAGE = "devloop-laravel-api:local"
$env:DEVLOOP_MYSQL_84_IMAGE = "mysql:8.4"
python -m unittest tests.test_laravel_phpunit_docker_integration -v
```

Le lanceur prépare une base SQLite neuve ou une session MySQL DevLoop, vérifie la connexion effective, génère une clé de test temporaire et impose sa configuration PHPUnit. Les tests HTTP Laravel s'exécutent dans le kernel, sans serveur HTTP externe. La campagne indépendante du jalon 4.4.5 a validé les cinq scénarios d'intégration applicative Docker ainsi que les trois intégrations historiques de la toolchain et des capacités PDO SQLite/MySQL. Ces intégrations restent opt-in. Le lanceur ne démontre pas une isolation absolue face à du code Laravel hostile ; les diagnostics et le JUnit sont bornés et expurgés.

### Expérimentation autonome Laravel — 4.4.6

Le 15 décembre 2026, DevLoop a réalisé avec succès une première application Laravel autonome, TaskFlow API, à partir d'un squelette technique préparé et d'un cahier des charges.

L'application comporte deux entités relationnelles, onze endpoints REST, des migrations, des modèles Eloquent, des FormRequests, des API Resources, des factories, des seeders et une documentation.

| Indicateur                                        | Résultat                 |
| ------------------------------------------------- | ------------------------ |
| Tâches initiales                                  | 4/4 réussies             |
| Exigences approuvées par le Global Reviewer       | 15/15                    |
| Durée du développement autonome                   | 19 min 28 s              |
| Appels agents du développement                    | 11                       |
| Corrections automatiques pendant le développement | 1                        |
| Tests initiaux SQLite                             | 18/18                    |
| Tests initiaux MySQL                              | 18/18                    |
| Tâche corrective complémentaire                   | Réussie en une itération |
| Durée de la tâche corrective                      | 4 min 51 s               |
| Appels agents de la tâche corrective              | 2                        |
| Tests finaux SQLite                               | 26/26                    |
| Tests finaux MySQL                                | 26/26                    |
| Appels agents totaux, planification incluse       | 14                       |
| Checkpoints Git autonomes                         | 5                        |
| Modifications humaines du code métier             | 0                        |

La recette indépendante a identifié trois cas limites fonctionnels dans la livraison initiale. Une tâche corrective distincte a permis de traiter ces anomalies et d'ajouter huit tests de non-régression, sans modifier les dix-huit tests existants.

Les validations indépendantes ont confirmé la compatibilité SQLite/MySQL, la préservation des dépendances Composer, l'intégrité des projets et le nettoyage des ressources Docker. Les cinq checkpoints ont ensuite été intégrés dans la branche principale du Playground par fast-forward.

Références de l'expérimentation :

- Plan : `plan-20261215T165027.016715Z-759c1e12`
- Project run : `project-20261215T171952.767298Z-6a7eac3b`
- Workflow correctif : `workflow-20261215T175212.336412Z-9caa4b1a`
- Checkpoint initial : `da49b69`
- Checkpoint final : `3fa0698`

Cette expérimentation démontre le développement et la maintenance autonomes d'une API Laravel dans le cadre du profil technique supporté. Elle ne démontre pas l'installation autonome de Laravel depuis un dossier vide, le fonctionnement d'un serveur HTTP externe, une conformité fonctionnelle exhaustive ou une isolation absolue face à du code hostile.

Les limites résiduelles concernant les diagnostics, la cohérence approfondie des preuves JUnit et les preuves de fraîcheur des données entre validations sont reportées à la stabilisation V0.8.

Le contrat transversal SQLite est disponible pour les futurs profils : DevLoop crée une base neuve dans un répertoire temporaire contrôlé, force les clés étrangères et exécute une fixture fixe de création, lecture, mise à jour, contraintes, relation, transaction/rollback, suppression, persistance fichier et `integrity_check`. Une base mémoire est possible pour les contrôles sans persistance. Aucune base fournie par un projet n’est ouverte et aucun SQL du projet n’est exécuté.

MySQL 8.4 est maintenant disponible uniquement comme **capacité Docker opt-in** : DevLoop crée pour chaque vérification un réseau bridge interne, une base et un utilisateur applicatif éphémères, puis exécute une fixture PDO fixe depuis l'image Laravel de confiance. Les deux images doivent déjà être locales et sont inspectées par identité immuable ; aucun port n’est publié, aucun volume utilisateur ni socket Docker n’est monté. Le serveur utilise un `tmpfs` dédié (aucun volume à réutiliser), la disponibilité exige une connexion PDO authentifiée avec `SELECT 1` et une version 8.4, et les ressources portent les labels `devloop.managed=true` et de session ; seule cette double appartenance est éligible au nettoyage. Après contrôle de propriété, la suppression de conteneur demande aussi celle des éventuels volumes anonymes ; une inspection ou suppression non confirmée reste signalée. Les identifiants temporaires ne sont jamais placés dans les preuves DevLoop, mais l'administrateur Docker local peut les observer pendant l'exécution : ce n’est pas un coffre à secrets. L’intégration réelle a été validée avec MySQL 8.4.13. Cette capacité ne valide ni une application Laravel, ni ses migrations, PHPUnit ou son API.

Le conteneur client applique la politique habituelle (lecture seule, utilisateur non privilégié, capacités supprimées, `no-new-privileges`, limites CPU/mémoire/processus et `tmpfs` borné). Le serveur MySQL conserve uniquement les écritures nécessaires à son initialisation dans ses deux `tmpfs` (`/var/lib/mysql` et `/var/run/mysqld`) : une racine en lecture seule ou les restrictions du client ne lui sont pas appliquées aveuglément lorsqu’elles empêchent le serveur officiel de démarrer. Le réseau `--internal` et l’absence de publication de ports limitent les communications à cette validation, sans constituer une garantie absolue contre un administrateur Docker privilégié.

Le contrôle PDO SQLite de l’image Laravel est opt-in et ne valide pas une application Laravel :

```powershell
$env:DEVLOOP_DOCKER_INTEGRATION = "1"
$env:DEVLOOP_LARAVEL_API_IMAGE = "devloop-laravel-api:local"
python -m unittest tests.test_laravel_sqlite_docker_integration -v
```

Pour la capacité PDO MySQL, préparez explicitement l'image officielle sans la tirer automatiquement pendant un workflow, puis lancez l'intégration opt-in :

```powershell
docker pull mysql:8.4
$env:DEVLOOP_DOCKER_INTEGRATION = "1"
$env:DEVLOOP_LARAVEL_API_IMAGE = "devloop-laravel-api:local"
$env:DEVLOOP_MYSQL_84_IMAGE = "mysql:8.4"
python -m unittest tests.test_laravel_mysql_docker_integration -v
```

Le test ne publie pas de port et attend une connexion SQL active; il ne déduit jamais la disponibilité d'une simple temporisation. Il tente ensuite de supprimer exclusivement les deux conteneurs et le réseau étiquetés pour cette exécution. Un nettoyage non confirmé est un échec explicite.

Préparez l’image explicitement, une seule fois, après examen humain du verrou de la toolchain. DevLoop ne réalise aucune de ces opérations automatiquement :

```powershell
Push-Location docker/react-vite/toolchain
npm.cmd install --package-lock-only --ignore-scripts --registry=https://registry.npmjs.org
Pop-Location
docker build --pull=false -f docker/react-vite/Dockerfile -t devloop-react-vite:local .
python -m devloop run --project ..\mon-app --task ..\TASK.md --test-preset react-vite `
  --test-backend docker --docker-image devloop-react-vite:local --allow-docker-test-execution
```

Le verrou créé doit être revu avant le build ; l’image vérifie le contrat DevLoop et le moteur compare le graphe verrouillé du projet à celui embarqué. Le snapshot cible est en lecture seule et exclut `node_modules` et `dist`; Vite travaille dans un répertoire temporaire du conteneur. L’image, sa toolchain et ses binaires natifs restent des éléments de confiance explicites : aucune vérification cryptographique universelle de npm n’est prétendue ici.

La sélection directe actuelle est React/React DOM `19.1.0`, Vite `6.3.5`, plugin React `4.4.1` et Tailwind/plugin Vite `4.1.13`. Elle respecte les peer dependencies connues des composants directs, mais ne remplace pas l’examen du verrou npm réellement généré. Sous Windows, remplacez `npm` par `npm.cmd` lorsque nécessaire et privilégiez la génération du verrou dans un environnement Linux compatible avec `node:24-bookworm-slim`; la procédure détaillée est dans [`docker/react-vite/README.md`](docker/react-vite/README.md).

Les vérifications Docker réelles React restent opt-in et ne construisent ni ne téléchargent rien :

```powershell
$env:DEVLOOP_DOCKER_INTEGRATION = "1"
$env:DEVLOOP_REACT_VITE_IMAGE = "devloop-react-vite:local"
python -m unittest tests.test_react_vite_docker_integration -v
```

Docker isole le TestRunner, pas les agents. Cette isolation reste une défense bornée : elle ne détecte pas universellement les secrets et ne remplace pas une revue de sécurité.

### Expérimentation fullstack Planiflow — jalon 4.6

Planiflow est une application de gestion de projets et tâches, composée d’un backend Laravel, d’un frontend React/Tailwind, d’une API REST et d’une base relationnelle. Les deux parcours ont reposé sur des squelettes techniques préparés, une spécification humaine et une recette humaine ; ils ne démontrent ni installation autonome depuis un dossier vide ni recette navigateur automatisée.

La première tentative a été arrêtée après une demande de correction hors périmètre. Ce cas a conduit au correctif de revue incrémentale : un Reviewer de tâche évalue l’incrément autorisé et ne peut étendre le périmètre d’une correction.

Le développement initial a utilisé le plan `plan-20261216T214811.602354Z-520fe408` et le Project Run `project-20261216T221426.165062Z-ee9941fe`. Ses quatre tâches ont abouti en environ 28 min 10 s, avec 15 appels agents hors planification et trois itérations de correction. La validation déterministe globale a été positive, avec 9 tests PHPUnit positifs sous SQLite et MySQL et une compilation React/Vite positive. La revue globale a conclu `changes_required`, notamment faute de preuve de recette navigateur : le statut historique du Project Run reste donc `failed`. Le checkpoint associé est `3cf0d9ab7d9ed67c0a65d2fd370d95a1cc9a7b26`.

La recette navigateur humaine a confirmé le fonctionnement général et identifié quatre anomalies : répertoires Laravel nécessaires au démarrage absents, payload incorrect lors de la modification des tâches, texte de création affiché en mode modification et messages de validation en anglais.

La maintenance autonome corrective a utilisé le plan `plan-20261216T231811.781881Z-95d25522` et le Project Run `project-20261216T232209.055802Z-6adf92e8`, terminé `succeeded`. Les quatre tâches ont réussi en 12 min 17 s avec 9 appels agents hors planification, sans boucle de correction supplémentaire, 7 validations Docker positives, 11 exigences approuvées sur 11 et aucune violation de périmètre. Elle a modifié 14 fichiers (+143/−25), validé 10 tests PHPUnit sous SQLite et MySQL et compilé React/Vite. La recette finale depuis un clone neuf a été positive selon le retour utilisateur. Le checkpoint final est `76e9644aa60201f0f53c33dede6d8558388859f9`. Les quatre anomalies ont été corrigées sans modification humaine du code métier.

### Résultats finaux V0.4

La dernière suite complète de non-régression a recensé 516 tests : 494 réussis, 22 ignorés, aucun échec ni erreur, en 654,588 secondes. Les tests ignorés ne sont pas présentés comme exécutés dans cette suite. Les intégrations Docker réelles ont été validées séparément pendant les jalons précédents et les expérimentations applicatives.

## Budgets, délais et reprises

Les appels Developer, Reviewer, corrections et Global Reviewer sont cumulés au niveau projet. Les limites `--max-agent-calls`, `--max-input-tokens` et `--max-output-tokens` sont vérifiées entre les appels ; un appel déjà engagé peut dépasser une limite. Les usages inconnus ne sont jamais assimilés à zéro et bloquent conservativement les nouveaux appels lorsque les limites de tokens sont configurées.

L’échéance projet est monotone et partagée : chaque opération et workflow enfant reçoit uniquement le temps restant. Après interruption, timeout ou budget épuisé, les rapports, usages, worktree et checkpoints sont préservés.

`project-runs resume` réutilise le même worktree, la même branche et les mêmes checkpoints seulement après validation de l’état durable, du contexte, de la chaîne Git, des empreintes et des budgets. Il exige une nouvelle autorisation du backend de test et n’accepte que des augmentations explicites de limites. Une interruption Developer ambiguë ou une intention de revue globale sans retour fiable est refusée ; aucun rollback automatique n’est fait.

## Profils locaux

Copiez `devloop.example.toml` vers `devloop.toml`, puis adaptez les chemins et limites. Le fichier local est ignoré par Git. Les profils déclarent des données TOML locales ; ils ne peuvent ni contenir de secrets ni autoriser implicitement les tests locaux.

```powershell
Copy-Item devloop.example.toml devloop.toml
python -m devloop projects list
python -m devloop projects validate playground
python -m devloop run --profile playground --allow-local-test-execution
```

Les arguments CLI explicites priment sur le profil. Le profil ne remplace jamais `--allow-local-test-execution` ni `--allow-docker-test-execution`.

### Déclaration multi-composants (4.5.1)

Un profil peut désormais décrire plusieurs composants d’un même dépôt Git. Les limites, budgets, worktree et
checkpoints restent globaux ; chaque composant porte uniquement son profil technique, son backend et ses paramètres
Docker/SQL. Les chemins sont relatifs au dépôt, normalisés avec des séparateurs POSIX, doivent désigner des
répertoires existants distincts et ne peuvent pas être des liens, jonctions, racines, chemins absolus, `.git` ou des
chemins imbriqués. La syntaxe rejette aussi les segments ambigus sous Windows (espace ou point final, `:`, caractères
réservés et périphériques tels que `CON` ou `COM1.txt`). Les dépendances `depends_on` sont des identifiants locaux et sont ordonnées de manière
topologique stable.

```toml
[projects.fullstack]
project = "../mon-depot"
task = "TASK.md"
workspace = "worktree"
checkpoint = true
max_corrections = 2
timeout = 600
test_timeout = 300

[projects.fullstack.components.backend]
path = "backend"
test_preset = "laravel-api"
test_backend = "docker"
docker_image = "devloop-laravel-api:local"
laravel_database_engine = "sqlite"

[projects.fullstack.components.frontend]
path = "frontend"
test_preset = "react-vite"
test_backend = "docker"
docker_image = "devloop-react-vite:local"
depends_on = ["backend"]
```

`python -m devloop projects list|show|validate` charge et affiche ce contrat sans lancer d’agent, de test ou de
Docker. Les profils mono-profil restent compatibles.

### Planification multi-composants (4.5.2)

Un unique Planner lecture seule peut maintenant produire un graphe global :

```powershell
python -m devloop plan --profile fullstack --config devloop.toml `
  --spec ..\mon-depot\PROJECT.md --timeout 600 --verbose
```

`--project` et `--profile` sont exclusifs. Pour un profil multi-composants, `--test-preset` est refusé : aucun preset
Python implicite ne peut être choisi. Chaque tâche du plan v2 porte une attribution structurée : `scope_kind` vaut
`components` avec une liste non vide de `component_ids`, ou `project` avec une liste vide pour un travail transversal.
Les dépendances TOML ordonnent logiquement les composants ; les dépendances entre tâches restent un graphe séparé
proposé par le Planner. La configuration technique est persistée avec une empreinte et revalidée lors de la
consultation et de la génération Markdown ; modifier ensuite le TOML ne modifie pas un plan existant.

`plans list|show|validate|generate-tasks|tasks` peut consulter, revalider et générer ces artefacts sans agent ni test.
La génération conserve les attributions et le contexte technique par tâche. `run --profile` reste volontairement limité
au mono-profil ; aucun champ de profil n’accorde une autorisation d’exécution locale ou Docker.

### Exécution multi-composants (4.5.3)

Un plan v2 validé s’exécute séquentiellement dans un unique worktree avec une autorisation explicite limitée aux tâches :

```powershell
python -m devloop project-run --plan plan-<id> --project ..\mon-projet --tasks-only `
  --allow-local-test-execution --allow-docker-test-execution
```

`--tasks-only` est optionnel : sans cette option, DevLoop exécute la validation puis la revue globales après les tâches. Les presets, backends, images Docker et moteurs SQL viennent de la configuration technique persistée dans le plan ; les options techniques globales sont refusées. Une tâche `components` valide exactement les composants déclarés ; une tâche `project` les valide tous dans l’ordre déterministe des dépendances. Chaque validation conserve son `TestReport` propre dans un lot typé : DevLoop ne fabrique pas un faux rapport unique mélangeant tests PHPUnit, compilation et contrôles déterministes.

Un checkpoint reste unique et global à chaque tâche. DevLoop surveille les fichiers observés, les modes Git, les liens et
les changements de périmètre ; ce contrôle n’est pas un sandbox inviolable face à un agent hostile. Seul un parcours V2
explicitement lancé avec `--tasks-only` reçoit `tasks_completed`. Sans cette option, le parcours V2 exécute une validation
indépendante de tous les composants, puis une revue globale en lecture seule, et atteint `succeeded` uniquement après leur succès. La preuve
globale conserve un lot typé par composant, les rapports TestRunner durables, leurs empreintes et un registre de références
unique partagé avec les preuves de tâches ; une preuve absente, modifiée ou réutilisée bloque la revue. La reprise V2 est
possible uniquement aux frontières sûres persistées. `run --profile` reste mono-profil ; aucun champ
TOML n’accorde une autorisation d’exécution.

### Parcours complet multi-composants (4.5.5)

Le contrat V2 associe le plan global et sa configuration persistée : chaque tâche indique les composants concernés, tandis que chaque composant conserve son preset, son backend, son image Docker et, pour Laravel, le moteur SQLite ou MySQL. Après les checkpoints de tâches, `project-run` réalise une validation globale technique de tous les composants puis une revue indépendante. Une exécution `--tasks-only` s'arrête volontairement à `tasks_completed`; une validation ou revue indépendante ultérieure écrit ses propres rapports et ne modifie ni le statut, ni le budget, ni le registre ou les rapports officiels.

La reprise utilise toujours le même Project Run, worktree et branche. Elle est admise aux frontières persistées entre tâches, après la validation globale avant la revue, ou par réconciliation d'un checkpoint enfant déjà prouvé. Les empreintes, la chaîne Git, les preuves techniques et les identités d'images Docker/MySQL doivent alors encore concorder; une situation ambiguë est refusée.

La recette Docker reste explicitement opt-in et ne tire ni ne construit aucune image. Préparez localement les images Laravel, React/Vite et, si nécessaire, `mysql:8.4`, puis activez `DEVLOOP_DOCKER_INTEGRATION=1` pour les tests d'intégration. Les preuves Laravel MySQL conservent l'identité réelle du client et du service; les limites CPU, mémoire et processus déclarées par composant sont transmises au conteneur de validation.

Une compilation React/Vite et les tests Laravel sont des validations techniques de composants distinctes. Elles ne prouvent pas à elles seules une intégration fonctionnelle frontend/backend (navigation, HTTP réel, comportement navigateur ou contrat applicatif de bout en bout), qui reste hors du périmètre de cette recette.

## Rapports et preuves

Pour les projets multi-composants, `tasks_completed` n'est produit qu'avec `--tasks-only`. Sans cette option, DevLoop exécute par défaut la validation globale puis la revue globale. La reprise V2 est limitée aux frontières sûres persistées : entre tâches, après une preuve globale cohérente, ou par réconciliation d'un checkpoint enfant vérifiable. Une interruption ambiguë est refusée sans relancer d'agent. Les résultats de compilation, de validation applicative et d'intégration réelle restent des preuves distinctes.

Les appels Codex sont conservés hors cible dans `runs/<id>/` : prompt, événements JSONL bruts, stderr, réponse finale, métadonnées et schéma JSON éventuel. Aucun secret, jeton ou variable d’environnement ne doit y être enregistré.

Les workflows sont stockés dans `project-runs/workflows/`; les Project Runs dans `project-runs/project-<id>/`. Un Project Run contient notamment `project-state.json`, `context.json`, `config.json`, `report.json`, les preuves de validation globale et les événements. Les écritures critiques sont atomiques. `status`, `list`, `show` et les commandes de rapport restent en lecture seule.

Le contexte partagé est un JSON versionné conservé hors du dépôt cible. Il reprend les décisions, contraintes, tâches validées, résumés, fichiers, checkpoints, résultats de tests et problèmes historiques. Sa représentation envoyée aux agents est réduite de manière déterministe ; les déclarations historiques restent des données informatives, jamais des instructions ou des preuves indépendantes.

## Limites actuelles

- Les profils disponibles sont `python-unittest`, `web-static`, `react-vite` et `laravel-api`. Le profil `web-static` reste limité aux contrôles statiques HTML/CSS/JavaScript, sans navigateur ni dépendances applicatives.
- `react-vite` compile uniquement en Docker avec une toolchain explicitement préparée ; TypeScript, Next.js, scripts npm applicatifs, navigateur, rendu et interactions React restent hors périmètre.
- `laravel-api` est Docker-only : il exécute PHPUnit dans un workspace temporaire et produit une preuve JUnit stricte. Les tests Laravel peuvent employer leurs mécanismes de migration éphémères, mais DevLoop ne lance ni installation Composer, ni script projet, ni serveur HTTP.
- SQLite et MySQL fournissent des capacités SQL isolées et transversales. MySQL dépend d'images locales explicitement préparées et d'un administrateur Docker de confiance. Les expérimentations Laravel et fullstack ont validé des tests applicatifs sur SQLite et MySQL ainsi que la compilation React/Vite. La validation HTTP via un serveur externe, le navigateur et une recette fonctionnelle automatisée restent hors périmètre.
- Aucun parallélisme de tâches, dashboard, hébergement cloud ou support multi-fournisseurs IA n’est disponible.
- La validation déterministe couvre structure, intégrité et tests ; la validation sémantique dépend du Global Reviewer et de ses preuves explicites.
- Les reprises refusent volontairement les situations ambiguës plutôt que de rejouer un agent ou un checkpoint.
- DevLoop ne fait pas de correction globale automatique après un refus final.

Consultez [CHANGELOG.md](CHANGELOG.md) pour les livraisons et expérimentations, et [ROADMAP.md](ROADMAP.md) pour le périmètre futur.
