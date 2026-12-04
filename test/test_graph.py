import io
import json
import os
import re
import shutil
import subprocess
from enum import IntEnum

import pytest
from amaranth import Elaboratable, Signal
from amaranth.lib import data

from transactron import Method, TModule, Transaction, def_method
from transactron.cmd.graph import main as graph_main
from transactron.graph import GraphExportOptions, TransactronGraph, extract_graph
from transactron.lib import condition
from transactron.utils import DependencyContext, DependencyManager


class Register(Elaboratable):
    def __init__(self):
        self.write = Method(i=[("data", 8)])
        self.read = Method(o=[("data", 8)])

    def elaborate(self, platform):
        m = TModule()
        reg = Signal(8)

        @def_method(m, self.write)
        def _(data):
            m.d.sync += reg.eq(data)

        @def_method(m, self.read)
        def _():
            return {"data": reg}

        return m


class Op(IntEnum):
    ADD = 0
    SUB = 1


class Instr(data.Struct):
    op: Op
    imm: data.ArrayLayout(4, 2)  # type: ignore


class Typed(Elaboratable):
    """A method with structured data."""

    def __init__(self):
        self.issue = Method(i=[("instr", Instr), ("tag", 3)], o=[("ok", 1)])

    def elaborate(self, platform):
        m = TModule()

        @def_method(m, self.issue)
        def _(instr, tag):
            return {"ok": instr.op == Op.ADD}

        return m


class Wrapper(Elaboratable):
    """A method calling another method conditionally."""

    def __init__(self):
        self.inner = Register()
        self.push = Method(i=[("data", 8), ("enable", 1)])

    def elaborate(self, platform):
        m = TModule()
        m.submodules.inner = self.inner

        @def_method(m, self.push)
        def _(data, enable):
            with m.If(enable):
                self.inner.write(m, data=data)

        return m


class Top(Elaboratable):
    def __init__(self):
        self.a = Register()
        self.b = Register()
        self.wrapper = Wrapper()
        self.c = Register()
        self.typed = Typed()

    def elaborate(self, platform):
        m = TModule()
        m.submodules.a = self.a
        m.submodules.b = self.b
        m.submodules.wrapper = self.wrapper
        m.submodules += self.c  # anonymous submodule, named by attribute
        m.submodules.typed = self.typed

        with Transaction(name="Copy").body(m):
            self.b.write(m, self.a.read(m))

        with Transaction(name="Push").body(m):
            self.wrapper.push(m, data=1, enable=1)

        # Simultaneous transactions, which get merged by the transaction manager.
        t1 = Transaction(name="T1")
        t2 = Transaction(name="T2")
        with t1.body(m):
            self.a.write(m, data=2)
        with t2.body(m):
            self.c.write(m, data=3)
        t1.simultaneous(t2)

        # `condition` creates simultaneous transactions internally.
        sel = Signal()
        with Transaction(name="Cond").body(m):
            with condition(m) as branch:
                with branch(sel):
                    self.c.read(m)
                with branch(~sel):
                    pass

        # A plain nested transaction, under a condition.
        with Transaction(name="Outer").body(m):
            with m.If(sel):
                with Transaction(name="Inner").body(m):
                    self.b.read(m)

        return m


@pytest.fixture
def tgraph() -> TransactronGraph:
    with DependencyContext(DependencyManager()):
        return extract_graph(Top())


@pytest.fixture
def graph(tgraph: TransactronGraph):
    return tgraph.to_dict()


def node_ids(graph, **filters):
    return {n["id"] for n in graph["nodes"] if all(n[k] == v for k, v in filters.items())}


def test_modules(graph):
    modules = {m["id"]: m for m in graph["modules"]}
    assert set(modules) == {"Top", "Top.a", "Top.b", "Top.c", "Top.wrapper", "Top.wrapper.inner", "Top.typed"}
    assert modules["Top.wrapper.inner"]["parent"] == "Top.wrapper"
    assert modules["Top.c"]["class"] == "Register"
    assert modules["Top.c"]["py_module"] == __name__


def test_original_transactions(graph):
    transactions = {n["name"] for n in graph["nodes"] if n["kind"] == "transaction"}
    assert {"Copy", "Push", "T1", "T2", "Cond"} <= transactions
    # No transactions created by merging simultaneous transactions.
    assert not any("T1" in t and "T2" in t for t in transactions)
    assert all(n["module"] in {m["id"] for m in graph["modules"]} for n in graph["nodes"])


