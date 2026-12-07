import os

STRUCTURAL_RELATIONSHIP_NAMES: frozenset[str] = frozenset(
    {"contains", "belongs_to_set", "is_a", "is_part_of", "made_from"}
)
FALLBACK_RELATIONSHIP_NAME = "related_to"


def generate_edge_name(name: str) -> str:
    return name.lower().replace(" ", "_").replace("'", "")


def get_allowed_relationships() -> frozenset[str] | None:
    raw = os.environ.get("COGNEE_ALLOWED_RELATIONSHIPS", "").strip()
    if not raw:
        return None
    allowed = frozenset(
        normalized
        for item in raw.split(",")
        if (normalized := generate_edge_name(item.strip()))
    )
    return allowed or None


def enforce_allowed_relationship(
    relationship_name: str,
    description: str | None = None,
) -> tuple[str, str | None]:
    """Clamp extracted predicates to COGNEE_ALLOWED_RELATIONSHIPS when set."""
    normalized = generate_edge_name(relationship_name)
    allowed = get_allowed_relationships()
    if allowed is None:
        return normalized, description

    cleaned = generate_edge_name(relationship_name.strip())
    if cleaned in STRUCTURAL_RELATIONSHIP_NAMES or cleaned in allowed:
        return cleaned, description

    if not cleaned:
        return FALLBACK_RELATIONSHIP_NAME, description

    prefix = f"[{cleaned}]"
    clean_description = description.strip() if isinstance(description, str) else ""
    if not clean_description:
        preserved = prefix
    elif clean_description.startswith(prefix):
        preserved = clean_description
    else:
        preserved = f"{prefix} {clean_description}"
    return FALLBACK_RELATIONSHIP_NAME, preserved
