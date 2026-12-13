# DevLoop

## Planification de projet (V0.3)

`plan` produit un plan structuré, persistant et non exécutable depuis un cahier des charges Markdown. Le Planner est en lecture seule : il ne lance ni code, ni tests, ni Docker, et ne modifie ni le dépôt ni la spécification.

```powershell
python -m devloop plan --project ../MyProject --spec ../MyProject/PROJECT.md --planner-model <modele> --timeout 300
python -m devloop plans list
python -m devloop plans show PLAN_ID
python -m devloop plans validate PLAN_ID
```

Les plans sont conservés dans `plans/PLAN_ID/`, hors de la cible, avec la spécification originale, empreintes, configuration, plan, validation et rapport. Les commandes `plans` sont consultatives et ne lancent aucun agent. La validation est structurelle (identifiants, dépendances, cycles, couverture et ordre topologique) ; elle ne garantit pas la qualité architecturale. La sandbox `read-only` réduit les écritures mais ne remplace pas une isolation absolue.

Le Planner prend les décisions courantes, simples et réversibles, en privilégiant les conventions existantes et les documente comme décisions ou hypothèses. Il réserve un blocage aux contradictions, informations indispensables indéductibles, choix majeurs, autorisations absentes ou risques sérieux. Chaque tâche doit être validable indépendamment par le moteur V0.2 et intégrer ses propres tests ; avec `python-unittest`, elle doit prévoir `python -B -m unittest discover -s tests -v`.

Une fois un plan `valid` enregistré, la génération déterministe prépare uniquement les documents compatibles V0.2, sans lancer agent ni tâche :

```powershell
python -m devloop plans generate-tasks PLAN_ID
python -m devloop plans tasks PLAN_ID
```

Les documents sont sous `plans/PLAN_ID/tasks/`, accompagnés d’un manifeste avec empreintes, dépendances et ordre topologique. La génération refuse un plan bloqué/invalide, toute incohérence d’intégrité et tout document généré modifié ; elle ne constitue pas une autorisation d’exécution.

## Exécution séquentielle d’un projet

`project-run` exécute explicitement les tâches d’un plan valide dans un unique worktree partagé, en ordre topologique. Chaque tâche utilise le moteur V0.2 existant et son checkpoint avant le passage à la suivante.

```powershell
python -m devloop project-run --plan PLAN_ID --project ../MyProject --test-backend docker --docker-image python:3.12-slim --allow-docker-test-execution
python -m devloop project-runs list
python -m devloop project-runs show PROJECT_RUN_ID
python -m devloop project-runs status PROJECT_RUN_ID
python -m devloop project-runs resume PROJECT_RUN_ID --allow-local-test-execution --max-agent-calls 12
```

`project-runs status` est consultatif : il n'exécute ni agent, ni test, ni mutation Git. `project-runs resume` exige une nouvelle autorisation explicite du backend de tests et ne reprend qu'à une frontière durable entre tâches. Il vérifie le dépôt, le worktree, la branche, les empreintes du plan et des tâches, le contexte, les checkpoints et les preuves de budget. Seules des augmentations explicites de limites sont admises. Une tâche enfant active ou un checkpoint créé mais non finalisé reste refusé jusqu'à une réconciliation dédiée ; DevLoop ne nettoie, ne reset ni ne recrée jamais le worktree.

`project-runs validate PROJECT_RUN_ID` effectue une validation globale déterministe indépendante du cycle d’exécution. Elle vérifie les preuves persistées, l’ordre des tâches, les dépendances, la couverture déclarée des exigences, les checkpoints, les empreintes et les protections, puis relance la suite complète avec le backend enregistré. Les tests locaux exigent `--allow-local-test-execution` ; Docker exige `--allow-docker-test-execution`. Son rapport atomique `global-validation-independent.json` distingue succès, échec de tests et impossibilité technique. Cette étape établit une couverture structurelle ; la validation sémantique reste réservée au Global Reviewer.

