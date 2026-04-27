"""Compare old Neo4j graph stats vs new FalkorDB graph stats."""
from falkordb import FalkorDB


def main():
    db = FalkorDB(host="localhost", port=6379, password="falkordb")
    graphs = db.list()

    print("FalkorDB graphs:")
    total_reltypes = set()
    total_nodes = 0
    total_edges = 0

    for graph_name in graphs:
        g = db.select_graph(graph_name)
        try:
            rel_result = g.query("MATCH ()-[r]->() RETURN type(r) AS t, count(r) AS c ORDER BY c DESC")
            node_result = g.query("MATCH (n) RETURN count(n)")

            reltypes = {row[0] for row in rel_result.result_set}
            total_reltypes.update(reltypes)
            node_count = node_result.result_set[0][0] if node_result.result_set else 0
            edge_count = sum(row[1] for row in rel_result.result_set)
            total_nodes += node_count
            total_edges += edge_count

            print(f"\n  {graph_name}: {node_count} nodes, {edge_count} edges, {len(reltypes)} rel types")
            for row in rel_result.result_set[:10]:
                print(f"    {row[0]}: {row[1]}")
        except Exception as e:
            print(f"  {graph_name}: error - {e}")

    print(f"\n{'='*50}")
    print(f"Total across all graphs:")
    print(f"  Nodes: {total_nodes}")
    print(f"  Edges: {total_edges}")
    print(f"  Distinct relationship types: {len(total_reltypes)}")
    print(f"\nOld Neo4j graph had: 26,325 relationship types (67.8% singletons)")
    print(f"Target: under 100 relationship types total")


if __name__ == "__main__":
    main()
