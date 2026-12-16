"""Declarative, non-security instructions about the validation backend."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
from .multicomponent_execution import MultiComponentTaskScope

TestBackend = Literal["local", "docker"]


@dataclass(frozen=True, slots=True)
class MultiComponentAgentTestPolicy:
    """Prompt-only composition of fixed component validation contracts."""

    scope: MultiComponentTaskScope

    def _context(self) -> str:
        rows = []
        for component in self.scope.validations:
            profile = TECHNICAL_PROFILES.resolve(component.test_preset)
            rows.append(f"- component {component.identifier}, path `{component.path}`, backend "
                        f"{component.test_backend}, {profile.agent_context()}")
        return "Verified multi-component scope:\n" + "\n".join(rows)

    def developer_instructions(self) -> str:
        return (self._context() + "\nWrite only in the declared scope. DevLoop alone runs validation; "
                "do not run tests, Docker, installations, or servers.")

    def reviewer_instructions(self) -> str:
        return self._context() + "\nUse the independent evidence; do not run tests, Docker, or application code."


@dataclass(frozen=True, slots=True)
class AgentTestPolicy:
    """Prompt policy only; it is not an isolation boundary or command API."""

    backend: TestBackend = "local"
    test_preset: str = PYTHON_UNITTEST_PROFILE.identifier

    def __post_init__(self) -> None:
        if self.backend not in {"local", "docker"}:
            raise ValueError("test backend must be local or docker")
        if self.backend not in TECHNICAL_PROFILES.resolve(self.test_preset).backends:
            raise ValueError("test backend is incompatible with technical profile")

    def _profile(self) -> str:
        return TECHNICAL_PROFILES.resolve(self.test_preset).agent_context()

    def developer_instructions(self) -> str:
        common = self._profile() + " Les commandes de validation restent exclusivement celles du moteur DevLoop. "
        if self.backend == "local":
            return (common + "Crée ou adapte les artefacts de validation requis et exécute les vérifications disponibles "
                    "compatibles avec le profil, sans définir de commande arbitraire.")
        return (common + "Le backend TestRunner effectif est Docker. Crée ou adapte les artefacts de validation, "
                "mais n’exécute ni tests ni code applicatif sur l’hôte et ne lance pas Docker. "
                "L’orchestrateur exécutera les validations indépendantes dans Docker. "
                "Cette instruction ne constitue pas une isolation technique garantie.")

    def reviewer_instructions(self) -> str:
        common = self._profile() + " Ne définis pas de commande de validation arbitraire. "
        if self.backend == "local":
            return common + "Analyse le code et les preuves indépendantes en lecture seule."
        return (common + "Le backend TestRunner effectif est Docker. Utilise les preuves indépendantes fournies par "
                "le TestRunner ; n’exécute ni tests ni code applicatif sur l’hôte et ne lance pas Docker.")