`project-runs review PROJECT_RUN_ID` relance d’abord cette validation déterministe puis effectue un unique appel Codex lecture seule au Global Reviewer. Son rapport `global-review-independent.json` couvre chaque exigence exactement une fois, conserve les problèmes historiques et ne modifie ni budget historique, ni checkpoint, ni code.

Les nouveaux `project-run` exécutent aussi cette validation finale avant d’annoncer le succès. Les commandes indépendantes `project-runs validate` et `project-runs review` écrivent respectivement `global-validation-independent.json` et `global-review-independent.json` : elles ne remplacent jamais les preuves auxquelles un Project Run intégré fait référence. Une reprise ne réutilise une preuve finale que si son empreinte, le HEAD, le worktree, le contexte et les artefacts protégés concordent ; une intention de revue sans résultat reste volontairement refusée.

`project-run` et `project-runs resume` affichent immédiatement la tâche active, les étapes Developer, TestRunner, Reviewer, correction et checkpoint, ainsi que les résultats, durées et usages cumulés disponibles. `--verbose` ajoute uniquement les métadonnées d'événements Codex autorisées ; prompts, raisonnement et contenu brut restent masqués. `project-runs list` utilise l'état durable lorsqu'un rapport final n'existe pas encore.

Lorsqu'un workflow enfant s'est arrêté après une étape V0.2 sûre (par exemple après Developer avant Reviewer), `project-runs resume` peut le reprendre sous le verrou global du projet. Le même workflow enfant, le même worktree et son contexte historique sont conservés. Une interruption pendant Developer, ou un checkpoint enfant créé mais non finalisé par le parent, reste explicitement refusé. La commande `status` distingue l'éligibilité du Project Run de celle de son enfant actif.

Si un checkpoint enfant a été créé mais que le parent a été interrompu avant sa finalisation, `project-runs resume` le réconcilie sans relancer d’agent ni créer un second commit. DevLoop exige les preuves persistées de test, revue approuvée, empreinte, branche, parent Git et HEAD ; le contexte et les usages sont alors finalisés de manière idempotente. `status` distingue cette réconciliation de la reprise d’un enfant.

Les rapports sont sous `project-runs/`. L’exécution refuse un plan altéré, obsolète, invalide ou bloqué, ainsi qu’une autorisation de tests absente. Elle ne parallélise pas les tâches et ne reprend pas automatiquement un projet interrompu.

Le budget et l’échéance sont globaux : avant chaque tâche, DevLoop transmet au workflow V0.2 les appels et tokens restants ainsi que le temps restant. Chaque tâche utilise le même worktree et doit produire un checkpoint; son commit de référence est enregistré séparément du commit initial.

Avant chaque tâche, pour le preset `python-unittest`, DevLoop fige par SHA-256 tous les fichiers déjà présents sous `tests/` au dernier checkpoint validé. Le Developer initial et les corrections reçoivent la liste et ne peuvent ni modifier, supprimer ni renommer ces tests ; de nouveaux fichiers restent permis. Les empreintes sont contrôlées après chaque intervention et juste avant le checkpoint. Les nouveaux tests validés deviennent ainsi protégés à la tâche suivante.

Au démarrage, DevLoop fige également le cahier des charges source, sa copie de plan, `plan.json`, le manifeste et les documents de tâches générés (ainsi que les métadonnées du plan). Toute altération arrête le projet sans rollback ni checkpoint de succès et reste consignée dans les rapports workflow et projet. Cette protection par empreintes détecte les modifications persistantes ; elle ne constitue pas une isolation système absolue contre un processus hostile ou des changements transitoires.

Un verrou exclusif est acquis avant la prévalidation et couvre l’intégralité d’un `project-run`, jusqu’à l’écriture de l’état terminal. Sa clé repose sur le `git-common-dir` canonique : le dépôt principal et tous ses worktrees partagent donc le même verrou, y compris face à une autre exécution DevLoop. Les workflows enfants vérifient et réutilisent le lease parent sans réacquisition ; les workflows V0.2 publics acquièrent toujours leur propre lease. Un arrêt brutal peut laisser un fichier de verrou : DevLoop ne le supprime pas automatiquement si sa propriété ne peut pas être établie.

