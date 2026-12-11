# DevLoop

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

## Smoke tests manuels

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

## Limites actuelles

DevLoop ne contient pas encore d’agents Developer/Reviewer, de boucle de correction, de Planner, d’interface graphique, de base de données ni de gestion automatique de commits Git.
