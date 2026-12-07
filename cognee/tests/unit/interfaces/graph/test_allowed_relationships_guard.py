"""Offline unit tests for the env-gated COGNEE_ALLOWED_RELATIONSHIPS guard."""

from unittest.mock import MagicMock

import pytest

from cognee.modules.engine.utils.generate_edge_name import (
    FALLBACK_RELATIONSHIP_NAME,
    STRUCTURAL_RELATIONSHIP_NAMES,
    enforce_allowed_relationship,
    get_allowed_relationships,
)
from cognee.modules.graph.utils.expand_with_nodes_and_edges import (
    attach_new_edges_to_data_points,
    construct_data_points_and_edges,
)
from cognee.shared.data_models import Edge as KGEdge
from cognee.shared.data_models import KnowledgeGraph, Node


def _make_chunk():
    chunk = MagicMock()
    chunk.contains = None
    chunk.belongs_to_set = []
    chunk.importance_weight = 0.5
    chunk._produced_edge_identities = []
    chunk._provenance_edges = []
    return chunk


def test_allowlist_unset_leaves_relationships_unchanged(monkeypatch):
    monkeypatch.delenv("COGNEE_ALLOWED_RELATIONSHIPS", raising=False)

    assert get_allowed_relationships() is None
    assert enforce_allowed_relationship("Mentored By", "Alice mentored Bob.") == (
        "mentored_by",
        "Alice mentored Bob.",
    )
    assert enforce_allowed_relationship("Mentored By", None) == ("mentored_by", None)


@pytest.mark.parametrize("raw_value", ["", "   ", " , , "])
def test_allowlist_empty_values_disable_guard(monkeypatch, raw_value):
    monkeypatch.setenv("COGNEE_ALLOWED_RELATIONSHIPS", raw_value)

    assert get_allowed_relationships() is None
    assert enforce_allowed_relationship("Custom Edge", "fact") == ("custom_edge", "fact")


def test_allowlist_normalizes_and_allows_matching_predicates(monkeypatch):
    monkeypatch.setenv("COGNEE_ALLOWED_RELATIONSHIPS", " Works At , located_in, Owner's Role ")

    assert get_allowed_relationships() == frozenset({"works_at", "located_in", "owners_role"})
    assert enforce_allowed_relationship("Works At", "Alice works at Acme.") == (
        "works_at",
        "Alice works at Acme.",
    )
    assert enforce_allowed_relationship("  located in  ", None) == ("located_in", None)


@pytest.mark.parametrize("structural", sorted(STRUCTURAL_RELATIONSHIP_NAMES))
def test_structural_relationships_bypass_allowlist(monkeypatch, structural):
    monkeypatch.setenv("COGNEE_ALLOWED_RELATIONSHIPS", "works_at")

    assert enforce_allowed_relationship(structural, "structural edge") == (
        structural,
        "structural edge",
    )


def test_disallowed_predicate_remaps_to_related_to_and_preserves_raw_predicate(monkeypatch):
    monkeypatch.setenv("COGNEE_ALLOWED_RELATIONSHIPS", "works_at, manages")

    assert enforce_allowed_relationship("Mentored By", "Alice mentored Bob.") == (
        FALLBACK_RELATIONSHIP_NAME,
        "[mentored_by] Alice mentored Bob.",
    )
    assert enforce_allowed_relationship("Mentored By", None) == (
        FALLBACK_RELATIONSHIP_NAME,
        "[mentored_by]",
    )
    assert enforce_allowed_relationship("Mentored By", "   ") == (
        FALLBACK_RELATIONSHIP_NAME,
        "[mentored_by]",
    )
    assert enforce_allowed_relationship("Mentored By", "[mentored_by] Already tagged.") == (
        FALLBACK_RELATIONSHIP_NAME,
        "[mentored_by] Already tagged.",
    )


def test_construct_data_points_and_edges_respects_allowlist_env(monkeypatch):
    nodes = [
        Node(id="n1", name="Alice", type="Person", description="Engineer"),
        Node(id="n2", name="Acme", type="Company", description="Org"),
        Node(id="n3", name="Bob", type="Person", description="Colleague"),
        Node(id="n4", name="Carol", type="Person", description="Peer"),
    ]
    edges = [
        KGEdge(
            source_node_id="n1",
            target_node_id="n2",
            relationship_name="Works At",
            description="Alice works at Acme.",
        ),
        KGEdge(
            source_node_id="n1",
            target_node_id="n3",
            relationship_name="Mentored By",
            description="Alice was mentored by Bob.",
        ),
        KGEdge(
            source_node_id="n1",
            target_node_id="n4",
            relationship_name="Collaborated With",
            description=None,
        ),
        KGEdge(
            source_node_id="n3",
            target_node_id="n2",
            relationship_name="is_part_of",
            description="Bob is part of Acme.",
        ),
    ]

    # Unset env: stock behavior preserved
    monkeypatch.delenv("COGNEE_ALLOWED_RELATIONSHIPS", raising=False)
    chunk_unset = _make_chunk()
    dps_unset, edges_unset = construct_data_points_and_edges(
        [chunk_unset], [KnowledgeGraph(nodes=nodes, edges=edges)]
    )
    attach_new_edges_to_data_points(dps_unset, edges_unset, set())
    alice_unset = next(dp for dp in dps_unset.values() if dp.name == "alice")
    assert {e.relationship_type: e.edge_text for e, _ in alice_unset.relations} == {
        "works_at": "Alice works at Acme.",
        "mentored_by": "Alice was mentored by Bob.",
        "collaborated_with": None,
    }

    # Set env: allowlisted & structural preserved, disallowed remapped to related_to with [raw]
    monkeypatch.setenv("COGNEE_ALLOWED_RELATIONSHIPS", "works_at, located_in")
    chunk_guarded = _make_chunk()
    dps_guarded, edges_guarded = construct_data_points_and_edges(
        [chunk_guarded], [KnowledgeGraph(nodes=nodes, edges=edges)]
    )
    attach_new_edges_to_data_points(dps_guarded, edges_guarded, set())

    alice_guarded = next(dp for dp in dps_guarded.values() if dp.name == "alice")
    relations_by_target = {
        target.name: (edge.relationship_type, edge.edge_text)
        for edge, target in alice_guarded.relations
    }
    assert relations_by_target == {
        "acme": ("works_at", "Alice works at Acme."),
        "bob": ("related_to", "[mentored_by] Alice was mentored by Bob."),
        "carol": ("related_to", "[collaborated_with]"),
    }

    bob_guarded = next(dp for dp in dps_guarded.values() if dp.name == "bob")
    assert [(e.relationship_type, e.edge_text) for e, _ in bob_guarded.relations] == [
        ("is_part_of", "Bob is part of Acme.")
    ]

    provenance_rels = [(rel, meta["edge_text"]) for _, _, rel, meta in chunk_guarded._provenance_edges]
    assert ("related_to", "[mentored_by] Alice was mentored by Bob.") in provenance_rels
    assert ("related_to", "[collaborated_with]") in provenance_rels
    assert ("works_at", "Alice works at Acme.") in provenance_rels
    assert ("is_part_of", "Bob is part of Acme.") in provenance_rels