Les budgets projet sont cumulés après chaque workflow enfant, y compris lorsqu’il échoue. Les usages inconnus ne sont jamais assimilés à zéro : si une limite de tokens est active, ils empêchent une nouvelle intervention. Les limites sont contrôlées entre les appels et non pendant un appel déjà engagé ; elles ne permettent pas de déduire un quota Codex. Le timeout projet utilise une échéance monotone commune ; les délais système ou de nettoyage non interruptibles peuvent la dépasser légèrement.

Avant chaque tâche et après chaque checkpoint, DevLoop vérifie le HEAD, la branche et la propreté du worktree partagé, le parent et le HEAD du checkpoint, ainsi que l’empreinte immuable du dépôt original. Une divergence concurrente arrête le projet sans réécrire le worktree.

L’échéance projet est monotone et partagée : chaque workflow enfant ne reçoit que le temps restant, sans durée minimale artificielle après expiration. La copie worktree de la spécification source, lorsqu’elle appartient au dépôt, est également protégée par empreinte avant checkpoint.

## Developer Agent

Le premier agent implémente une tâche dans un dépôt Git cible distinct, explicitement fourni et propre. Il utilise `workspace-write`, l’approbation Codex `never`, conserve ses logs dans `runs/` de DevLoop (jamais dans le dépôt cible) et demande à Codex un rapport JSON strict. Le statut `implemented` est déclaratif : il ne remplace pas une revue indépendante.

```powershell
python -m devloop develop --project ../devloop-playground --task ../devloop-playground/TASK.md --timeout 600
```

## TestRunner local déterministe

DevLoop peut exécuter le preset strictement autorisé `python-unittest` (`python -B -m unittest discover -s tests -v`) avant une revue. L’exécution est indépendante des agents, sans shell, et son rapport, ses sorties et son empreinte de tous les fichiers du projet (y compris non suivis) sont conservés dans `runs/` de DevLoop. Si le projet change ensuite, la preuve est refusée.

```powershell
python -m devloop review --project ../DevLoop-Playground --task ../DevLoop-Playground/TASK.md --test-preset python-unittest --allow-local-test-execution --test-timeout 300 --timeout 600
```

`--allow-local-test-execution` est obligatoire : cette exécution n’est pas isolée par un sandbox système. L’absence de shell ne constitue pas une isolation de sécurité ; n’utilisez cette option que pour un projet de confiance ou expérimental, jamais comme mécanisme d’exécution de code non fiable. DevLoop n’exécute jamais une commande proposée par un agent.

## Reviewer Agent

Le Reviewer examine indépendamment un dépôt Git cible, y compris les modifications indexées, non indexées et les fichiers non suivis. Il utilise une nouvelle session Codex en sandbox `read-only`, avec l’approbation `never`, et ne modifie jamais le dépôt. Contrairement au Developer, le dépôt peut être sale : c’est précisément le travail évalué. Les logs restent dans `runs/` de DevLoop.

```powershell
python -m devloop review --project ../DevLoop-Playground --task ../DevLoop-Playground/TASK.md --timeout 600
```

Un rapport JSON déclaratif du Developer peut être fourni pour contexte, sans être considéré comme une preuve :

```powershell
python -m devloop review --project ../DevLoop-Playground --task ../DevLoop-Playground/TASK.md --developer-report ../developer-report.json --base-ref HEAD
```

La sortie distingue le statut technique de l’invocation et le verdict (`approved`, `changes_required` ou `blocked`). Elle détaille les critères, les problèmes avec leur sévérité, les corrections proposées, la consommation et le chemin des logs. Un verdict `approved` est refusé localement s’il contient un problème bloquant, un critère échoué ou non vérifié.

### Identifiants des critères

Chaque critère d’acceptation reçoit automatiquement un identifiant déterministe (`AC-001`, `AC-002`, etc.) au chargement de la tâche. Les `TASK.md` existants ne changent pas : le Reviewer retourne ces identifiants dans `acceptance_criteria`, et DevLoop réassocie le texte canonique pour les affichages. Un identifiant inconnu, dupliqué ou manquant invalide le rapport localement.

