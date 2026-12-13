# Changelog

Toutes les évolutions notables de DevLoop sont documentées ici. Les versions publiées sont identifiées par leurs tags Git.

## V0.3.0 — tag `v0.3.0`

### Ajouté

- Planification autonome lecture seule et validation déterministe des plans.
- Génération déterministe de tâches Markdown, manifeste et empreintes.
- Project Orchestrator séquentiel : worktree partagé, ordre topologique, checkpoints, verrou global canonique, budgets et échéance communs.
- Protection des tests validés, de la spécification, du plan, des documents de tâches et des artefacts persistés.
- Contexte projet structuré, versionné, atomique et partagé entre tâches.
- État durable des Project Runs, consultation, reprise entre tâches, reprise contrôlée d’enfants et réconciliation idempotente de checkpoints enfants prouvés.
- Validation globale déterministe et Global Reviewer lecture seule, avec preuves intégrées ou indépendantes distinctes.
- Observabilité temps réel assainie, diagnostics TestRunner transmis comme données non fiables et attestations de provenance vérifiées.

### Validation et expérimentations

- Huit jalons fonctionnels validés.
- 264 tests recensés : 262 réussis et 2 tests Docker optionnels ignorés.
- **Notes Manager** : trois tâches et reprises avec budgets successifs.
- **Title Normalizer** : validation globale intégrée et reprise avant la revue globale.
- **Expense Tracker** : quatre tâches, deux corrections autonomes, quatre checkpoints et 20 tests applicatifs réussis.
- Le run initial Expense Tracker a duré 1 239 secondes et comptabilisé 13 appels agents, sans intervention humaine pendant l’exécution.
- Son verdict historique est volontairement conservé comme `failed` : le Global Reviewer avait attribué à tort aux agents les checkpoints créés par DevLoop.
- Des correctifs moteur ont ensuite permis une réévaluation indépendante approuvée : 14 exigences sur 14, deux exigences supplémentaires vérifiées et trois problèmes historiques résolus. Les statuts, budgets et rapports historiques du run initial n’ont pas été réécrits.
- La démonstration CLI finale a réussi.

### Corrigé

- Séparation explicite entre les checkpoints déterministes créés par DevLoop et les opérations Git attribuables aux agents.
- Réévaluation indépendante autorisée après un refus sémantique `changes_required` prouvé, sans modifier l’historique intégré.
- Protection binaire distincte de la spécification source et de sa copie worktree sous Git `core.autocrlf`.

## V0.2.0 — tag `v0.2.0`

### Ajouté

- Boucle autonome Developer, TestRunner, Reviewer et corrections bornées.
- Mode repair et protection des tâches/tests existants.
- Worktrees Git isolés et checkpoints créés uniquement par l’orchestrateur après revue et tests approuvés.
- Reprise vérifiée des workflows V0.2, rapports persistés, observabilité et budgets d’appels/tokens.
- Profils de projet TOML locaux avec validation stricte.
- Backend Docker opt-in pour le TestRunner : image locale, snapshot contrôlé, réseau désactivé et nettoyage attesté.

## V0.1.0 — tag `v0.1.0`

### Ajouté

- Fondations du package, intégration Codex CLI et journaux de runs isolés.
- Réponses structurées et comptabilisation d’usage Codex.
- Agents Developer et Reviewer avec schémas JSON.
- TestRunner indépendant et premières preuves de validation.
