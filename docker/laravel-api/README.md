# Toolchain Laravel API DevLoop

Ce dossier contient le manifeste de confiance et le verrou Composer réel de la
future validation Laravel. Le verrou a été généré, examiné et validé par un
opérateur ; DevLoop ne lance jamais les commandes suivantes automatiquement.

Les dépendances directes sont limitées à Laravel, PHPUnit, Mockery et Faker.
Mockery et Faker correspondent au socle de tests Laravel ; Pest, Sail, outils
frontend et packages facultatifs ne sont pas inclus. Le manifeste n’a aucun
script, désactive les plugins Composer et ne définit ni dépôt personnalisé, ni
redirection de vendor/bin/cache.

## Préparation explicite

La préparation réelle a utilisé PHP `8.4.28`, Composer `2.11.4`, Laravel
`13.46.0`, PHPUnit `12.5.48`, Mockery `1.6.15` et Faker `1.24.1`. Le verrou
contient 102 dépendances et son SHA-256 est
`52E60D5BCCAB58784EB1753ED4FF92C05649D4A34C38672B3F50F723350457D3`.
`composer validate --strict`, `composer audit` et `composer check-platform-reqs`
ont réussi ; l’audit est un signal ponctuel, pas une garantie absolue de
sécurité. Les sources observées sont `github.com` et `api.github.com`, sans
plugin Composer. L’image finale validée est
`sha256:9962da084f038754a319e78910b7a3b5ee952059cf8dd6b496c08d2450dbf638`.

Pour régénérer explicitement le verrou après une décision humaine, construisez
d’abord l’environnement de résolution PHP 8.4/Composer 2.11.4. Cette opération
peut télécharger les images et paquets nécessaires :

```powershell
docker build --pull=false --target resolver -f docker/laravel-api/Dockerfile -t devloop-laravel-api-resolver:local .
```

Résolvez ensuite le graphe dans ce même environnement. Le montage est le seul
emplacement inscriptible ; n’utilisez ni `--ignore-platform-reqs`, ni scripts,
ni plugins :

```powershell
docker run --rm -it `
  -v "${PWD}/docker/laravel-api/toolchain:/opt/devloop-laravel-toolchain" `
  -w /opt/devloop-laravel-toolchain `
  devloop-laravel-api-resolver:local `
  composer update --no-install --no-interaction --no-progress --prefer-dist --no-scripts --no-plugins

docker run --rm -it `
  -v "${PWD}/docker/laravel-api/toolchain:/opt/devloop-laravel-toolchain" `
  -w /opt/devloop-laravel-toolchain `
  devloop-laravel-api-resolver:local `
  composer validate --strict --no-check-publish

docker run --rm -it `
  -v "${PWD}/docker/laravel-api/toolchain:/opt/devloop-laravel-toolchain" `
  -w /opt/devloop-laravel-toolchain `
  devloop-laravel-api-resolver:local `
  composer audit --locked --no-interaction

docker run --rm -it `
  -v "${PWD}/docker/laravel-api/toolchain:/opt/devloop-laravel-toolchain" `
  -w /opt/devloop-laravel-toolchain `
  devloop-laravel-api-resolver:local `
  composer check-platform-reqs --lock --no-interaction
```

Examinez ensuite `toolchain/composer.lock` : versions directes, URLs HTTPS,
intégrités, sources, dépendances transitives et extensions nécessaires. Cette
revue est indispensable ; un verrou n’est pas une preuve de confiance en soi.
Conservez le verrou réellement produit seulement après cette revue ; ne le
remplacez jamais automatiquement.

Construisez alors l’image finale, qui exécute `composer install` uniquement
contre le manifeste et le verrou DevLoop, avec scripts et plugins désactivés :

```powershell
docker build --pull=false -f docker/laravel-api/Dockerfile -t devloop-laravel-api:local .
```

La validation PHPUnit Laravel copie un snapshot cible vers un espace temporaire et y
produira son autoload contre `vendor` de confiance : elle ne fera pas de lien
symbolique de `vendor` vers le projet, afin de préserver la résolution PSR-4
des classes applicatives. Elle n’exécutera ni script Composer, ni manifest du
projet cible. Cette stratégie sera implémentée avec le validateur PHPUnit/API
par le lanceur DevLoop. Elle prépare soit un fichier SQLite neuf, soit les
paramètres de la session MySQL isolée, vérifie la connexion attendue et impose
une configuration PHPUnit DevLoop : `phpunit.xml` et `.dist` de la cible ne
sont jamais chargés. Les sorties et le JUnit sont bornés et expurgés ; ce sont
des preuves d'exécution, pas une garantie contre un code applicatif hostile.

## Limites actuelles

Cette image prépare la toolchain et le preset `laravel-api` reste utilisable
uniquement avec Docker explicite : le runner PHPUnit embarqué crée un workspace
temporaire, un autoload contrôlé et un rapport JUnit, sans exécuter Composer,
un script projet ou une configuration PHPUnit fournie par la cible. Les
fixtures PDO SQLite et MySQL de confiance vérifient les capacités SQL de
l'image, pas le code d'un projet. La fixture
MySQL utilise un réseau Docker interne, une base et des identifiants éphémères;
elle exige une image locale `mysql:8.4` explicitement préparée. Son intégration
réelle a réussi avec MySQL 8.4.13. Le build d’image
reste une opération de confiance explicite ; les validations futures
fonctionneront sans réseau avec snapshots et toolchain en lecture seule. Les
intégrations applicatives Laravel/HTTP restent opt-in et doivent être validées
indépendamment avant la clôture du jalon.
