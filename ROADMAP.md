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

Le découpage Laravel prévu est : 4.4.1 contrat Composer et préflight statique ; 4.4.2 image Docker PHP et dépendances contrôlées (Dockerfile, verrou réel et image validés) ; 4.4.3 SQL/SQLite (contrat transversal, base éphémère et fixture déterministe disponibles) ; 4.4.4 MySQL et orchestration minimale de services Docker (réseau interne, images locales vérifiées et fixture PDO) ; 4.4.5 PHPUnit et tests API REST (runner Docker, autoload contrôlé et preuve JUnit implémentés, intégrations réelles à confirmer) ; 4.4.6 expérimentation autonome Laravel avec base de données. Ces étapes ne remplacent pas une vérification cryptographique de la toolchain ; les tests applicatifs réels et l’expérimentation restent des validations indépendantes.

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