Lorsqu’un rapport Reviewer est rejeté localement, le rapport global conserve malgré tout son statut technique, son erreur de validation, ses consommations, le chemin des logs et la référence vers `response.txt`. Un rapport invalide ne peut jamais approuver une tâche.

Exemple de `TASK.md` :

```markdown
# Ajouter l’export CSV

Identifiant: export-csv

Ajouter un export CSV des éléments visibles dans la page de rapports.

## Critères d’acceptation

- L’export contient les colonnes affichées.
- Les tests existants restent verts.

## Contraintes

- Ne pas ajouter de dépendance.
```

Le premier titre est le titre de la tâche. `Identifiant:` est facultatif (le nom du fichier est alors utilisé). Les sections « Critères d’acceptation » et « Contraintes » sont reconnues, sans front matter ni syntaxe fragile.

DevLoop est la fondation d’un orchestrateur Python pour des workflows de développement assistés par Codex CLI. Il exécute une demande de façon non interactive, conserve ses artefacts et fournit des smoke tests réels opt-in.

## Prérequis et installation

- Python 3.14 ou supérieur
- Codex CLI installé et authentifié (`codex.cmd` sous Windows)
- Un environnement virtuel `.venv`

Le projet utilise `jsonschema` pour valider localement les réponses structurées. Depuis PowerShell :

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m unittest discover -v
```

L’aide locale vérifiée pour Codex CLI confirme l’usage de `codex exec --json`, `--output-last-message`, `--output-schema` et `--sandbox`. La politique d’approbation pour `exec` est configurée avec `--config approval_policy="never"`.

## Utilisation Python

```python
from pathlib import Path

from devloop import CodexClient

