#!/usr/bin/env python3
"""Deterministic dataset replay utility for FalkorDB cutover.

Reads the PostgreSQL ``nodes``/``edges`` ledger for a single Cognee dataset,
projects deterministic *latest logical rows*, applies the installed FalkorDB
adapter's exact relationship sanitizer, reconciles sanitizer collisions, and
produces idempotent, fully-parameterized Cypher that re-materializes the graph
into an isolated UUID-named FalkorDB graph.

Design invariants (see ``docs/plans/2026-07-23-all-datasets-falkor-cutover.md``
Task 1):

* Node identity is ``nodes.slug`` (property ``id`` normalized to the slug).
* Edge identity is the latest ``(source_node_id, destination_node_id,
  semantic_relation)`` tuple -- *never* the edge slug.  The semantic relation
  is the first non-blank of ``attributes.relationship_type`` then
  ``relationship_name``.
* The *installed* FalkorDB adapter sanitizer is applied verbatim; collisions it
  introduces are reconciled deterministically (one survivor, rest quarantined).
* Missing-endpoint ("orphan") edges are quarantined -- endpoints are never
  synthesized.
* Every node carries its dynamic (sanitized) label plus the stable indexed
  ``RecoveryNode`` label.
* Unsupported nested properties are Canonical-JSON encoded; top-level nulls are
  omitted.
* Double opt-in: ``--apply`` requires ``--target <same UUID>``.
* **Never** deletes or drops a graph.  No generated statement contains
  ``DELETE``/``DROP``/``REMOVE``.
* Reports are credential-free (counts + content hashes only).

All graph planning logic is *pure*: it operates on plain row dicts and an
injected sanitizer callable, so it is fully unit-testable with no DB, no
FalkorDB, and no live import of the adapter.  The I/O layer (PostgreSQL reads,
Cypher execution) is dependency-injected and only reached from the CLI entry
point.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import UUID

__all__ = [
    "canonical_json",
    "omit_top_level_nulls",
    "flatten_properties",
    "semantic_relation",
    "select_latest",
    "select_latest_nodes",
    "select_latest_edges",
    "quarantine_orphan_edges",
    "reconcile_collision_edges",
    "build_node_payload",
    "build_edge_payload",
    "build_node_cypher",
    "build_edge_cypher",
    "build_replay_plan",
    "ReplayPlan",
    "plan_report",
    "default_sanitizer",
    "main",
]

# ---------------------------------------------------------------------------
# Canonical encoding helpers
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    """Deterministic JSON encoding.

    Used to (a) JSON-encode unsupported nested properties into strings, and
    (b) hash node/edge identity sets for credential-free reports.  Stable across
    runs and processes: sorted keys, minimal separators, non-ASCII preserved,
    non-serializable objects fall back to ``str()``.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def omit_top_level_nulls(d: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``d`` with top-level ``None`` values removed.

    Only the *top* level is filtered -- nested ``null`` values inside encoded
    JSON strings are preserved verbatim, matching the requirement "omit
    top-level nulls".
    """
    return {k: v for k, v in d.items() if v is not None}


def _is_scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def flatten_properties(
    attributes: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the property map written onto a graph entity.

    * Scalars (str/int/float/bool) are kept as-is.
    * Nested ``dict``/``list`` values are Canonical-JSON encoded into strings
      (FalkorDB cannot store arbitrary nested maps on nodes/edges reliably).
    * ``None`` top-level entries are omitted.

    ``extra`` properties are merged on top of ``attributes`` (extra wins) so
    known columns (``type``, ``label``...) can be promoted into properties.
    """
    merged: dict[str, Any] = {}
    if attributes:
        merged.update(attributes)
    if extra:
        merged.update(extra)
    out: dict[str, Any] = {}
    for key, value in merged.items():
        if value is None:
            continue
        if _is_scalar(value):
            out[key] = value
        else:
            # dict / list / other non-scalar -> canonical JSON string
            out[key] = canonical_json(value)
    return out


# ---------------------------------------------------------------------------
# Semantic relation extraction (edge identity)
# ---------------------------------------------------------------------------


def semantic_relation(edge_row: Mapping[str, Any]) -> str | None:
    """First non-blank of ``attributes.relationship_type`` then
    ``relationship_name``.  Returns ``None`` when both are blank/absent.

    Per requirement 4: edge identity never uses the edge slug.
    """
    attrs = edge_row.get("attributes") or {}
    if isinstance(attrs, Mapping):
        rt = attrs.get("relationship_type")
        if isinstance(rt, str) and rt.strip():
            return rt.strip()
    rn = edge_row.get("relationship_name")
    if isinstance(rn, str) and rn.strip():
        return rn.strip()
    return None


# ---------------------------------------------------------------------------
# Latest logical-row projection (deterministic)
# ---------------------------------------------------------------------------


def _row_sort_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """Deterministic ordering key without mixing datetime and string types."""
    created = row.get("created_at")
    if isinstance(created, datetime):
        # ISO text is lexicographically sortable and avoids naive/aware datetime
        # comparison errors when ledger rows contain a mixture of representations.
        ts = created.isoformat()
    elif created is None:
        ts = ""
    else:
        ts = str(created)
    rid = row.get("id")
    return (ts, str(rid) if rid is not None else "")


def select_latest(
    rows: Iterable[Mapping[str, Any]],
    key_fn: Callable[[Mapping[str, Any]], Any],
) -> tuple[dict[Any, dict[str, Any]], list[dict[str, Any]]]:
    """Project *latest* logical row per ``key_fn(row)``.

    Rows whose key is ``None`` are returned separately in ``dropped`` (they have
    no usable identity).  Returns ``(latest_map, dropped_rows)`` where
    ``latest_map`` maps ``key -> row`` and ``dropped_rows`` preserves input
    order.
    """
    latest: dict[Any, dict[str, Any]] = {}
    dropped: list[dict[str, Any]] = []
    for row in rows:
        row_dict = dict(row)
        key = key_fn(row_dict)
        if key is None:
            dropped.append(row_dict)
            continue
        current = latest.get(key)
        if current is None or _row_sort_key(row_dict) > _row_sort_key(current):
            latest[key] = row_dict
    return latest, dropped


def select_latest_nodes(
    node_rows: Iterable[Mapping[str, Any]],
) -> dict[Any, dict[str, Any]]:
    """Latest node per ``slug`` (node identity).  All nodes have a slug, so none
    are dropped."""
    latest, _dropped = select_latest(node_rows, key_fn=lambda r: r.get("slug"))
    return latest


def select_latest_edges(
    edge_rows: Iterable[Mapping[str, Any]],
) -> tuple[dict[tuple, dict[str, Any]], list[dict[str, Any]]]:
    """Latest edge per ``(source_node_id, destination_node_id, semantic_relation)``.

    Edges with no usable semantic relation are dropped (returned separately) --
    they are later counted as ``no_relation`` quarantine.  Edge slug is *never*
    part of the identity key.
    """

    def _key(r: Mapping[str, Any]):
        rel = semantic_relation(r)
        if rel is None:
            return None
        return (
            str(r.get("source_node_id")),
            str(r.get("destination_node_id")),
            rel,
        )

    return select_latest(edge_rows, key_fn=_key)


# ---------------------------------------------------------------------------
# Orphan quarantine + sanitizer-collision reconciliation
# ---------------------------------------------------------------------------


def quarantine_orphan_edges(
    latest_edges: Mapping[tuple, Mapping[str, Any]],
    present_node_ids: set[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split latest edges into ``(valid, orphaned)``.

    An edge is an orphan when its ``source_node_id`` or ``destination_node_id``
    is absent from the dataset's node set.  Endpoints are never synthesized.
    """
    valid: list[dict[str, Any]] = []
    orphaned: list[dict[str, Any]] = []
    for _key, row in latest_edges.items():
        row_dict = dict(row)
        src = str(row_dict.get("source_node_id"))
        dst = str(row_dict.get("destination_node_id"))
        if src in present_node_ids and dst in present_node_ids:
            valid.append(row_dict)
        else:
            orphaned.append(row_dict)
    return valid, orphaned


def reconcile_collision_edges(
    valid_edges: Sequence[Mapping[str, Any]],
    sanitizer: Callable[[str], str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply the installed sanitizer and reconcile collisions deterministically.

    Two distinct original relations between the same endpoint pair may sanitize
    to the same Cypher rel type (e.g. ``related-to`` and ``related to`` both
    become ``related_to``).  For each ``(src, dst, sanitized_rel)`` group with
    more than one distinct original relation, exactly one survivor is kept --
    chosen deterministically by ``(original_relation, edge_id)`` ascending --
    and the remainder are quarantined as collisions.

    Returns ``(reconciled_edges, collision_quarantine)``.  Each reconciled edge
    dict gains a ``_sanitized_rel`` key; each quarantined edge gains
    ``_sanitized_rel`` and ``_collision_winner`` keys for traceability.
    """
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for edge in valid_edges:
        e = dict(edge)
        rel = semantic_relation(e)
        # rel is guaranteed non-None here (these are latest, non-dropped edges).
        sanitized = sanitizer(rel if rel is not None else "")
        e["_sanitized_rel"] = sanitized
        src = str(e.get("source_node_id"))
        dst = str(e.get("destination_node_id"))
        groups.setdefault((src, dst, sanitized), []).append(e)

    reconciled: list[dict[str, Any]] = []
    collisions: list[dict[str, Any]] = []
    for _group_key, members in groups.items():
        # Deterministic survivor: smallest (original_relation, edge_id).
        members.sort(
            key=lambda m: (
                semantic_relation(m) or "",
                str(m.get("id") or ""),
            )
        )
        winner = members[0]
        reconciled.append(winner)
        for loser in members[1:]:
            loser["_collision_winner"] = winner.get("id")
            collisions.append(loser)
    # Stable, deterministic ordering of output by endpoint + relation.
    reconciled.sort(
        key=lambda m: (
            str(m.get("source_node_id")),
            str(m.get("destination_node_id")),
            m["_sanitized_rel"],
            str(m.get("id")),
        )
    )
    collisions.sort(
        key=lambda m: (
            str(m.get("source_node_id")),
            str(m.get("destination_node_id")),
            m["_sanitized_rel"],
            str(m.get("id")),
        )
    )
    return reconciled, collisions


# ---------------------------------------------------------------------------
# Payload construction (id=slug, dynamic + RecoveryNode label)
# ---------------------------------------------------------------------------

RECOVERY_NODE_LABEL = "RecoveryNode"


def build_node_payload(
    node_row: Mapping[str, Any],
    sanitizer: Callable[[str], str],
) -> dict[str, Any]:
    """Build the FalkorDB node payload.

    * ``id`` property is normalized to ``str(slug)`` (node identity).
    * Labels: the sanitized dynamic label (``type`` then ``label`` then
      ``"Entity"``) plus the stable ``RecoveryNode`` label.
    * Properties: flattened (nested -> canonical JSON, nulls omitted).  The
      ``id`` is carried in the MERGE pattern, not duplicated into properties.
    """
    slug = node_row.get("slug")
    dynamic_raw = (
        node_row.get("type")
        or node_row.get("label")
        or "Entity"
    )
    dynamic_label = sanitizer(str(dynamic_raw)) if dynamic_raw else "Entity"
    if not dynamic_label:
        dynamic_label = "Entity"

    props = flatten_properties(
        node_row.get("attributes"),
        extra={
            "type": node_row.get("type"),
            "label": node_row.get("label"),
            "data_id": str(node_row["data_id"]) if node_row.get("data_id") else None,
        },
    )
    # ``id`` lives in the MERGE pattern; do not duplicate as a property.
    props.pop("id", None)
    props = omit_top_level_nulls(props)

    labels = [dynamic_label, RECOVERY_NODE_LABEL]
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique_labels: list[str] = []
    for lab in labels:
        if lab not in seen:
            seen.add(lab)
            unique_labels.append(lab)

    return {
        "id": str(slug),
        "labels": unique_labels,
        "properties": props,
    }


def build_edge_payload(
    edge_row: Mapping[str, Any],
    node_id_to_slug: Mapping[Any, Any],
    sanitizer: Callable[[str], str],
) -> dict[str, Any]:
    """Build the FalkorDB edge payload.

    Endpoints are translated from the surrogate ``nodes.id`` references
    (``source_node_id``/``destination_node_id``) to the node *slug*, which is the
    graph identity (``id`` property).  The rel type is the already-sanitized
    value computed during reconciliation.
    """
    src_slug = node_id_to_slug.get(str(edge_row.get("source_node_id")))
    dst_slug = node_id_to_slug.get(str(edge_row.get("destination_node_id")))
    rel_type = edge_row.get("_sanitized_rel") or sanitizer(
        semantic_relation(edge_row) or ""
    )

    props = flatten_properties(
        edge_row.get("attributes"),
        extra={
            "relationship_name": edge_row.get("relationship_name"),
            "label": edge_row.get("label"),
            "data_id": str(edge_row["data_id"]) if edge_row.get("data_id") else None,
        },
    )
    props.pop("id", None)
    props = omit_top_level_nulls(props)

    return {
        "source": str(src_slug) if src_slug is not None else None,
        "target": str(dst_slug) if dst_slug is not None else None,
        "rel_type": rel_type,
        "properties": props,
    }


# ---------------------------------------------------------------------------
# Parameterized, idempotent Cypher generation
# ---------------------------------------------------------------------------

_FORBIDDEN_RE = re.compile(r"\b(DELETE|DROP|REMOVE|DETACH)\b", re.IGNORECASE)
# A Cypher-safe identifier: letters/digits/underscore, leading non-digit.
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BACKTICK_TOKEN_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")


def _assert_safe_identifier(name: str, kind: str) -> str:
    if not name or not _SAFE_IDENT_RE.match(name):
        raise ValueError(f"Unsafe {kind} identifier produced by sanitizer: {name!r}")
    return name


def _assert_no_forbidden(query: str) -> None:
    """Defense in depth: no generated statement may mutate the graph schema by
    deletion.  This makes the 'never delete/drop' invariant testable.

    Backtick-quoted identifiers (dynamic labels, relationship types) are masked
    before scanning: they are already charset-validated by
    ``_assert_safe_identifier`` and cannot carry statement syntax, while
    legitimate data-driven type names like ``can_delete``/``can_remove`` must
    not trip the guard.  Real mutating keywords (DETACH DELETE / REMOVE / DROP)
    always appear as bare Cypher keywords, never inside backticks.
    """
    masked = _BACKTICK_TOKEN_RE.sub("`ID`", query)
    if _FORBIDDEN_RE.search(masked):
        raise AssertionError(
            "Refusing to emit a graph-mutating (DELETE/DROP/REMOVE) statement."
        )


def build_node_cypher(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Idempotently adopt a pre-existing runtime node by its stable identity.

    The identity MERGE names only ``RecoveryNode``. Dynamic labels are applied
    afterwards so a same-id runtime node which lacks that label is adopted rather
    than duplicated by a label-qualified MERGE.
    """
    labels = payload.get("labels") or [RECOVERY_NODE_LABEL]
    dynamic_labels = [str(label) for label in labels if str(label) != RECOVERY_NODE_LABEL]
    label_set = " ".join(
        f"SET n:`{_assert_safe_identifier(label, 'label')}`" for label in dynamic_labels
    )
    query = f"MERGE (n:`{RECOVERY_NODE_LABEL}` {{id: $node_id}}) {label_set} SET n += $props"
    _assert_no_forbidden(query)
    return query, {"node_id": payload["id"], "props": dict(payload.get("properties") or {})}


def build_edge_cypher(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Idempotent, parameterized edge MERGE.

    Rel type is interpolated as a safe backticked literal; endpoints and
    properties are bound parameters.  ``MERGE`` keeps a second apply idempotent.
    """
    rel_type = _assert_safe_identifier(str(payload["rel_type"]), "relationship")
    props = dict(payload.get("properties") or {})
    query = (
        f"MATCH (a {{id: $src}}), (b {{id: $dst}}) "
        f"MERGE (a)-[r:`{rel_type}`]->(b) "
        f"SET r += $props"
    )
    _assert_no_forbidden(query)
    params = {
        "src": payload["source"],
        "dst": payload["target"],
        "props": props or {},
    }
    return query, params


# ---------------------------------------------------------------------------
# Pure replay plan + credential-free report
# ---------------------------------------------------------------------------


@dataclass
class ReplayPlan:
    """Pure result of replay planning -- no I/O performed."""

    dataset_id: str
    node_payloads: list[dict[str, Any]] = field(default_factory=list)
    edge_payloads: list[dict[str, Any]] = field(default_factory=list)
    quarantine: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    node_id_to_slug: dict[Any, Any] = field(default_factory=dict)

    @property
    def node_count(self) -> int:
        return len(self.node_payloads)

    @property
    def edge_count(self) -> int:
        return len(self.edge_payloads)


def build_replay_plan(
    node_rows: Iterable[Mapping[str, Any]],
    edge_rows: Iterable[Mapping[str, Any]],
    dataset_id: str,
    sanitizer: Callable[[str], str],
) -> ReplayPlan:
    """Compute the full replay plan from raw ledger rows -- pure, no I/O.

    Steps:
      1. latest node per slug;
      2. latest edge per (src, dst, semantic_relation); no-relation edges drop
         to quarantine;
      3. orphan edges (missing endpoint) drop to quarantine;
      4. sanitizer applied, collisions reconciled (one survivor, rest
         quarantined);
      5. node + edge payloads built.
    """
    plan = ReplayPlan(dataset_id=dataset_id)
    plan.quarantine.setdefault("no_relation_edges", [])
    plan.quarantine.setdefault("orphan_edges", [])
    plan.quarantine.setdefault("collision_edges", [])

    # 1. latest logical nodes plus every physical-id alias for those slugs.
    all_node_rows = [dict(row) for row in node_rows]
    latest_nodes = select_latest_nodes(all_node_rows)
    selected_slugs = {str(slug) for slug in latest_nodes}
    node_id_to_slug: dict[Any, Any] = {
        str(row["id"]): str(row["slug"])
        for row in all_node_rows
        if row.get("id") is not None
        and row.get("slug") is not None
        and str(row["slug"]) in selected_slugs
    }
    node_id_to_slug.update({slug: slug for slug in selected_slugs})
    present_node_ids: set[Any] = set(selected_slugs)
    plan.node_id_to_slug = node_id_to_slug

    # 2. Normalize physical endpoint IDs to logical slugs before latest-edge
    # selection, so aliases cannot produce duplicate logical relationships.
    normalized_edge_rows: list[dict[str, Any]] = []
    for row in edge_rows:
        normalized = dict(row)
        source_key = str(normalized.get("source_node_id"))
        destination_key = str(normalized.get("destination_node_id"))
        normalized["source_node_id"] = node_id_to_slug.get(source_key, source_key)
        normalized["destination_node_id"] = node_id_to_slug.get(
            destination_key, destination_key
        )
        normalized_edge_rows.append(normalized)
    latest_edges, no_relation = select_latest_edges(normalized_edge_rows)
    for r in no_relation:
        plan.quarantine["no_relation_edges"].append(dict(r))

    # 3. orphan quarantine
    valid_edges, orphan_edges = quarantine_orphan_edges(latest_edges, present_node_ids)
    for r in orphan_edges:
        plan.quarantine["orphan_edges"].append(r)

    # 4. sanitizer + collision reconciliation
    reconciled, collisions = reconcile_collision_edges(valid_edges, sanitizer)
    for r in collisions:
        plan.quarantine["collision_edges"].append(r)

    # 5. payloads
    for node_row in latest_nodes.values():
        plan.node_payloads.append(build_node_payload(node_row, sanitizer))
    for edge_row in reconciled:
        plan.edge_payloads.append(
            build_edge_payload(edge_row, node_id_to_slug, sanitizer)
        )

    return plan


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def plan_report(plan: ReplayPlan, mode: str, applied: bool) -> dict[str, Any]:
    """Credential-free summary: counts + content hashes only.

    No connection strings, URLs, passwords, or env values are included.  Hashes
    are over canonical JSON of the sorted node ids (slugs) and edge identity
    triples, giving a stable fingerprint for cross-run equality checks.
    """
    node_ids = sorted(p["id"] for p in plan.node_payloads)
    edge_idents = sorted(
        (p["source"], p["target"], p["rel_type"]) for p in plan.edge_payloads
    )
    quarantine_counts = {k: len(v) for k, v in plan.quarantine.items()}
    return {
        "dataset": plan.dataset_id,
        "mode": mode,
        "applied": applied,
        "node_count": plan.node_count,
        "edge_count": plan.edge_count,
        "quarantine": quarantine_counts,
        "node_id_hash": _sha256_hex(canonical_json(node_ids)),
        "edge_id_hash": _sha256_hex(canonical_json(edge_idents)),
    }


# ---------------------------------------------------------------------------
# Sanitizer acquisition (lazy; real adapter in prod)
# ---------------------------------------------------------------------------


def _load_installed_sanitizer() -> Callable[[Any, str], str]:
    """Load only the pinned adapter sanitizer AST without importing Cognee."""
    import ast
    from importlib.metadata import distribution

    dist = distribution("cognee-community-hybrid-adapter-falkor")
    source_path = dist.locate_file(
        "cognee_community_hybrid_adapter_falkor/falkor_adapter.py"
    )
    source_file = Path(str(source_path))
    tree = ast.parse(source_file.read_text(encoding="utf-8"), filename=str(source_file))
    function = next(
        item
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "FalkorDBAdapter"
        for item in node.body
        if isinstance(item, ast.FunctionDef) and item.name == "sanitize_relationship_name"
    )
    function.decorator_list = []
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    namespace: dict[str, Any] = {}
    exec(compile(module, str(source_file), "exec"), namespace)
    return namespace["sanitize_relationship_name"]


def default_sanitizer() -> Callable[[str], str]:
    """Return the exact installed sanitizer without Cognee bootstrap side effects."""
    sanitizer = _load_installed_sanitizer()
    return lambda value: sanitizer(None, value)


# ---------------------------------------------------------------------------
# Bounded batching of Cypher statements
# ---------------------------------------------------------------------------


def _chunks(rows: Sequence[dict[str, Any]], batch_size: int) -> Iterable[list[dict[str, Any]]]:
    for start in range(0, len(rows), batch_size):
        yield list(rows[start : start + batch_size])


def iter_node_batches(
    plan: ReplayPlan, batch_size: int
) -> Iterable[tuple[str, dict[str, Any]]]:
    """Yield true parameterized UNWIND batches, grouped by dynamic labels."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for payload in plan.node_payloads:
        labels = tuple(str(label) for label in payload.get("labels", []) if str(label) != RECOVERY_NODE_LABEL)
        for label in labels:
            _assert_safe_identifier(label, "label")
        groups.setdefault(labels, []).append({"id": payload["id"], "properties": dict(payload.get("properties") or {})})
    for labels, rows in sorted(groups.items()):
        label_sets = " ".join(f"SET n:`{label}`" for label in labels)
        query = f"UNWIND $rows AS row MERGE (n:`{RECOVERY_NODE_LABEL}` {{id: row.id}}) {label_sets} SET n += row.properties"
        _assert_no_forbidden(query)
        for chunk in _chunks(rows, batch_size):
            yield query, {"rows": chunk}


def iter_edge_batches(
    plan: ReplayPlan, batch_size: int
) -> Iterable[tuple[str, dict[str, Any]]]:
    """Yield true UNWIND batches grouped by safe relationship type."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    groups: dict[str, list[dict[str, Any]]] = {}
    for payload in plan.edge_payloads:
        rel_type = _assert_safe_identifier(str(payload["rel_type"]), "relationship")
        groups.setdefault(rel_type, []).append({
            "source": payload["source"], "target": payload["target"],
            "properties": dict(payload.get("properties") or {}),
        })
    for rel_type, rows in sorted(groups.items()):
        query = (
            f"UNWIND $rows AS row MATCH (a:`{RECOVERY_NODE_LABEL}` {{id: row.source}}), "
            f"(b:`{RECOVERY_NODE_LABEL}` {{id: row.target}}) "
            f"MERGE (a)-[r:`{rel_type}`]->(b) SET r += row.properties"
        )
        _assert_no_forbidden(query)
        for chunk in _chunks(rows, batch_size):
            yield query, {"rows": chunk}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="falkor_dataset_replay",
        description=(
            "Deterministically replay a Cognee dataset graph into an isolated "
            "UUID-named FalkorDB graph from the PostgreSQL nodes/edges ledger."
        ),
    )
    parser.add_argument(
        "--dataset",
        required=True,
        help="Exact dataset UUID to replay.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply Cypher writes (default: dry-run only).",
    )
    parser.add_argument(
        "--target",
        default=None,
        help=(
            "Required together with --apply and MUST equal --dataset (double "
            "opt-in)."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Maximum entities per bounded UNWIND batch (default: 500).",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="Optional path to write the credential-free JSON report.",
    )
    return parser


def _validate_uuid(text: str) -> UUID:
    try:
        return UUID(text)
    except (ValueError, AttributeError, TypeError) as exc:
        raise SystemExit(f"Invalid dataset UUID: {text!r} ({exc})")


def _check_apply_guard(args: argparse.Namespace) -> None:
    """Double opt-in: --apply requires --target == --dataset (exact UUID)."""
    if not args.apply:
        return
    if not args.target:
        raise SystemExit(
            "--apply requires --target <same UUID> (double opt-in). Refusing."
        )
    ds = _validate_uuid(args.dataset)
    tgt = _validate_uuid(args.target)
    if ds != tgt:
        raise SystemExit(
            f"--target {args.target} does not match --dataset {args.dataset}. "
            "Refusing to apply (double opt-in guard)."
        )


async def _read_ledger_rows(dataset_id: UUID):
    """Read one dataset ledger directly via asyncpg in a read-only transaction."""
    import asyncpg  # type: ignore
    from dotenv import load_dotenv  # type: ignore

    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    required = ("DB_HOST", "DB_PORT", "DB_USERNAME", "DB_PASSWORD", "DB_NAME")
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise RuntimeError(f"missing database environment keys: {', '.join(missing)}")

    connection = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_USERNAME"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
    )
    nodes_sql = """
        SELECT id, slug, user_id, data_id, dataset_id, pipeline_run_id,
               label, type, indexed_fields, attributes, created_at
        FROM nodes
        WHERE dataset_id = $1::uuid
    """
    edges_sql = """
        SELECT id, slug, user_id, data_id, dataset_id, pipeline_run_id,
               source_node_id, destination_node_id, relationship_name,
               label, attributes, created_at
        FROM edges
        WHERE dataset_id = $1::uuid
    """
    def decode_row(row: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(row)
        for key in ("attributes", "indexed_fields"):
            value = payload.get(key)
            if isinstance(value, str):
                payload[key] = json.loads(value)
        return payload

    try:
        async with connection.transaction(readonly=True):
            node_rows = [decode_row(row) for row in await connection.fetch(nodes_sql, dataset_id)]
            edge_rows = [decode_row(row) for row in await connection.fetch(edges_sql, dataset_id)]
        return node_rows, edge_rows
    finally:
        await connection.close()


def _target_graph(graph_name: str, falkor_factory: Callable[..., Any] | None = None) -> Any:
    """Connect directly to the exact UUID target graph; never resolve dataset routing."""
    if falkor_factory is None:
        from falkordb import FalkorDB  # type: ignore
        falkor_factory = FalkorDB
    assert falkor_factory is not None
    # Credentials deliberately come only from the environment and are never
    # accepted by CLI arguments or included in a report/log message.
    password = os.environ.get("FALKOR_PASSWORD")
    if not password:
        raise RuntimeError("FALKOR_PASSWORD environment variable is required")
    client = falkor_factory(host="cognee-falkordb", port=6379, password=password)
    return client.select_graph(graph_name)


def _query_rows(graph: Any, query: str, params: Mapping[str, Any] | None = None) -> list[list[Any]]:
    result = graph.query(query, dict(params or {}))
    # Falkor's ResultSet exposes .result_set; tests can use a simple list.
    rows = getattr(result, "result_set", result)
    if rows is None:
        return []
    return [list(row) for row in rows]


def _ensure_recovery_node_index(graph: Any) -> None:
    try:
        _query_rows(graph, f"CREATE INDEX FOR (n:`{RECOVERY_NODE_LABEL}`) ON (n.id)")
    except Exception as exc:
        message = str(exc).lower()
        # FalkorDB reports a repeat CREATE INDEX as "Attribute 'id' is already
        # indexed" rather than "already exists"; both are idempotent no-ops.
        if "already exists" not in message and "already indexed" not in message:
            raise


def _graph_counts(graph: Any) -> tuple[int, int]:
    node_rows = _query_rows(graph, "MATCH (n) RETURN count(n)")
    edge_rows = _query_rows(graph, "MATCH ()-[r]->() RETURN count(r)")
    if len(node_rows) != 1 or not node_rows[0]:
        raise RuntimeError("unexpected Falkor node-count response")
    if len(edge_rows) != 1 or not edge_rows[0]:
        raise RuntimeError("unexpected Falkor edge-count response")
    return int(node_rows[0][0]), int(edge_rows[0][0])


def _assert_empty_target(graph: Any) -> None:
    node_count, edge_count = _graph_counts(graph)
    if node_count or edge_count:
        raise RuntimeError(
            f"target graph is not empty (nodes={node_count}, edges={edge_count}); refusing additive replay"
        )


def _expected_validation(plan: ReplayPlan) -> dict[str, Any]:
    report = plan_report(plan, mode="apply", applied=True)
    return {key: report[key] for key in ("node_count", "edge_count", "node_id_hash", "edge_id_hash")}


def _validate_target_graph(graph: Any, plan: ReplayPlan) -> dict[str, Any]:
    """Exact bounded validation using 16 hexadecimal ID-prefix partitions plus nonhex."""
    node_ids: list[str] = []
    edges: list[tuple[str, str, str]] = []
    for prefix in "0123456789abcdef":
        params = {"prefix": prefix}
        node_ids.extend(str(row[0]) for row in _query_rows(graph,
            f"MATCH (n:`{RECOVERY_NODE_LABEL}`) WHERE toLower(n.id) STARTS WITH $prefix RETURN n.id", params))
        edges.extend((str(row[0]), str(row[1]), str(row[2])) for row in _query_rows(graph,
            f"MATCH (a:`{RECOVERY_NODE_LABEL}`)-[r]->(b:`{RECOVERY_NODE_LABEL}`) WHERE toLower(a.id) STARTS WITH $prefix RETURN a.id, b.id, type(r)", params))
    nonhex = {"prefixes": list("0123456789abcdef")}
    node_ids.extend(str(row[0]) for row in _query_rows(graph,
        f"MATCH (n:`{RECOVERY_NODE_LABEL}`) WHERE NOT toLower(substring(n.id, 0, 1)) IN $prefixes RETURN n.id", nonhex))
    edges.extend((str(row[0]), str(row[1]), str(row[2])) for row in _query_rows(graph,
        f"MATCH (a:`{RECOVERY_NODE_LABEL}`)-[r]->(b:`{RECOVERY_NODE_LABEL}`) WHERE NOT toLower(substring(a.id, 0, 1)) IN $prefixes RETURN a.id, b.id, type(r)", nonhex))
    global_nodes, global_edges = _graph_counts(graph)
    actual = {
        "node_count": len(node_ids), "edge_count": len(edges),
        "node_id_hash": _sha256_hex(canonical_json(sorted(node_ids))),
        "edge_id_hash": _sha256_hex(canonical_json(sorted(edges))),
        "global_node_count": global_nodes,
        "global_edge_count": global_edges,
    }
    expected = _expected_validation(plan)
    expected.update(
        global_node_count=expected["node_count"],
        global_edge_count=expected["edge_count"],
    )
    return {"ok": actual == expected, "expected": expected, "actual": actual}


async def _apply_cypher(
    plan: ReplayPlan, graph_name: str, batch_size: int,
    falkor_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Apply real batches directly to target and validate exact resulting entities."""
    graph = _target_graph(graph_name, falkor_factory)
    _assert_empty_target(graph)
    _ensure_recovery_node_index(graph)
    for query, params in iter_node_batches(plan, batch_size):
        _query_rows(graph, query, params)
    for query, params in iter_edge_batches(plan, batch_size):
        _query_rows(graph, query, params)
    validation = _validate_target_graph(graph, plan)
    return {"nodes_written": plan.node_count, "edges_written": plan.edge_count, "validation": validation}


async def _async_main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    _check_apply_guard(args)

    dataset_uuid = _validate_uuid(args.dataset)
    dataset_id = str(dataset_uuid)
    mode = "apply" if args.apply else "dry-run"

    sanitizer = default_sanitizer()

    node_rows, edge_rows = await _read_ledger_rows(dataset_uuid)

    plan = build_replay_plan(node_rows, edge_rows, dataset_id, sanitizer)

    write_counts: dict[str, Any] | None = None
    if args.apply:
        # graph_name is the exact dataset UUID (isolated graph).
        write_counts = await _apply_cypher(plan, dataset_id, args.batch_size)

    validation_ok = not args.apply or bool(write_counts and write_counts["validation"]["ok"])
    report = plan_report(plan, mode=mode, applied=bool(args.apply and validation_ok))
    if write_counts is not None:
        report["writes"] = write_counts
        if not validation_ok:
            report["validation_failure"] = True

    out = canonical_json(report)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(out)
    print(out)
    return 0 if validation_ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    import asyncio

    try:
        return asyncio.run(_async_main(argv))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
