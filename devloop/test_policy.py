"""Declarative, non-security instructions about the validation backend."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES

TestBackend = Literal["local", "docker"]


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
