import asyncio
import logging
from uuid import UUID

import cognee
from typing import Any, Dict, List, Optional, Set

import json
from pydantic import BaseModel
from sqlalchemy import bindparam, text
from cognee.infrastructure.databases.graph import get_graph_engine
from cognee.infrastructure.databases.relational import get_relational_engine
from cognee.infrastructure.engine.models.DataPoint import DataPoint
from cognee.infrastructure.llm.LLMGateway import LLMGateway
from cognee.modules.pipelines.tasks.task import Task
from cognee.modules.engine.models.Entity import Entity
from cognee.tasks.storage import add_data_points
from cognee.infrastructure.llm.prompts import render_prompt
from cognee.modules.engine.models import EntityType

prompt_name = "consolidate_entity_details.txt"


class NodeDescription(BaseModel):
    description: str


# region get_entities_with_neighborhood helper functions
async def get_indexed_entity_nodes_by_name(
    graph_engine,
    node_name_values: List[str],
    limit: Optional[int] = None,
) -> List[tuple[str, Dict[str, Any]]]:
    """Resolve entity node names through the Entity_name vector payload table.

    Ladybug name scans over the Node table are expensive on the canonical graph.
    The PGVector Entity_name table is PostgreSQL-backed and keyed by the same
    datapoint/node UUIDs, so use it as the narrow name-to-id lookup, then fetch
    the graph nodes by primary-key id.
    """
    if not node_name_values:
        return []

    max_rows = limit if limit is not None and limit > 0 else 100
    relational_engine = get_relational_engine()
    statement = text(
        'SELECT id FROM "Entity_name" '
        "WHERE lower(payload::jsonb ->> 'text') IN :node_names "
        "LIMIT :limit"
    ).bindparams(bindparam("node_names", expanding=True))

    async with relational_engine.get_async_session() as session:
        result = await session.execute(
            statement,
            {
                "node_names": tuple({name.lower() for name in node_name_values}),
                "limit": max_rows,
            },
        )
        node_ids = [str(row[0]) for row in result.fetchall()]

    if not node_ids:
        return []

    if graph_engine is None:
        graph_engine = await get_graph_engine()
    nodes = await graph_engine.get_nodes(node_ids)
    return [(str(node["id"]), node) for node in nodes if node.get("type") == "Entity"]


async def get_all_entity_nodes(
    graph_engine,
    limit: Optional[int] = None,
    node_names: Optional[List[str]] = None,
):
    """Retrieve Entity nodes, optionally bounded and filtered by node name.

    ``node_names`` uses exact matching with common case variants so API callers can
    target a small area of the graph with payloads such as
    ``{"nodeName":["steve"],"limit":100}`` instead of scanning every entity.
    """
    raw_node_names = [str(name).strip() for name in (node_names or []) if name and str(name).strip()]
    node_name_values = sorted(
        {
            variant
            for name in raw_node_names
            for variant in {name, name.lower(), name.title(), name.upper()}
        }
    )

    if node_name_values:
        return await get_indexed_entity_nodes_by_name(
            graph_engine,
            node_name_values=node_name_values,
            limit=limit,
        )

    if graph_engine is None:
        graph_engine = await get_graph_engine()

    if limit is not None and limit > 0:
        nodes_query = """
        MATCH (n:Node)
        WHERE n.type IN $types
        RETURN n.id, {
            id: n.id,
            name: n.name,
            type: n.type,
            properties: n.properties
        }
        LIMIT $limit
        """
        raw_nodes = await graph_engine.query(nodes_query, {"types": ["Entity"], "limit": limit})
        formatted_nodes = []
        for n in raw_nodes:
            if not n or not n[0]:
                continue
            node_id = str(n[0])
            props = n[1]
            if props.get("properties"):
                try:
                    additional_props = json.loads(props["properties"])
                    props.update(additional_props)
                    del props["properties"]
                except json.JSONDecodeError:
                    logging.warning("Failed to parse properties JSON for node %s", node_id)
            formatted_nodes.append((node_id, props))
        return formatted_nodes

    nodes, _ = await graph_engine.get_filtered_graph_data([{"type": ["Entity"]}])
    return nodes


async def get_entity_neighborhood(
    node_id: str, props: Dict[str, Any], graph_engine
) -> Dict[str, Any]:
    """Fetch and format data for a single entity node."""
    edges, neighbors = await asyncio.gather(
        graph_engine.get_edges(node_id),
        graph_engine.get_neighbors(node_id),
    )

    entity_type, filtered_neighbors = format_neighbors(neighbors)
    return {
        "properties": get_entity_properties(props),
        "edges": format_edges(edges),
        "neighbors": filtered_neighbors,
        "entity_type": entity_type,
    }


def get_entity_properties(
    props: Dict[str, Any], properties: Optional[Set[str]] = None
) -> Dict[str, Any]:
    """Keep only relevant entity properties."""
    if properties is None:
        properties = {"id", "description", "name"}
    return {k: v for k, v in props.items() if k in properties}


def format_edges(edges: List[Any]) -> Dict[str, str]:
    """Map target node IDs to relationship names.

    Handles multiple graph adapter edge tuple formats:
    - Neo4j / Neptune: (source_id, target_id, {"relationship_name": name})
    - Ladybug:         (source_node_dict, relationship_name_str, target_node_dict)
    - EdgeData:        (source_id, target_id, relationship_name, properties)
    """
    result = {}
    for edge in edges:
        if not isinstance(edge, (list, tuple)) or len(edge) < 3:
            continue

        if isinstance(edge[2], dict) and "relationship_name" in edge[2]:
            # Neo4j / Neptune format
            target_id = edge[1]
            rel_name = edge[2]["relationship_name"]
        elif len(edge) >= 4 and isinstance(edge[1], str) and isinstance(edge[2], str):
            # EdgeData: (source_id, target_id, relationship_name, properties)
            target_id = edge[1]
            rel_name = edge[2]
        elif isinstance(edge[1], str) and isinstance(edge[2], dict):
            # Ladybug format: (source_dict, rel_name_str, target_dict)
            target_id = edge[2].get("id", str(edge[2]))
            rel_name = edge[1]
        else:
            # Fallback: best-effort extraction
            target_id = (
                edge[2].get("id", str(edge[2])) if isinstance(edge[2], dict) else str(edge[1])
            )
            rel_name = edge[1] if isinstance(edge[1], str) else str(edge[2])
        result[str(target_id)] = str(rel_name)
    return result


