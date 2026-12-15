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

## V0.4 — Support multi-technologies

- Profils techniques extensibles et environnements de validation adaptés.
- HTML, CSS et JavaScript.
- React et Tailwind CSS : contrat de dépendances, compilation Docker isolée et preuves déterministes disponibles ; TypeScript, navigateur et validation visuelle restent à venir.
- PHP, Laravel et API REST : le preset Docker `laravel-api` couvre PHP 8.4, Laravel 13.x, Composer 2.x, PHPUnit 12.x, une preuve JUnit stricte et des bases SQLite/MySQL éphémères ; les intégrations applicatives réelles restent à valider indépendamment.
- SQLite et MySQL lorsque nécessaires : sélection explicite du moteur, bases temporaires isolées et aucune connexion implicite à une base utilisateur ou de production. SQLite est disponible par fixture déterministe ; MySQL 8.4 dispose d’une orchestration Docker interne opt-in pour une fixture PDO de confiance.
- Validation de projets fullstack.
- Gestion sécurisée des dépendances.
- Expérimentation réelle Laravel + React.
- Préservation du support Python existant.

### Avancement détaillé de la V0.4

- [x] 4.1 — Architecture des profils techniques.
- [x] 4.2 — Support HTML/CSS/JavaScript.
- [x] 4.3 — Support React/Vite/Tailwind.
- [x] 4.4.1 — Contrat Composer et préflight statique.
- [x] 4.4.2 — Toolchain Docker PHP et dépendances contrôlées.
- [x] 4.4.3 — Contrat SQL transversal et support SQLite.
- [x] 4.4.4 — Support MySQL et orchestration minimale de services Docker.
- [x] 4.4.5 — Validation applicative Laravel, PHPUnit et API REST.
- [x] 4.4.6 — Expérimentation autonome Laravel et maintenance corrective.
- [ ] 4.5 — Architecture multi-profils et orchestration fullstack.
- [ ] 4.6 — Expérimentation autonome fullstack Laravel + React.

Le support Laravel est validé. La campagne de non-régression du jalon 4.4.5 comprend 423 tests Python, dont 408 réussis et 15 ignorés, ainsi que huit intégrations Docker Laravel réussies.

L'expérimentation TaskFlow API du jalon 4.4.6 a produit onze endpoints REST et cinq checkpoints autonomes. La suite finale de vingt-six tests PHPUnit a réussi indépendamment sur SQLite et MySQL, sans modification humaine du code métier.

Les validations HTTP ont été réalisées via le kernel Laravel. Elles ne constituent pas une validation d'un serveur HTTP externe ni une certification exhaustive de la sécurité de la toolchain.

Les prochaines étapes de la V0.4 concernent la composition des profils techniques et la réalisation d'une application fullstack Laravel + React.

Le durcissement complémentaire des diagnostics, des preuves JUnit et des garanties d'isolation est reporté à la V0.8.

## V0.5 — Validation visuelle et qualité web

- Browser Runner basé sur Chromium et Playwright, après validation de faisabilité.
- Captures desktop et mobile.
- Tests fonctionnels de navigation et d’interaction.
- Audits de performance, accessibilité et SEO lorsque pertinent.
- Analyse des erreurs navigateur.
- Prise en compte facultative de maquettes, images, palettes et instructions graphiques.
- Visual Reviewer multimodal.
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