def test_methods(graph):
    assert node_ids(graph, kind="method", module="Top.a") == {"Top.a:write", "Top.a:read"}
    widths = {n["id"]: (n["in_width"], n["out_width"]) for n in graph["nodes"]}
    assert widths["Top.a:write"] == (8, 0)
    assert widths["Top.a:read"] == (0, 8)


def test_calls(graph):
    calls = {(c["caller"], c["callee"]): c for c in graph["calls"]}
    assert ("Top:Copy", "Top.a:read") in calls
    assert ("Top:Copy", "Top.b:write") in calls
    assert ("Top:Push", "Top.wrapper:push") in calls
    # Direct calls only: the transaction does not call the inner method directly.
    assert ("Top:Push", "Top.wrapper.inner:write") not in calls
    assert calls[("Top.wrapper:push", "Top.wrapper.inner:write")]["conditional"]
    assert not calls[("Top:Copy", "Top.a:read")]["conditional"]
    assert ("Top:T1", "Top.a:write") in calls
    assert ("Top:T2", "Top.c:write") in calls


def test_simultaneous(graph):
    simultaneous = {frozenset((r["from"], r["to"])) for r in graph["relations"] if r["kind"] == "simultaneous"}
    assert frozenset(("Top:T1", "Top:T2")) in simultaneous
    # The transactions created by `condition` are related to the transaction using it.
    cond = node_ids(graph, kind="transaction", module="Top") - {
        "Top:Copy",
        "Top:Push",
        "Top:T1",
        "Top:T2",
        "Top:Outer",
        "Top:Inner",
    }
    assert "Top:Cond" in cond
    assert any("Top:Cond" in pair and len(pair & cond) == 2 for pair in simultaneous)


def test_json_serializable(graph):
    assert json.loads(json.dumps(graph)) == graph
    assert graph["format"] == "transactron-graph"
    assert graph["version"] == 1


def test_types(graph):
    types = graph["types"]
    nodes = {n["id"]: n for n in graph["nodes"]}

    def fields(idx):
        t = types[idx]
        assert t["kind"] == "struct"
        return {name: types[ty] for name, _, ty in t["fields"]}

    assert fields(nodes["Top.a:write"]["in_type"]) == {"data": {"kind": "unsigned", "width": 8}}
    assert types[nodes["Top.a:write"]["out_type"]] == {"kind": "struct", "width": 0, "fields": []}

    issue = fields(nodes["Top.typed:issue"]["in_type"])
    assert issue["tag"] == {"kind": "unsigned", "width": 3}
    instr = issue["instr"]
    assert instr["name"] == "Instr"
    assert [f[0] for f in instr["fields"]] == ["op", "imm"]
    op = types[instr["fields"][0][2]]
    assert op["kind"] == "enum" and op["name"] == "Op"
    assert op["members"] == [["ADD", 0], ["SUB", 1]]
    imm = types[instr["fields"][1][2]]
    assert imm["kind"] == "array" and imm["length"] == 2 and types[imm["elem"]]["width"] == 4
    # Shapes are interned.
    assert nodes["Top.a:write"]["in_type"] == nodes["Top.b:write"]["in_type"]


def test_nesting(graph):
    nodes = {n["id"]: n for n in graph["nodes"]}
    branches = {i for i, n in nodes.items() if n.get("parent") == "Top:Cond"}
    assert len(branches) == 2
    assert all(n["kind"] == "transaction" for i, n in nodes.items() if i in branches)
    assert "parent" not in nodes["Top:Cond"] and "parent" not in nodes["Top:T1"]
    assert not any(nodes[b].get("nested_conditional") for b in branches)
    assert nodes["Top:Inner"]["parent"] == "Top:Outer"
    assert nodes["Top:Inner"]["nested_conditional"]

    # Relations created by nesting and `condition` are implicit, the others are not.
    for r in graph["relations"]:
        pair = {r["from"], r["to"]}
        if pair <= branches | {"Top:Cond"} or pair == {"Top:Outer", "Top:Inner"}:
            assert r.get("implicit"), r
        else:
            assert not r.get("implicit"), r
    kinds = {r["kind"] for r in graph["relations"] if r.get("implicit")}
    # The nesting priority is removed by the manager for `condition` (as the transactions are simultaneous).
    assert kinds == {"simultaneous", "independent", "priority"}
    assert any(
        r["kind"] == "priority" and r["from"] == "Top:Outer" and r["to"] == "Top:Inner" for r in graph["relations"]
    )


