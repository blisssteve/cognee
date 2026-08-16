#!/usr/bin/env python3
"""
Dedup Survey — reads the main_dataset graph via HTTP API and produces a merge plan JSON.

Usage (read-only, safe to run with API live):
  python3 dedup_survey.py                        # default: main_dataset
  python3 dedup_survey.py --dataset-id <uuid>    # any dataset
  python3 dedup_survey.py --dry-run              # also print plan (no write)
  python3 dedup_survey.py --min-copies 3         # only groups with 3+ copies
  python3 dedup_survey.py --output plan.json     # save merge plan to file
"""

import json
import argparse
import collections
import os
import sys
from urllib.request import Request, urlopen

DEFAULT_DATASET_ID = "c56b7913-dc61-5364-8efb-5a0298e47582"
API_BASE = os.environ.get("COGNEE_API_URL", "http://localhost:8000")
API_KEY = os.environ.get("COGNEE_API_KEY", "cognee-admin-key-2026")


def fetch_graph(dataset_id: str) -> dict:
    """Fetch all nodes and edges for a dataset via the HTTP API."""
    url = f"{API_BASE}/api/v1/datasets/{dataset_id}/graph"
    req = Request(url, headers={"X-Api-Key": API_KEY})
    print(f"Fetching graph from: {url}", file=sys.stderr)
    resp = urlopen(req, timeout=300)
    data = json.loads(resp.read().decode())
    print(f"Received {len(data.get('nodes', []))} nodes, {len(data.get('edges', []))} edges", file=sys.stderr)
    return data


def survey(data: dict, min_copies: int = 2):
    """Find duplicate Entity nodes grouped by label (case-insensitive)."""
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])

    # Group Entity nodes by label
    label_groups = collections.defaultdict(list)
    for n in nodes:
        if n.get("type") != "Entity":
            continue
        label = n.get("label", "")
        if not label:
            continue
        label_lower = label.lower().strip()
        label_groups[label_lower].append(n)

    # Build duplicate groups
    dup_groups = []
    for label_lower, nl in label_groups.items():
        if len(nl) < min_copies:
            continue
        # Pick canonical: longest description wins
        canonical = max(nl, key=lambda n: len(n.get("properties", {}).get("description", "") or ""))
        duplicates = [n for n in nl if n["id"] != canonical["id"]]

        # Get edge count from the full edge list for each node
        edge_counts = {}
        for n in nl:
            edge_counts[n["id"]] = sum(
                1 for e in edges
                if e.get("source") == n["id"] or e.get("target") == n["id"]
            )

        desc = canonical.get("properties", {}).get("description", "") or ""
        dup_groups.append({
            "label": canonical["label"],
            "total_copies": len(nl),
            "excess_nodes": len(duplicates),
            "canonical_id": canonical["id"],
            "canonical_description": desc[:200] if desc else "(empty)",
            "canonical_edge_count": edge_counts.get(canonical["id"], 0),
            "duplicate_ids": [n["id"] for n in duplicates],
            "duplicate_edge_counts": sum(edge_counts.get(n["id"], 0) for n in duplicates),
            "duplicate_details": [
                {
                    "id": n["id"],
                    "description": (n.get("properties", {}).get("description", "") or "")[:120],
                    "edges": edge_counts.get(n["id"], 0),
                }
                for n in duplicates[:5]  # cap detail output
            ],
        })

    # Sort by total copies (largest first)
    dup_groups.sort(key=lambda g: -g["total_copies"])

    return {
        "dataset_id": os.environ.get("COGNEE_DATASET_ID", DEFAULT_DATASET_ID),
        "survey_timestamp": __import__("datetime").datetime.utcnow().isoformat() + "Z",
        "total_nodes": len(nodes),
        "total_edges": len(edges),
        "entity_nodes": sum(1 for n in nodes if n.get("type") == "Entity"),
        "duplicate_groups": len(dup_groups),
        "total_duplicate_nodes": sum(g["excess_nodes"] for g in dup_groups),
        "total_excess_nodes": sum(g["excess_nodes"] for g in dup_groups),
        "merge_groups": dup_groups,
    }