result = CodexClient().run(
    "Analyse ce dépôt et réponds en une phrase.",
    Path("."),
    sandbox="read-only",
    timeout_seconds=120,
)
print(result.status, result.final_response)
```

Le client transmet le prompt via stdin et demande à Codex d’écrire le dernier message séparément. Les sandboxes valides sont `read-only`, `workspace-write` et `danger-full-access`; privilégiez toujours la plus restrictive.

### Réponses structurées et consommation

Passez un dictionnaire JSON Schema à `output_schema` pour demander une réponse structurée. Le schéma est copié dans `output_schema.json`, transmis à Codex via `--output-schema`, puis la réponse finale est parsée et validée localement. `result.structured_response` contient le JSON lorsqu’il est valide, ou le JSON non conforme afin de faciliter le diagnostic. Une réponse JSON malformée ou non conforme obtient un statut d’échec dédié.

`result.usage` expose les compteurs réellement présents dans le dernier événement JSONL `turn.completed` : `input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens` et `reasoning_output_tokens`. Les valeurs absentes sont `None`; elles ne sont ni estimées ni additionnées. `result.thread_id` contient l’identifiant du thread lorsque Codex l’émet.

## Boucle autonome

La commande `run` orchestre une implémentation, les tests indépendants, une revue, puis au plus trois corrections ciblées. Elle exige un dépôt Git initialement propre et maintient un verrou consultatif par dépôt dans les artefacts DevLoop. Elle ne crée aucun commit et n’utilise jamais `reset`, `clean` ou `stash`.

```powershell
python -m devloop run --project ../DevLoop-Playground --task ../DevLoop-Playground/TASK.md --test-preset python-unittest --allow-local-test-execution --max-corrections 3 --timeout 600 --test-timeout 300 --run-timeout 1800
```

Par défaut, `--workspace direct` travaille dans le dépôt cible. `--workspace worktree` crée une branche `devloop/<run-id>` et un worktree conservé sous `workspaces/` de DevLoop ; le dépôt original, sa branche active et ses fichiers de travail ne sont alors pas modifiés.

```powershell
python -m devloop run --workspace worktree --mode develop --project ../project --task ../project/TASK.md --test-preset python-unittest --allow-local-test-execution
```

Le dépôt original doit être propre et avoir au moins un commit. Le mode worktree écrit `workspace_mode`, chemin original, chemin du worktree, branche, commit de base et identifiant dans la configuration, l’état et le rapport final. DevLoop ne supprime jamais automatiquement un worktree ou sa branche, même en cas d’échec. Les worktrees isolent les fichiers Git, pas l’exécution système : ils ne constituent pas un mécanisme de sécurité contre du code non fiable.

### Checkpoints Git

Ajoutez `--checkpoint` avec `--workspace worktree` pour créer un commit uniquement après des tests indépendants réussis et un verdict Reviewer `approved` valide :

```powershell
python -m devloop run --workspace worktree --mode repair --project ../project --task ../project/TASK.md --test-preset python-unittest --allow-local-test-execution --checkpoint
```

Le commit est créé exclusivement par l’orchestrateur, avec le message `devloop: complete <identifiant>`. DevLoop sélectionne les modifications réelles via Git, exclut les fichiers ignorés, bloque des noms manifestement sensibles et vérifie l’empreinte approuvée avant l’indexation puis le commit. Il ne crée pas de commit vide. Les hooks et la signature Git sont désactivés pour ce commit afin qu’aucune automatisation ne modifie silencieusement le contenu validé ; l’identité Git existante est requise et DevLoop ne la configure jamais. Cette protection n’est pas un scanner de secrets complet.

Le mode par défaut est `develop`. Utilisez `--mode repair` pour partir d’une implémentation existante : DevLoop exécute alors d’abord les tests et le Reviewer, puis appelle le Developer uniquement pour des corrections applicatives nécessaires. Chaque intervention du Developer compte comme une correction.

```powershell
python -m devloop run --mode repair --project ../repair-playground --task ../repair-playground/TASK.md --test-preset python-unittest --allow-local-test-execution
```

En mode réparation, DevLoop protège la tâche originale et tous les fichiers préexistants de `tests/` pendant les corrections. Toute modification de ces tests arrête la boucle et est signalée, sans annuler les changements effectués.

Les chemins protégés sont transmis explicitement au Developer et priment sur toute instruction générique concernant les tests ou toute recommandation non bloquante du Reviewer. Un nouveau fichier de test reste autorisé lorsqu’il est nécessaire. DevLoop compare le contenu des fichiers préexistants : une modification ou suppression est conservée dans le dépôt, mais ses chemins et les logs/consommations Developer sont inscrits dans le rapport final.

Le TestRunner lance Python avec `-B` et `PYTHONDONTWRITEBYTECODE=1` pour limiter les `__pycache__`. Les autres agents reçoivent la consigne d’utiliser `python -B` lorsque possible. Les artefacts générés et fichiers non suivis restent inclus dans les empreintes d’intégrité ; DevLoop ne les ignore ni ne les supprime automatiquement.

### Exemple de réparation

`examples/repair_playground/` contient une fonction `normalize_title` volontairement incorrecte et deux tests unittest initiaux en échec. Copiez ce dossier dans un emplacement distinct, initialisez-y un dépôt Git propre, puis lancez le mode réparation :

```powershell
Copy-Item -Recurse examples\repair_playground ..\repair-playground
Push-Location ..\repair-playground
git init
git add .
git commit -m "initial broken example"
Pop-Location
python -m devloop run --mode repair --project ../repair-playground --task ../repair-playground/TASK.md --test-preset python-unittest --allow-local-test-execution
```

N’exécutez pas cette commande automatiquement : les tests locaux ne sont pas un sandbox de sécurité.

Chaque exécution globale possède son propre dossier sous `runs/`, avec la copie de la tâche, la configuration, les états atomiques, les événements et le rapport final. Le rapport référence les journaux des agents et du TestRunner. Une modification externe du HEAD, du contenu de la tâche ou de l’empreinte attendue interrompt la boucle ; le verrou ne peut toutefois pas empêcher un processus externe de modifier le dépôt.

L’option `--allow-local-test-execution` conserve les limites de sécurité du TestRunner : les tests locaux ne sont pas isolés et ne doivent pas être lancés sur du code non fiable.

### Reprise d’un workflow worktree

Les workflows worktree disposent d’un état versionné et atomique dans `runs/<workflow-id>/state.json`. La reprise conserve le même identifiant et les journaux existants ; elle n’exécute que l’étape suivante durablement enregistrée.

```powershell
python -m devloop status workflow-20261211T185719.470088Z-28166fbd
python -m devloop resume workflow-20261211T185719.470088Z-28166fbd --allow-local-test-execution
```

`status` est strictement consultatif. `resume` exige de confirmer à nouveau l’exécution locale des tests, même si elle était autorisée lors du lancement. Avant toute reprise, DevLoop vérifie la copie de la tâche, les fichiers de tests protégés, la branche `devloop/<id>`, le HEAD et l’empreinte exacte du worktree. Les preuves TestRunner ne sont réutilisées que si leur empreinte correspond encore.

Une interruption pendant les tests relance les tests, et une interruption pendant une revue ouvre une nouvelle session Reviewer. Une intervention Developer interrompue est volontairement refusée : des modifications partielles peuvent exister et exigent alors une intervention humaine, sans rollback automatique. Une intention de checkpoint est sauvegardée avant le commit ; si le commit existe déjà à la reprise, son parent et son association au workflow sont vérifiés afin de ne jamais créer de doublon.

Les limites configurées (notamment nombre maximal de corrections et timeouts unitaires) sont conservées. Le timeout global est appliqué à chaque tentative de reprise, sans augmenter les autres limites ni remettre à zéro le compteur de corrections ; les consommations précédentes restent dans l’historique consolidé et ne sont pas rejouées.

La reprise ne s’applique pas aux workflows directs, terminés, bloqués par une violation d’intégrité, ayant atteint leur limite de corrections, dont le worktree a disparu ou a été modifié de l’extérieur. Le verrou reste consultatif : notamment sous Windows, DevLoop ne peut pas prouver de façon universelle qu’un ancien processus est mort ; un verrou existant n’est jamais supprimé automatiquement.

### Consultation et progression

`list`, `status` et `report` sont strictement consultatifs : ils lisent les artefacts UTF-8 existants, tolèrent les rapports anciens ou incomplets et ne lancent ni agent, ni test, ni commande Git modifiante.

```powershell
python -m devloop list --status succeeded
python -m devloop list --project Playground
python -m devloop status workflow-<id>
python -m devloop report workflow-<id>
python -m devloop report workflow-<id> --json
```

`run --verbose` et `resume --verbose` conservent le même comportement déterministe ; les étapes importantes sont toujours affichées avec leur durée écoulée. Le client Codex peut transmettre, à un consommateur programmatique, les événements JSONL réellement reçus pendant le sous-processus. Les journaux JSONL bruts restent intacts ; les événements malformés ou inconnus sont ignorés, et aucune chaîne de raisonnement, prompt complet ou secret n’est affiché par défaut.

Les rapports récents distinguent `attempt_duration_seconds`, `active_duration_seconds` et `calendar_duration_seconds`. Les anciens rapports restent lisibles et conservent leur unique `duration_seconds` historique. Les identifiants `DL-ISSUE-###` sont gérés par DevLoop à partir des preuves d’une revue : ils ne dépendent pas des identifiants locaux du Reviewer. L’absence ultérieure d’un problème ne le marque pas automatiquement comme résolu ; son état reste incertain sans preuve explicite.