# ---- Diagram exports ----


def dump(tgraph: TransactronGraph, format, **options) -> str:
    fp = io.StringIO()
    tgraph.dump(fp, format, GraphExportOptions(**options))
    return fp.getvalue()


def ident(node_id: str) -> str:
    return "n_" + re.sub(r"[^A-Za-z0-9_]", "_", node_id)


def dot_edges(text: str) -> set[tuple[str, str]]:
    return set(re.findall(r"^\s*(\w+) -> (\w+)", text, re.MULTILINE))


@pytest.mark.parametrize("format", ["dot", "elk", "mermaid"])
@pytest.mark.parametrize("nesting", ["inside", "separate"])
def test_diagram_contents(tgraph, graph, format, nesting):
    text = dump(tgraph, format, nesting=nesting)
    for node in graph["nodes"]:
        # In the "inside" mode, nodes with nested ones are containers in ELK.
        if not (format == "elk" and nesting == "inside" and node["id"] in ("Top:Cond", "Top:Outer")):
            assert re.search(rf"\b{ident(node['id'])}\b", text), node["id"]
    for module in graph["modules"]:
        assert re.search(rf"(?<![A-Za-z0-9])m_{re.sub(r'[^A-Za-z0-9_]', '_', module['id'])}\b", text), module["id"]


def test_edge_direction(tgraph):
    copy, read, write = ident("Top:Copy"), ident("Top.a:read"), ident("Top.b:write")
    dataflow = dot_edges(dump(tgraph, "dot"))
    assert (read, copy) in dataflow and (copy, write) in dataflow
    call = dot_edges(dump(tgraph, "dot", edge_direction="call"))
    assert (copy, read) in call and (copy, write) in call


def test_nesting_inside(tgraph):
    text = dump(tgraph, "dot")
    cluster = re.search(r"subgraph cluster_g_Top_Outer \{(.*?)\n    \S", text, re.DOTALL)
    assert cluster is not None
    assert ident("Top:Inner") in cluster.group(1)
    # Implicit relations are not drawn.
    assert "darkorange" not in dump(tgraph, "dot", relations=frozenset({"priority"}))


def test_nesting_merged(tgraph):
    text = dump(tgraph, "dot", nesting="merged")
    assert ident("Top:Inner") not in text
    assert re.search(rf"{ident('Top.b:read')} -> {ident('Top:Outer')} \[style=dashed\]", text)


def test_nesting_separate(tgraph):
    outer, inner = ident("Top:Outer"), ident("Top:Inner")
    assert (outer, inner) not in dot_edges(dump(tgraph, "dot", nesting="separate"))
    with_priority = dump(tgraph, "dot", nesting="separate", relations=frozenset({"priority"}))
    assert (outer, inner) in dot_edges(with_priority)


def test_signatures(tgraph):
    assert 'label="issue"' in dump(tgraph, "dot")
    text = dump(tgraph, "dot", signatures=True)
    assert 'label="issue(instr: Instr, tag: unsigned(3)) → {ok: unsigned(1)}"' in text
    assert 'label="read() → {data: unsigned(8)}"' in text
    assert 'label="write(data: unsigned(8))"' in text


# In CI, Graphviz is installed and a missing `dot` should fail the test instead of skipping it.
@pytest.mark.skipif(shutil.which("dot") is None and "CI" not in os.environ, reason="graphviz not installed")
@pytest.mark.parametrize("nesting", ["inside", "merged", "separate"])
def test_dot_valid(tgraph, nesting):
    text = dump(tgraph, "dot", nesting=nesting, relations=frozenset({"simultaneous", "conflict", "priority"}))
    subprocess.run(["dot", "-Tsvg", "-o", "/dev/null"], input=text, text=True, check=True)


def test_cli(tmp_path):
    out = tmp_path / "graph.json"
    graph_main([f"{__name__}:Top", "-o", str(out)])
    data = json.loads(out.read_text())
    assert data["name"] == "Top"
    assert "Top:Copy" in {n["id"] for n in data["nodes"]}

    out = tmp_path / "graph.dot"
    graph_main([f"{__name__}:Top", "-o", str(out), "--relations", "conflict,priority", "--nesting", "merged"])
    assert out.read_text().startswith('digraph "Top"')
