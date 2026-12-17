# Roadmap DevLoop

Cette roadmap décrit le périmètre visé. Une entrée future n’est pas une fonctionnalité disponible. Les versions principales restent séquentielles ; les extensions optionnelles ne bloquent pas leur livraison.

## V0.1 — Fondations

Terminée.

Fondations Codex CLI, agents structurés, TestRunner indépendant et boucle autonome initiale.

## V0.2 — Robustesse et isolation

Terminée.

Worktrees, checkpoints, reprise de workflow, observabilité, budgets, profils locaux et isolation Docker opt-in.

## V0.3 — Moteur autonome de projets

Développement et validation fonctionnelle terminés.

Planification, tâches déterministes, orchestration multi-tâches, contexte partagé, persistance, reprise de projet, validation déterministe et revue globale sont disponibles.

## V0.4 — Multi-technologies et orchestration fullstack

Terminée.

- [x] 4.1 — Architecture des profils techniques.
- [x] 4.2 — Support HTML/CSS/JavaScript.
- [x] 4.3 — Support React/Vite/Tailwind.
- [x] 4.4.1 à 4.4.6 — Laravel, PHPUnit, SQLite, MySQL, services Docker et expérimentation Laravel corrective.
- [x] 4.5 — Plans V2, profils multi-composants, worktree partagé, validations, preuves, checkpoints, validation/revue globales et reprises sûres.
- [x] 4.6 — Expérimentation fullstack Laravel + React Planiflow et maintenance autonome corrective.

V0.4 préserve le support Python et apporte les profils `web-static`, `react-vite` et `laravel-api`. Les validations Laravel HTTP reposent sur le kernel ; elles ne constituent pas une validation de serveur HTTP externe. Les preuves de compilation frontend, de tests applicatifs, de revue sémantique et de recette navigateur restent volontairement distinctes.

## V0.5 — Validation visuelle et fonctionnelle web

- Contrôles navigateur conditionnels, après validation de faisabilité.
- Captures desktop et mobile.
- Tests fonctionnels de navigation et d’interaction.
- Audits de performance, accessibilité et SEO lorsque pertinent.
- Analyse des erreurs navigateur.
- Prise en compte facultative de maquettes, images, palettes et instructions graphiques.
- Revue visuelle multimodale.
- Corrections visuelles bornées.
- Intégration aux budgets et mécanismes de reprise.
- Expérimentation réelle.

## V0.6 — Dashboard web local

- API Python locale sécurisée.
- Interface React et Tailwind CSS.
- Gestion de plusieurs projets, exécutés séquentiellement.
- Création et consultation des spécifications.
- Consultation et approbation des plans.
- Lancement, interruption et reprise des exécutions.
- Suivi des agents et événements en direct.
- Consultation des rapports, captures et audits.
- Statistiques de consommation réellement mesurées.
- Paramètres et ergonomie.

FastAPI et SSE sont des choix envisagés, à confirmer lors de la conception.

## V0.7 — Autonomie avancée et optimisation

- Planification corrective après refus global.
- Corrections autonomes globales bornées.
- Évolution de projets existants.
- Amélioration du Developer et de la pertinence des revues.
- Optimisation du contexte, des prompts et de la consommation.
- Profils économique, équilibré et qualité.
- Intervention utilisateur uniquement pour les décisions réellement bloquantes.
- Intégration au dashboard.

## V0.8 — Stabilisation et préparation de la V1.0

- Audit de la dette technique.
- Robustesse face aux interruptions et erreurs externes.
- Sécurité et isolation.
- Diagnostics d’environnement et installation simplifiée.
- Gestion explicite des archives et du nettoyage.
- Campagnes de validation sur les technologies supportées.
- Corrections des problèmes identifiés.
- Documentation complète.

## V1.0 — Première version stable

Consolidation des fonctionnalités précédentes, sans nouveau chantier majeur.

Les critères de livraison couvriront :

- reproductibilité documentée des runs et preuves ;
- technologies supportées et environnements de validation explicitement délimités ;
- autonomie bornée et décisions bloquantes explicites ;
- validation indépendante et revue sémantique traçables ;
- reprises sûres et refus conservateurs des états ambigus ;
- sécurité et isolation documentées avec leurs limites ;
- dashboard local utilisable ;
- documentation d’installation, d’exploitation et de diagnostic complète.

## Backlog optionnel

- Android, Java, Kotlin et Gradle.
- TypeScript.
- Pytest.
- Validation visuelle Android.

Ces extensions ne bloquent pas les versions principales.

## Après la V1.0

Parallélisation éventuelle des tâches indépendantes au sein d’un même projet.

L’exécution simultanée de plusieurs projets, le support multi-fournisseurs IA et l’hébergement cloud restent hors périmètre actuel.