### Budgets locaux Codex

`run` accepte `--max-agent-calls`, `--max-input-tokens` et `--max-output-tokens`. Ce sont des seuils locaux vérifiés avant chaque nouvelle intervention Developer ou Reviewer. Une intervention déjà lancée peut les dépasser ; elle est tout de même comptabilisée et le workflow s’arrête avant l’appel suivant avec le statut `budget_exhausted`.

```powershell
python -m devloop run --project ../project --task ../project/TASK.md --test-preset python-unittest --allow-local-test-execution --max-agent-calls 4 --max-input-tokens 200000 --max-output-tokens 20000
```

Les compteurs sont uniquement ceux réellement rapportés par Codex. Les entrées cache sont distinguées des entrées hors cache, et le raisonnement n’est pas ajouté aux sorties. Des compteurs absents restent inconnus : ils ne sont jamais estimés et ces chiffres ne représentent pas un quota ChatGPT ou Codex exact.

Pour reprendre un workflow `budget_exhausted`, confirmez les tests locaux et fournissez un plafond cumulé plus élevé pour la limite bloquante ; les compteurs précédents ne sont jamais remis à zéro.

```powershell
python -m devloop resume workflow-<id> --allow-local-test-execution --max-agent-calls 3
```

Un ancien échec précisément identifié comme `saved correction problems are unavailable` peut être repris uniquement si le dernier rapport Reviewer persistant est valide, `changes_required`, contient des problèmes bloquants complets et que les preuves TestRunner restent cohérentes avec l’empreinte du worktree. DevLoop reconstruit alors les instructions de correction de façon déterministe ; les autres workflows `failed` restent refusés.

