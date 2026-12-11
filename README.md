# DevLoop

DevLoop est la fondation d’un orchestrateur Python pour des workflows de développement assistés par Codex CLI. Cette première version exécute une demande Codex de façon non interactive, conserve ses artefacts, et fournit un smoke test réel opt-in.

## Prérequis et installation

- Python 3.14 ou supérieur
- Codex CLI installé et authentifié (`codex.cmd` sous Windows)
- Un environnement virtuel `.venv` (déjà présent dans ce projet)

Le projet n’a aucune dépendance externe. Depuis PowerShell :

```powershell
.\.venv\Scripts\Activate.ps1
python -m unittest discover -v
```

L’aide locale vérifiée pour Codex CLI confirme l’usage de `codex exec --json`, `--output-last-message` et `--sandbox`. La version installée expose la politique d’approbation pour `exec` via `--config approval_policy="never"` (le drapeau interactif `--ask-for-approval` y est refusé).

## Utilisation Python

```python
from pathlib import Path
from devloop import CodexClient

result = CodexClient().run(
    "Analyse ce dépôt et réponds en une phrase.",
    Path("."),
    sandbox="read-only",
    timeout_seconds=120,
    model=None,  # laisse Codex choisir son modèle configuré
)
print(result.status, result.final_response)
```

Le client lance `codex exec --json --config approval_policy="never"`, transmet le prompt via stdin et demande à Codex d’écrire le dernier message séparément. Les sandboxes valides sont `read-only`, `workspace-write` et `danger-full-access`; privilégiez toujours la plus restrictive.

## Smoke test manuel

Le smoke test réalise volontairement une vraie invocation Codex. Il n’est pas lancé par les tests unitaires :

```powershell
python -m devloop smoke-test --project .
```

Il utilise le sandbox `read-only`, demande exactement `DEVLOOP_OK`, puis échoue si la réponse diffère. Options disponibles : `--timeout 120` et `--model <nom>`.

## Artefacts d’exécution

Chaque appel crée un dossier unique dans `runs/` (ignoré par Git) :

- `prompt.md` : prompt exact envoyé à stdin ;
- `events.jsonl` : sortie JSONL de Codex ;
- `stderr.log` : diagnostics standard ;
- `response.txt` : dernier message de Codex ;
- `metadata.json` : statut, durée, code de sortie et options non sensibles.

Les erreurs attendues sont retournées dans un objet typé `CodexRunResult` : exécutable absent, timeout, code de sortie Codex non nul ou réponse finale absente. Les variables d’environnement et identifiants ne sont jamais journalisés.

## Limites actuelles

DevLoop ne contient pas encore d’agents Developer/Reviewer, de boucle de correction, de Planner, d’interface graphique, de base de données ni de gestion automatique de commits Git.