def format_neighbors(
    neighbors: List[Dict[str, Any]], node_fields: Optional[Set[str]] = None
) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Filter neighbor fields and exclude those with only an ID, returning EntityType separately."""
    if node_fields is None:
        node_fields = {"id", "name", "description", "text", "type"}

    entity_type = None
    filtered_neighbors: List[Dict[str, Any]] = []
    for neighbor in neighbors:
        if neighbor.get("type") == "EntityType":
            entity_type = neighbor
        filtered_neighbor = {k: v for k, v in neighbor.items() if k in node_fields}
        if len(filtered_neighbor) > 1:
            filtered_neighbors.append(filtered_neighbor)
    return entity_type, filtered_neighbors


# endregion


async def get_entities_with_neighborhood(args) -> List[Dict[str, Any]]:
    """Iterate through Entity nodes and fetch their edges and neighbor nodes.

    When called through the HTTP improve API, ``args`` may be a JSON string or
    dict containing ``limit``. This makes API-triggered smoke runs bounded while
    preserving the Python pipeline's default all-entity behavior.
    """
    limit = None
    node_names = None
    if isinstance(args, list) and len(args) == 1 and isinstance(args[0], (str, dict)):
        args = args[0]

    if isinstance(args, str):
        try:
            parsed_args = json.loads(args)
        except json.JSONDecodeError:
            parsed_args = {}
    elif isinstance(args, dict):
        parsed_args = args
    else:
        parsed_args = {}

    if parsed_args.get("limit") is not None:
        limit = int(parsed_args["limit"])

    raw_node_names = parsed_args.get("nodeName", parsed_args.get("node_name"))
    if isinstance(raw_node_names, str):
        node_names = [raw_node_names]
    elif isinstance(raw_node_names, list):
        node_names = raw_node_names

    graph_engine = None
    if node_names:
        entity_nodes = await get_all_entity_nodes(None, limit=limit, node_names=node_names)
    else:
        graph_engine = await get_graph_engine()
        entity_nodes = await get_all_entity_nodes(graph_engine, limit=limit, node_names=node_names)

    if not entity_nodes:
        return []
    if graph_engine is None:
        graph_engine = await get_graph_engine()

    get_entity_neighborhood_tasks = (
        get_entity_neighborhood(node_id, props, graph_engine) for node_id, props in entity_nodes
    )

    return await asyncio.gather(*get_entity_neighborhood_tasks)


# region consolidate_entity_descriptions helper functions
def load_metadata_to_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return {"index_fields": ["name"]}
    if value is None:
        return {"index_fields": ["name"]}
    return value


def build_node_neighborhood_prompt(node):
    props = node["properties"]

    text = (
        "This node's description is the following: "
        + props["name"]
        + " - "
        + props["description"]
        + ". It is connected to it's neighbors in the following way:"
    )
    for neighbor in node["neighbors"]:
        edge_label = node.get("edges", {}).get(neighbor.get("id"), "related to")
        neighbor_name = neighbor.get("name", "")
        neighbor_desc = neighbor.get("description", "")
        if neighbor_desc:
            text += f"\n- {edge_label}: {neighbor_name} - {neighbor_desc}"
        else:
            text += f"\n- {edge_label} - {neighbor.get('text', '')}"

    return text


async def query_LLM(text_input, system_prompt):
    return await LLMGateway.acreate_structured_output(
        text_input=text_input,
        system_prompt=system_prompt,  # no format()
        response_model=NodeDescription,
    )


def build_entity_type(entity_type_node):
    entity_type_id, entity_type_props = entity_type_node["id"], entity_type_node
    entity_type_props = {
        **entity_type_props,
        "id": entity_type_id,
        "metadata": load_metadata_to_dict(entity_type_props.get("metadata")),
    }
    entity_type = EntityType(**entity_type_props)
    return entity_type


def build_entity(id, name, entity_type, description):
    return Entity(
        id=UUID(id),
        name=name,
        is_a=entity_type,
        description=description,
    )


async def generate_consolidated_entity(node, system_prompt) -> Entity:
    props = node["properties"]
    text = build_node_neighborhood_prompt(node)
    result = await query_LLM(text, system_prompt)
    entity_type = build_entity_type(node["entity_type"])
    entity = build_entity(props["id"], props["name"], entity_type, result.description)
    return entity


# endregion


async def generate_consolidated_entities(nodes) -> List[DataPoint]:
    system_prompt = render_prompt(prompt_name, {})

    consolidate_entity_descriptions_tasks = (
        generate_consolidated_entity(node, system_prompt) for node in nodes
    )

    return await asyncio.gather(*consolidate_entity_descriptions_tasks)


async def consolidate_entity_descriptions_pipeline():
    extraction_tasks = [Task(get_entities_with_neighborhood)]

    enrichment_tasks = [
        Task(generate_consolidated_entities),
        Task(add_data_points),
    ]

    await cognee.memify(
        extraction_tasks=extraction_tasks,
        enrichment_tasks=enrichment_tasks,
        data=[{}],  # A placeholder to prevent fetching the entire graph
    )
