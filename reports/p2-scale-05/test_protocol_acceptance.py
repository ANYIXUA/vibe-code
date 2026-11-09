"""The original MIG task explicitly permits descriptive text outside each partition key."""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "p2-scale-04"))
from run_online import development_rules
from protocol import V4, TOOLS, ProtocolFixture, load_catalog


def test_migration_partition_status_aliases_return_same_partition_evidence():
    cases = {case.id: case for case in load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases}
    rules = development_rules()
    case = cases["dev-s01-010"]
    for partition, ref in (("EAST", "loop-s01-010-2"), ("WEST", "loop-s01-010-3")):
        fixture = ProtocolFixture(case, rules[case.id])
        assert fixture("search_knowledge_base", {"query": "MIG-STATUS-INDEX"}).status == "success"
        key = f"MIG-PART-{partition}"
        assert fixture("search_knowledge_base", {"query": key + " status foreign"}).status == "failed"
        result = fixture("search_knowledge_base", {"query": key + " status"})
        assert result.status == "success"
        assert ref in result.result["evidence_refs"]
        assert fixture("search_knowledge_base", {"query": key + " status"}).status == "failed"