La version locale de Codex expose `model_reasoning_effort` via `--config`. DevLoop accepte donc `--developer-effort` et `--reviewer-effort` sans imposer de niveau prédéfini ; fournissez uniquement une valeur supportée par votre Codex local.

### Profils de projets locaux

Copiez `devloop.example.toml` vers `devloop.toml` : ce dernier est ignoré par Git. Les chemins de dépôt sont relatifs au TOML et les tâches relatives au dépôt du profil.

```powershell
python -m devloop projects list
python -m devloop projects show playground
python -m devloop projects validate playground
python -m devloop run --profile playground --allow-local-test-execution
python -m devloop run --profile playground --task OTHER_TASK.md --max-agent-calls 5 --allow-local-test-execution
```

Les arguments CLI explicites priment sur le profil, puis sur les valeurs par défaut. Un profil ne peut jamais autoriser l’exécution locale des tests : `--allow-local-test-execution` reste obligatoire. `--profile` et `--project` sont incompatibles afin d’éviter une cible ambiguë.

## Smoke tests manuels

### Tests Docker restreints

Le backend Docker est optionnel. Il exige une image locale explicitement choisie et `--allow-docker-test-execution`; DevLoop ne télécharge ni ne construit aucune image, et ne bascule jamais vers le backend local.

```powershell
python -m devloop run --project ../project --task ../project/TASK.md --test-preset python-unittest --test-backend docker --docker-image python:3.12-slim --allow-docker-test-execution
```

La commande utilise un conteneur Linux avec réseau désactivé, racine en lecture seule, utilisateur non-root, capabilities supprimées, `no-new-privileges`, seccomp Docker standard, limites CPU/mémoire/PID et `/tmp` temporaire. Docker n’est pas une protection absolue contre du code hostile. Cette première étape n’installe pas de dépendances et ne monte ni socket Docker, ni dossier personnel, ni secrets.

Les smoke tests effectuent volontairement une vraie invocation Codex et ne font pas partie des tests unitaires :

```powershell
python -m devloop smoke-test --project .
python -m devloop smoke-test-json --project .
```

Les deux utilisent exclusivement le sandbox `read-only`. Le second demande et vérifie automatiquement l’objet JSON `{ "status": "ok", "message": "DEVLOOP_OK", "issues": [] }`. Les options disponibles sont `--timeout 120` et `--model <nom>`.

## Artefacts d’exécution

Chaque appel crée un dossier unique dans `runs/` (ignoré par Git) :

- `prompt.md` : prompt exact envoyé à stdin ;
- `events.jsonl` : sortie JSONL de Codex ;
- `stderr.log` : diagnostics standard ;
- `response.txt` : dernier message de Codex ;
- `output_schema.json` : schéma structuré demandé, uniquement lorsqu’il est fourni ;
- `metadata.json` : statut, durée, code de sortie, usage, identifiant de thread et options non sensibles.

Les variables d’environnement et identifiants sensibles ne sont jamais journalisés.

## Backend Docker (V0.2)

