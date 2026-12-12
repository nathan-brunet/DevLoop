"""Explicit, non-security instructions for agents about the test backend."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

TestBackend = Literal["local", "docker"]


@dataclass(frozen=True, slots=True)
class AgentTestPolicy:
    """Prompt policy; it does not technically sandbox an agent's commands."""

    backend: TestBackend = "local"

    def __post_init__(self) -> None:
        if self.backend not in {"local", "docker"}:
            raise ValueError("test backend must be local or docker")

    def developer_instructions(self) -> str:
        if self.backend == "local":
            return "Écris ou adapte les tests nécessaires et exécute les vérifications disponibles."
        return (
            "Le backend TestRunner effectif est Docker. Écris ou adapte les tests nécessaires, mais n’exécute "
            "ni tests ni code applicatif sur l’hôte, et ne lance pas Docker. L’orchestrateur exécutera les tests "
            "indépendants dans Docker. Tu peux effectuer les lectures, modifications et inspections statiques nécessaires."
        )

    def reviewer_instructions(self) -> str:
        if self.backend == "local":
            return "Tu peux exécuter les vérifications compatibles avec le sandbox read-only."
        return (
            "Le backend TestRunner effectif est Docker. Utilise les preuves indépendantes fournies par le TestRunner; "
            "n’exécute ni tests ni code applicatif sur l’hôte et ne lance pas Docker. Tu peux effectuer les lectures "
            "et inspections statiques compatibles avec le sandbox read-only."
        )
