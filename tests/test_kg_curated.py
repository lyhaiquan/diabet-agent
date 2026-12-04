"""Phần tra cứu của đồ thị: thuốc, biến chứng, khuyến nghị, gen, nguồn (kb/graph/curated.json)."""
import json
import re

import pytest

from diacare.context import KG_TOKEN_BUDGET, estimate_tokens
from diacare.kg import (DEFAULT_CURATED, DEFAULT_KB, NODE_CYPHER, SKIP_RELS, TARGET, GraphAgent, MemoryKG,
                        Neo4jKG, curated_lines, describe_entity, format_kg, link_entities, load_default_graph,
                        node_facts, structure, to_cypher)
from diacare.rules import is_unsafe_advice

CUR = json.loads(DEFAULT_CURATED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def g():
    return load_default_graph(web=False)


def _nz(s):
    s = re.sub(r"\s+", " ", s)
    return re.sub(r"\s+([.,;:!?)])", r"\1", s)


def test_every_edge_has_a_source_and_kb_quotes_are_verbatim():
    kb = {}
    for e in CUR["edges"]:
        assert e["source"] in CUR["sources"] or e["source"].endswith(".txt") or e["source"] == "project"
        if e["source"] != "project":
            assert e.get("quote"), e
        if e["source"].endswith(".txt"):   # tài liệu kb/ có sẵn trong repo: kiểm lại không cần mạng
            text = kb.setdefault(e["source"], _nz((DEFAULT_KB / e["source"]).read_text(encoding="utf-8")))
            assert e["quote"] in text, e["quote"]


def test_curated_nodes_and_edges_all_land_in_graph(g):
    s = structure(g)
    for label in ("Drug", "Complication", "AdverseEffect", "Recommendation", "Gene", "Source", "FoodCategory"):
        assert s["by_label"].get(label, 0) > 0, label
    cur_edges = [k for _, _, k in g.edges(keys=True) if str(k).startswith("cur:")]
    assert len(cur_edges) == len(CUR["edges"])           # không có cạnh nào rơi vì thiếu đầu mút
    assert s["nodes"] >= 250 and s["edges"] >= 900
    # cạnh cũ không đổi: claims_risk vẫn khớp số khẳng định trích từ kb/, FACTOR_CYPHER vẫn đọc được
    assert s["by_relation"]["claims_risk"] == 28 and s["by_relation"]["associated_with"] == 9


def test_provenance_every_knowledge_node_points_to_a_source(g):
    for nid, d in g.nodes(data=True):
        if d["label"] in ("Drug", "Complication", "Recommendation", "Gene", "Food", "RiskFactor", "LabTest", "Symptom"):
            assert any(e[2]["rel"] == "from_source" for e in g.out_edges(nid, data=True)), nid
    assert g.nodes["src:fda_metformin"]["url"].startswith("https://dailymed.nlm.nih.gov/")


def test_genes_are_nodes_shared_with_t2d(g):
    obesity_genes = [v for _, v, d in g.out_edges("OBESITY", data=True) if d["rel"] == "has_gene"]
    assert len(obesity_genes) == 27 and "gene:LEPR" in obesity_genes
    assert any(v == TARGET for _, v, d in g.out_edges("gene:LEPR", data=True) if d["rel"] == "linked_to")


def test_link_entities_respects_diacritics():
    assert "COMP_EYE" in link_entities("Tôi bị mờ mắt")
    assert "COMP_EYE" not in link_entities("Tôi bị mất ngủ")          # "mất" không phải "mắt"
    assert link_entities("toi bi te chan") == ["COMP_NEUROPATHY"]     # gõ không dấu vẫn nối được
    assert "METFORMIN" in link_entities("uống Metformin có sao không")
    assert link_entities("tôi hút thuốc lá") == []


def test_drug_line_is_reference_only_and_passes_rules(g):
    agent = GraphAgent(MemoryKG(g))
    kg = agent.lookup("Tôi đang uống metformin, bị suy thận thì sao?")
    assert kg["entities"][:2] == ["METFORMIN", "COMP_KIDNEY"]
    drug = kg["lines"][0]
    assert "do bác sĩ quyết định" in drug and "eGFR dưới 30" in drug and "nhãn thuốc FDA" in drug
    assert not any(is_unsafe_advice(line) for line in kg["lines"])
    # khối [kg] cắt theo ngân sách vẫn giữ trọn dòng thuốc
    assert estimate_tokens(format_kg({**kg, "lines": kg["lines"][:1]})) <= KG_TOKEN_BUDGET


def test_complication_line_lists_screening_recs_and_drugs(g):
    line = describe_entity(node_facts(g, "COMP_KIDNEY"))
    assert "biến chứng của đái tháo đường" in line and "Albumin niệu" in line
    assert "Tăng huyết áp" in line                                    # yếu tố làm nặng (worsens)
    assert "ACE/ARB" in line or "SGLT2" in line


def test_generic_and_advice_questions(g):
    kg = MemoryKG(g)
    lines, _ = curated_lines(kg, "biến chứng của tiểu đường là gì")
    assert lines and "Bệnh thận do đái tháo đường" in lines[0]
    lines, used = curated_lines(kg, "tôi béo phì thì nên làm gì")
    assert used == ["OBESITY"] and "Khuyến nghị cho thừa cân" in lines[0]
    lines, _ = curated_lines(kg, "thuốc tiểu đường có những loại nào")
    assert "Metformin" in lines[0] and "do bác sĩ" in lines[0]
    assert curated_lines(kg, "tôi hút thuốc lá")[0] == []             # thuốc lá không phải thuốc điều trị


class _Rec(dict):
    def __getitem__(self, k):
        return dict.get(self, k)


class _Session:
    def __init__(self, row):
        self.row, self.calls = row, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **params):
        self.calls.append((q, params))
        return self

    def single(self):
        return self.row


def test_neo4j_node_facts_uses_parameters_and_matches_memory(g):
    mem = node_facts(g, "METFORMIN")
    outs = [e for e in mem["edges"] if e["dir"] == "out"]
    ins = [e for e in mem["edges"] if e["dir"] == "in"]
    sess = _Session(_Rec(name=mem["name"], label="Drug", outs=outs, ins=ins))
    kg = Neo4jKG.__new__(Neo4jKG)
    kg.driver = type("D", (), {"session": lambda self: sess})()
    neo = kg.node_facts("METFORMIN")
    assert describe_entity(neo) == describe_entity(mem)
    q, params = sess.calls[0]
    assert q == NODE_CYPHER and params == {"id": "METFORMIN", "skip": sorted(SKIP_RELS)}
    assert "$id" in NODE_CYPHER and "METFORMIN" not in NODE_CYPHER


def test_cypher_export_contains_new_labels(g):
    script = to_cypher(g)
    for frag in ("MERGE (n:Entity:Drug {id: 'METFORMIN'})", ":contraindicated_in", ":from_source",
                 "MERGE (n:Entity:Gene {id: 'gene:LEPR'})", "MERGE (n:Entity:Recommendation"):
        assert frag in script, frag
