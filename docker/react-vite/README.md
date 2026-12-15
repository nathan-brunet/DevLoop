# Toolchain React/Vite DevLoop

Ce répertoire contient le manifeste de confiance, pas un verrou fabriqué.
Avant de construire l'image, un opérateur doit générer, examiner et conserver
un véritable `toolchain/package-lock.json` à partir de ce manifeste, dans un
environnement explicitement autorisé avec le registre npm officiel :

Les versions directes demandées sont React/React DOM `19.1.0`, Vite `6.3.5`,
`@vitejs/plugin-react` `4.4.1` et Tailwind/son plugin Vite `4.1.13`. Elles ont
été choisies pour leurs plages de peer dependencies déclarées ; cette sélection
ne prétend pas valider une résolution npm avant l’opération ci-dessous.

Sous Windows, utilisez l’exécutable npm Windows si nécessaire :

```powershell
Push-Location docker/react-vite/toolchain
npm.cmd install --package-lock-only --ignore-scripts --registry=https://registry.npmjs.org
Pop-Location
docker build --pull=false -f docker/react-vite/Dockerfile -t devloop-react-vite:local .
```

Pour minimiser les différences de binaires optionnels, il est préférable de
générer puis d’examiner ce verrou dans un environnement Node/npm Linux de même
famille que l’image (`node:24-bookworm-slim`). Cette préparation est explicite
et peut utiliser le réseau ; la validation DevLoop reste sans réseau.

Le build d'image est l'opération explicite qui peut utiliser le réseau et
exécute `npm ci --ignore-scripts` uniquement contre ce verrou. La compilation
ultérieure est hors ligne : le conteneur de validation a le réseau désactivé.
L'opérateur doit vérifier les versions, le graphe transitif et les besoins de
binaires natifs avant d'autoriser cette préparation. DevLoop ne lance jamais
ces commandes, ne télécharge pas l'image et ne réutilise pas le manifeste d'un
projet cible. Le `package-lock.json` créé est une entrée requise du build et
doit être audité avant d'être ajouté au contexte de construction. Examinez au
minimum les versions directes, les URLs `resolved`, les intégrités, les
packages optionnels nécessaires aux binaires natifs et l’absence de références
Git, `file:`, `link:` ou registre non autorisé.