def categorize(group: dict) -> str:
    """Categorize a duplicate group for human review."""
    label = group["label"].lower()
    copies = group["total_copies"]
    desc = group["canonical_description"].lower()

    # A: Path/Address/Shell Noise
    path_patterns = [
        "/media/", "/mnt/", "root@", "heartbeat.md", "ps aux |",
        "format ", "xfs", "ntfs", "rsync", ".sh",
        "100.", "192.", "10.", "172.",
    ]
    if any(p in label for p in path_patterns):
        return "A: Path/String Noise (DELETE)"

    # C: Email addresses
    if "@" in label:
        return "C: Email Noise (DELETE)"

    # Massive generic concepts
    if copies >= 15 and label in ("owner", "data", "memory", "session"):
        return "D: Generic Concept (CONSOLIDATE)"

    # B: Real entities
    real_entities = [
        "steve", "hermes", "cognee", "agent-main", "prefect", "openclaw",
        "dokploy", "ezyvet", "omniroute", "n8n", "redis", "honcho",
        "openai", "neo4j", "postgresql", "paperclip", "gemini", "docker",
        "python", "claude code", "bigquery", "telegram", "slack",
        "notion", "obsidian", "gateway", "openrouter", "bullcheck",
        "tailscale", "discord", "antigravity", "opencode", "coolify",
        "ollama", "pgvector", "git",
    ]
    if any(real in label for real in real_entities):
        return "B: Real Entity (MERGE)"

    # D: Generic concepts
    generic_concepts = [
        "knowledge graph", "vector embedding", "cognify", "operations manager",
        "environment variable", "code", "node.js", "command",
    ]
    if any(gc in label for gc in generic_concepts):
        return "D: Generic Concept (CONSOLIDATE)"

    return "B: Real Entity (MERGE)"  # default to merge


def main():
    parser = argparse.ArgumentParser(description="Survey duplicate entities in a Cognee dataset")
    parser.add_argument("--dataset-id", default=DEFAULT_DATASET_ID, help="Dataset UUID")
    parser.add_argument("--min-copies", type=int, default=2, help="Minimum copies to report")
    parser.add_argument("--dry-run", action="store_true", help="Print merge plan to stdout")
    parser.add_argument("--output", help="Save merge plan JSON to file")
    args = parser.parse_args()

    print(f"Surveying dataset: {args.dataset_id}", file=sys.stderr)
    print(f"Min copies threshold: {args.min_copies}", file=sys.stderr)

    data = fetch_graph(args.dataset_id)
    plan = survey(data, min_copies=args.min_copies)

    # Categorize each group
    for g in plan["merge_groups"]:
        g["category"] = categorize(g)

    # Print summary
    print(f"\n{'='*70}", file=sys.stderr)
    print(f"SURVEY RESULTS", file=sys.stderr)
    print(f"{'='*70}", file=sys.stderr)
    print(f"  Dataset:       {plan['dataset_id']}", file=sys.stderr)
    print(f"  Total nodes:   {plan['total_nodes']}", file=sys.stderr)
    print(f"  Total edges:   {plan['total_edges']}", file=sys.stderr)
    print(f"  Entity nodes:  {plan['entity_nodes']}", file=sys.stderr)
    print(f"  Dup groups:    {plan['duplicate_groups']}", file=sys.stderr)
    print(f"  Excess nodes:  {plan['total_excess_nodes']}", file=sys.stderr)
    print(f"  ({plan['total_excess_nodes']/plan['entity_nodes']*100:.1f}% of entities)", file=sys.stderr)
    print(file=sys.stderr)

    # Category breakdown
    cat_counts = collections.Counter(g["category"] for g in plan["merge_groups"])
    print(f"  {'Category':<35} {'Groups':>6}  {'Excess':>6}", file=sys.stderr)
    print(f"  {'-'*35} {'-'*6}  {'-'*6}", file=sys.stderr)
    for cat, count in sorted(cat_counts.items(), key=lambda x: -x[1]):
        excess = sum(g["excess_nodes"] for g in plan["merge_groups"] if g["category"] == cat)
        print(f"  {cat:<35} {count:>6}  {excess:>6}", file=sys.stderr)
    print(file=sys.stderr)

    # Top 30 groups
    print(f"  {'LABEL':<50} {'COPIES':>6}  {'EXCESS':>6}  {'CATEGORY':<35}", file=sys.stderr)
    print(f"  {'-'*50} {'-'*6}  {'-'*6}  {'-'*35}", file=sys.stderr)
    for g in plan["merge_groups"][:30]:
        print(f"  {g['label'][:50]:<50} {g['total_copies']:>6} {g['excess_nodes']:>6}  {g['category'][:35]:<35}", file=sys.stderr)

    # Save or print
    if args.output:
        with open(args.output, "w") as f:
            json.dump(plan, f, indent=2)
        print(f"\nMerge plan saved to: {args.output}", file=sys.stderr)
        print(f"Groups: {plan['duplicate_groups']}, Excess: {plan['total_excess_nodes']}", file=sys.stderr)

    if args.dry_run:
        print(json.dumps(plan, indent=2))

    return plan


if __name__ == "__main__":
    main()