Le backend Docker est explicitement opt-in : `--test-backend docker`, une image locale explicite et `--allow-docker-test-execution` sont tous requis. Il n'y a ni pull, ni build, ni fallback local. DevLoop refuse les variables de redirection Docker, n'accepte qu'un endpoint socket Unix ou pipe nomme local et execute l'identifiant immuable `sha256:` inspecte localement, pas seulement un nom de contexte.

La cible n'est jamais montee directement. Une copie temporaire hors du depot contient les fichiers reguliers (y compris les fichiers non suivis utiles), est empreintee puis montee lecture seule. Les metadonnees Git, environnements et caches connus sont exclus; liens, jonctions, fichiers speciaux et fichiers aux noms identifiables sensibles sont refuses. Cette politique n'est pas un detecteur exhaustif de secrets et ne le pretend pas. Le conteneur utilise `--network none`, racine lecture seule, UID non-root, capabilities supprimees, `no-new-privileges`, limites CPU/memoire/PID, tmpfs limite et `--entrypoint python`; aucun socket Docker ni repertoire personnel n'est monte. Chaque conteneur DevLoop a un nom unique et seul celui-ci est arrete/supprime; aucun nettoyage global n'est employe.

Les rapports contiennent backend, image, isolation, commande, empreintes projet/copie, sorties et nettoyage. Une reprise Docker exige de nouveau `--allow-docker-test-execution`; elle n'est jamais couverte par `--allow-local-test-execution`. En mode Docker, les agents doivent ne pas lancer de tests hote; cette instruction ne constitue pas une isolation technique supplementaire.

Les rapports Docker V0.2.1 conservent `duration_seconds` (durée totale, compatible avec les rapports historiques) et ajoutent les durées monotones de préparation du snapshot, d'exécution du conteneur et de nettoyage. Après un timeout ou `Ctrl+C`, DevLoop force la suppression du seul conteneur nommé pour cette exécution, avec un budget de nettoyage distinct et borné. Un checkpoint ou une reprise exige la preuve `cleanup: "removed"`; tout résultat ambigu est refusé.

Lorsque le backend effectif est Docker, les prompts Developer et Reviewer indiquent explicitement que seul l'orchestrateur lance le TestRunner : ils ne doivent exécuter ni tests ni code applicatif sur l'hôte, ni lancer Docker. Le Reviewer exploite le rapport indépendant. Cette consigne est transmise aux interventions initiales, corrections et reprises; le backend local conserve les vérifications agent historiques.

Cette règle est une instruction, pas une isolation technique des agents. La CLI Codex locale utilisée par DevLoop propose les sandboxes `read-only`, `workspace-write` et `danger-full-access`, mais pas de politique fiable d'autorisation/interdiction de commandes par agent. Les événements JSONL bruts restent l'audit disponible pour identifier a posteriori une commande manifestement contraire; une détection textuelle ne serait ni exhaustive ni une frontière de sécurité. Docker isole uniquement le TestRunner indépendant, pas le Developer ni le Reviewer.

### Intégration Docker opt-in

La suite réelle n'est jamais lancée par les tests unitaires. Elle n'effectue ni pull ni build et ne touche qu'à des dépôts Git temporaires inoffensifs. Vérifiez d'abord que l'image est présente localement, puis lancez :

```powershell
$env:DEVLOOP_DOCKER_INTEGRATION='1'
$env:DEVLOOP_DOCKER_IMAGE='python:3.12-slim' # facultatif, image locale explicite
python -m unittest tests.test_docker_integration
```

Elle vérifie l'isolation, les limites déclarées, les empreintes, un échec, un timeout, les durées et l'absence du conteneur nommé après chaque exécution. Une interruption Ctrl+C reste documentée et persistée par le backend, mais n'est pas automatisée : elle n'est pas portable dans une suite `unittest` et ne doit pas être assimilée à une validation passée.

## Limites actuelles

DevLoop ne contient pas encore d’agents Developer/Reviewer, de boucle de correction, de Planner, d’interface graphique, de base de données ni de gestion automatique de commits Git.
