"""
Veterinary clinical DataPoint models for constrained FalkorDB graph extraction.

Field names on relationship-typed attributes become FalkorDB edge labels,
so the vocabulary is closed by design.
"""

from typing import Any, List

from cognee.infrastructure.engine import DataPoint


class Species(DataPoint):
    """Animal species (e.g. Canine, Feline, Equine)."""

    name: str
    metadata: dict = {"index_fields": ["name"]}


class Breed(DataPoint):
    """Breed within a species (e.g. Labrador Retriever, Maine Coon)."""

    name: str
    is_species: Any = None  # -> Species
    metadata: dict = {"index_fields": ["name"]}


class BodySystem(DataPoint):
    """Anatomical body system (e.g. Respiratory, Cardiovascular)."""

    name: str
    metadata: dict = {"index_fields": ["name"]}


class Anatomy(DataPoint):
    """Anatomical structure belonging to a body system."""

    name: str
    is_body_system: Any = None  # -> BodySystem
    metadata: dict = {"index_fields": ["name"]}


class ClinicalSign(DataPoint):
    """Observable clinical sign or symptom."""

    name: str
    description: str = ""
    metadata: dict = {"index_fields": ["name", "description"]}


class Medication(DataPoint):
    """Pharmacological agent or drug."""

    name: str
    metadata: dict = {"index_fields": ["name"]}


class Pathogen(DataPoint):
    """Infectious agent (bacterial, viral, fungal, parasitic)."""

    name: str
    metadata: dict = {"index_fields": ["name"]}


class Procedure(DataPoint):
    """Clinical procedure or intervention."""

    name: str
    description: str = ""
    metadata: dict = {"index_fields": ["name", "description"]}


class Treatment(DataPoint):
    """Treatment regimen combining medications and/or procedures."""

    name: str
    uses_medication: Any = None  # -> Medication
    involves_procedure: Any = None  # -> Procedure
    metadata: dict = {"index_fields": ["name"]}


class Diagnosis(DataPoint):
    """Clinical diagnosis linking signs, anatomy, and treatments."""

    name: str
    description: str = ""
    has_clinical_sign: Any = None  # -> ClinicalSign
    treated_with: Any = None  # -> Treatment
    affected_anatomy: Any = None  # -> Anatomy
    metadata: dict = {"index_fields": ["name", "description"]}


class VeterinaryCase(DataPoint):
    """Top-level veterinary case tying species, breed, and diagnoses together."""

    name: str
    description: str = ""
    species: Any = None  # -> Species
    breed: Any = None  # -> Breed
    has_diagnosis: Any = None  # -> Diagnosis
    metadata: dict = {"index_fields": ["name", "description"]}
