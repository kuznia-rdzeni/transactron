"""Extraction of transaction/method graphs from Transactron designs.

The graph is built from the *original* transactions and methods, as defined
by the user, i.e. before the `TransactionManager` performs any
transformations (like merging simultaneous transactions). It contains:

* the module hierarchy (modules which define no transactions or methods,
  directly or in submodules, are pruned),
* transactions and methods, assigned to the modules which define them,
* direct call edges (transaction -> method, method -> method),
* scheduling relations: simultaneity, conflicts and priorities,
* nesting of transactions/methods (e.g. the transactions created by
  `condition` are nested in the transaction or method using it),
* data layouts of the arguments and results.

The graph can be exported as JSON (readable by the interactive
transactron-sprotty viewer), or as Graphviz (dot), ELK text and Mermaid
diagrams.
"""

from __future__ import annotations

import enum
import json
import os
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import IO, Any, ClassVar, Literal, NotRequired, TypedDict, cast

from amaranth import Elaboratable, Fragment, Shape, ShapeCastable
from amaranth.lib import data
from amaranth_types import HasElaborate

from transactron.core import Method, Transaction, TransactronContextElaboratable
from transactron.core.body import Body
from transactron.core.keys import DefinedMethodsKey, TransactionsKey
from transactron.core.transaction_base import Priority
from transactron.tracing import TracingFragment
from transactron.utils import DependencyContext, DependencyManager

__all__ = [
    "GRAPH_FORMAT_VERSION",
    "GraphExportOptions",
    "GraphFormat",
    "JsonArrayType",
    "JsonCall",
    "JsonEnumType",
    "JsonFieldsType",
    "JsonGraph",
    "JsonModule",
    "JsonNode",
    "JsonOtherType",
    "JsonRelation",
    "JsonScalarType",
    "JsonType",
    "RelationKind",
    "TransactronGraph",
    "extract_graph",
]

GRAPH_FORMAT_VERSION = 1

type GraphFormat = Literal["json", "dot", "elk", "mermaid"]
type RelationKind = Literal["simultaneous", "independent", "conflict", "priority"]

# The JSON format, as read by the viewer (`src/data.ts` in transactron-sprotty).

JsonModule = TypedDict(
    "JsonModule",
    {
        "id": str,
        "name": str,
        "class": str,
        "py_module": NotRequired[str],
        "parent": str | None,
    },
)
"""A module of the design. `py_module` is the Python module defining its class."""


class JsonNode(TypedDict):
    """A transaction or method."""

    id: str
    kind: Literal["transaction", "method"]
    name: str
    module: str
    src_loc: tuple[str, int]
    in_width: int
    out_width: int
    in_type: int
    """Index into `JsonGraph` ``types``."""
    out_type: int
    """Index into `JsonGraph` ``types``."""
    parent: NotRequired[str]
    """The transaction/method in whose body this one is defined (e.g. by `condition`)."""
    nested_conditional: NotRequired[bool]
    """Defined under a condition (``m.If`` etc.) inside the parent."""
    flags: NotRequired[list[str]]


class JsonCall(TypedDict):
    caller: str
    callee: str
    count: int
    conditional: bool


JsonRelation = TypedDict(
    "JsonRelation",
    {
        "kind": RelationKind,
        "from": str,
        "to": str,
        "ordered": NotRequired[bool],
        "ready_dependent": NotRequired[bool],
        "implicit": NotRequired[bool],
    },
)
"""A scheduling relation. `implicit` relations are implied by nesting (e.g. created by `condition`)."""


class JsonScalarType(TypedDict):
    kind: Literal["unsigned", "signed"]
    width: int


class JsonFieldsType(TypedDict):
    kind: Literal["struct", "union", "flexible"]
    width: int
    name: NotRequired[str]
    """Name of a `data.Struct`/`data.Union` subclass; absent for anonymous layouts."""
    fields: list[tuple[str, int, int]]
    """Name, bit offset and type index of each field."""


class JsonArrayType(TypedDict):
    kind: Literal["array"]
    width: int
    name: NotRequired[str]
    length: int
    elem: int


class JsonEnumType(TypedDict):
    kind: Literal["enum"]
    width: int
    signed: bool
    name: str
    members: list[tuple[str, int | str]]


class JsonOtherType(TypedDict):
    """A shape-castable not described in detail."""

    kind: Literal["other"]
    width: int
    signed: bool
    name: str


type JsonType = JsonScalarType | JsonFieldsType | JsonArrayType | JsonEnumType | JsonOtherType
"""Description of an Amaranth shape. Shapes refer to other shapes by index."""


class JsonGraph(TypedDict):
    format: str
    version: int
    name: str
    modules: list[JsonModule]
    nodes: list[JsonNode]
    calls: list[JsonCall]
    relations: list[JsonRelation]
    types: list[JsonType]


def _unwrap(obj: Any) -> Any:
    """Follow the tracing chain back to the user-defined elaboratable."""
    while hasattr(obj, "_tracing_original"):
        obj = obj._tracing_original
    return obj


def _elaboration_chain(obj: Any) -> Iterator[Any]:
    """Yield the elaboratable and everything it elaborated into
    (e.g. user class -> TModule -> Module -> Fragment).
    """
    seen = set[int]()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))
        yield obj
        obj = getattr(obj, "_elaborated", None)


@dataclass
class _Module:
    id: str
    name: str
    cls: str
    parent: _Module | None
    obj: Any
    children: list[_Module] = field(default_factory=list)
    bodies: list[Body] = field(default_factory=list)

    def nonempty(self) -> bool:
        return bool(self.bodies) or any(c.nonempty() for c in self.children)


class _HierarchyBuilder:
    """Reconstructs the module hierarchy from a traced elaboration."""

    def __init__(self):
        self.by_obj: dict[int, _Module] = {}
        self.used_ids: set[str] = set()

    def _make_id(self, parent: _Module | None, name: str) -> str:
        base = name if parent is None else f"{parent.id}.{name}"
        ident = base
        n = 1
        while ident in self.used_ids:
            ident = f"{base}#{n}"
            n += 1
        self.used_ids.add(ident)
        return ident

    def build(self, root: Any, name: str) -> _Module:
        """Build the hierarchy.

        The real submodule hierarchy (``m.submodules``) is traversed first,
        breadth-first. Only then elaboratables which are reachable only
        through public attributes are added, so that an elaboratable
        referenced from many places is placed where it is instantiated.
        """
        root_module = self._new_module(root, name, None)
        assert root_module is not None
        modules = [root_module]

        queue = [root_module]
        while queue:
            module = queue.pop(0)
            attr_names = self._attribute_names(module)
            for elem in self._chain(module):
                if not isinstance(elem, TracingFragment):
                    continue
                for sub, sub_name, *_ in elem.subfragments:
                    sub = _unwrap(sub)
                    if not isinstance(sub_name, str):
                        sub_name = attr_names.get(id(sub), type(sub).__name__)
                    child = self._new_module(sub, sub_name, module)
                    if child is not None:
                        queue.append(child)
                        modules.append(child)

        queue = list(modules)
        while queue:
            module = queue.pop(0)
            for elem in self._chain(module):
                if isinstance(elem, Fragment):
                    continue
                for sub, sub_name in self._public_elaboratables(elem):
                    child = self._new_module(sub, sub_name, module)
                    if child is not None:
                        queue.append(child)

        return root_module

    def _new_module(self, obj: Any, name: str, parent: _Module | None) -> _Module | None:
        obj = _unwrap(obj)
        if id(obj) in self.by_obj:
            return None
        module = _Module(id=self._make_id(parent, name), name=name, cls=type(obj).__name__, parent=parent, obj=obj)
        if parent is not None:
            parent.children.append(module)
        # Register the whole elaboration chain, so that e.g. a TModule's `main_module`
        # is not mistaken for a separate submodule.
        for elem in _elaboration_chain(obj):
            self.by_obj.setdefault(id(elem), module)
        return module

    @staticmethod
    def _chain(module: _Module) -> list[Any]:
        return list(_elaboration_chain(module.obj))

    def _attribute_names(self, module: _Module) -> dict[int, str]:
        names: dict[int, str] = {}
        for elem in self._chain(module):
            if isinstance(elem, Fragment):
                continue
            for sub, sub_name in self._public_elaboratables(elem):
                names.setdefault(id(_unwrap(sub)), sub_name)
        return names

    @classmethod
    def _public_elaboratables(cls, obj: Any) -> Iterator[tuple[Any, str]]:
        try:
            attrs = list(vars(obj).items())
        except TypeError:
            return
        for attr, value in attrs:
            if not attr.startswith("_"):
                yield from cls._elaboratables_in(attr, value)

    @staticmethod
    def _elaboratables_in(attr: str, value: Any) -> Iterator[tuple[Any, str]]:
        if isinstance(value, Elaboratable):
            yield value, attr
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                if isinstance(v, Elaboratable):
                    yield v, f"{attr}[{i}]"
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, Elaboratable):
                    yield v, f"{attr}[{k!r}]"


class _TypeTable:
    """Interned descriptions of Amaranth shapes.

    Each distinct shape is stored once, in `entries`; shapes refer to each
    other (and nodes refer to them) by index into this list.
    """

    def __init__(self):
        self.entries: list[JsonType] = []
        self._index: dict[tuple[type, Any], int] = {}

    def add(self, shape: Any) -> int:
        """Index of the description of `shape`, which is added if needed."""
        if not isinstance(shape, (ShapeCastable, type)):
            shape = Shape.cast(shape)
        # Layouts with the same fields are equal, even if one is a struct and the other a union.
        key = (type(shape), shape)
        try:
            idx = self._index.get(key)
        except TypeError:  # an unhashable shape-castable
            return self._append(self._describe(shape))
        if idx is None:
            idx = self._index[key] = self._append(self._describe(shape))
        return idx

    def _append(self, entry: JsonType) -> int:
        self.entries.append(entry)
        return len(self.entries) - 1

    def _describe(self, shape: Any) -> JsonType:
        name: str | None = None
        # Struct/Union classes (`class Foo(data.Struct)`) are named layouts.
        if isinstance(shape, type) and issubclass(shape, data.View):
            name = shape.__qualname__
            shape = data.Layout.cast(cast(Any, shape))

        if isinstance(shape, data.Layout):
            entry: JsonArrayType | JsonFieldsType
            if isinstance(shape, data.ArrayLayout):
                elem = self.add(shape.elem_shape)
                entry = JsonArrayType(kind="array", width=shape.size, length=shape.length, elem=elem)
            else:
                kind: Literal["struct", "union", "flexible"]
                if isinstance(shape, data.StructLayout):
                    kind = "struct"
                elif isinstance(shape, data.UnionLayout):
                    kind = "union"
                else:
                    kind = "flexible"
                fields = [(str(fname), f.offset, self.add(f.shape)) for fname, f in shape]
                if kind == "struct":
                    fields.sort(key=lambda f: f[1])
                entry = JsonFieldsType(kind=kind, width=shape.size, fields=fields)
            if name is not None:
                entry["name"] = name
            return entry

        cast_shape = Shape.cast(shape)
        if isinstance(shape, type) and issubclass(shape, enum.Enum):
            return JsonEnumType(
                kind="enum",
                width=cast_shape.width,
                signed=cast_shape.signed,
                name=shape.__qualname__,
                members=[(m.name, _enum_value(m)) for m in shape],
            )
        if isinstance(shape, ShapeCastable):
            return JsonOtherType(
                kind="other", width=cast_shape.width, signed=cast_shape.signed, name=type(shape).__qualname__
            )
        return JsonScalarType(kind="signed" if cast_shape.signed else "unsigned", width=cast_shape.width)


def _enum_value(member: enum.Enum) -> int | str:
    try:
        return int(member.value)
    except (TypeError, ValueError):
        return repr(member.value)


@dataclass(frozen=True)
class GraphExportOptions:
    """Options of the diagram exports (dot, ELK, Mermaid).

    The defaults are the same as in the interactive viewer.
    """

    edge_direction: Literal["dataflow", "call"] = "dataflow"
    """Direction of call edges. In the ``dataflow`` mode, an edge points
    in the direction in which data flows: from the caller to the callee
    if the method has arguments, from the callee to the caller if it
    returns data, both ways if it does both, and nowhere if it transfers
    no data. In the ``call`` mode, edges point from the caller to the callee."""

    nesting: Literal["inside", "merged", "separate"] = "inside"
    """Display of transactions and methods defined inside other ones
    (e.g. the branches of `condition`): drawn inside their parent,
    merged into the outermost one (their calls become conditional),
    or as separate nodes. Except in the ``separate`` mode, the relations
    implied by nesting are not drawn."""

    relations: frozenset[RelationKind] = frozenset({"simultaneous"})
    """Kinds of scheduling relations to draw."""

    signatures: bool = False
    """Label methods with their signatures, e.g. ``read() → {data: unsigned(8)}``."""


class TransactronGraph:
    """Transaction/method graph of an elaborated Transactron design.

    Use `extract_graph` to construct it. The graph can be serialized
    with `to_dict`, `to_json`, `write_json` or `dump`.
    """

    def __init__(self, name: str, root: _Module, bodies: Iterable[Body], transactions: set[int]):
        self.name = name
        self.root = root
        self.bodies = list(bodies)
        self._transactions = transactions
        self._body_ids: dict[int, str] = {}
        self._assign_ids()

    def _modules(self, module: _Module | None = None) -> Iterator[_Module]:
        module = module or self.root
        yield module
        for child in module.children:
            if child.nonempty():
                yield from self._modules(child)

    def _assign_ids(self):
        for module in self._modules():
            counts: defaultdict[str, int] = defaultdict(int)
            for body in sorted(module.bodies, key=lambda b: b.def_order):
                n = counts[body.name]
                counts[body.name] += 1
                suffix = f"#{n}" if n else ""
                self._body_ids[id(body)] = f"{module.id}:{body.name}{suffix}"

    def body_id(self, body: Body) -> str:
        return self._body_ids[id(body)]

    def is_transaction(self, body: Body) -> bool:
        return id(body) in self._transactions

    def _parent(self, body: Body) -> Body | None:
        if body.parent is not None and id(body.parent) in self._body_ids:
            return body.parent

    def to_dict(self) -> JsonGraph:
        """Serialize the graph to a JSON-compatible dictionary."""
        modules: list[JsonModule] = [
            {
                "id": m.id,
                "name": m.name,
                "class": m.cls,
                "py_module": type(m.obj).__module__ if m.obj is not None else "",
                "parent": m.parent.id if m.parent is not None else None,
            }
            for m in self._modules()
        ]

        types = _TypeTable()
        nodes: list[JsonNode] = []
        module_of: dict[int, str] = {}
        for module in self._modules():
            for body in module.bodies:
                module_of[id(body)] = module.id

        for body in sorted(self.bodies, key=lambda b: b.def_order):
            src_file, src_line = body.src_loc
            node: JsonNode = {
                "id": self.body_id(body),
                "kind": "transaction" if self.is_transaction(body) else "method",
                "name": body.name,
                "module": module_of[id(body)],
                "src_loc": (_relpath(src_file), src_line),
                "in_width": len(body.data_in.as_value()),
                "out_width": len(body.data_out.as_value()),
                "in_type": types.add(body.data_in.shape()),
                "out_type": types.add(body.data_out.shape()),
            }
            parent = self._parent(body)
            if parent is not None:
                node["parent"] = self.body_id(parent)
                if len(body.ctrl_path.path) > len(parent.ctrl_path.path) + 1:
                    node["nested_conditional"] = True
            flags = [f for f in ("nonexclusive", "single_caller") if getattr(body, f, False)]
            if getattr(body, "validate_arguments", None) is not None:
                flags.append("validate_arguments")
            if flags:
                node["flags"] = flags
            nodes.append(node)

        calls: list[JsonCall] = []
        for body in self.bodies:
            conditional = body.conditional_calls
            for method_obj, call_list in body.method_calls.items():
                callee = method_obj._body
                calls.append(
                    {
                        "caller": self.body_id(body),
                        "callee": self.body_id(callee),
                        "count": len(call_list),
                        "conditional": method_obj in conditional,
                    }
                )

        def nested_pair(a: Body, b: Body) -> bool:
            """Parent and child, or siblings."""
            pa, pb = self._parent(a), self._parent(b)
            return pa is b or pb is a or (pa is not None and pa is pb)

        relations: list[JsonRelation] = []
        seen_simultaneous: set[frozenset[int]] = set()

        def add_relation(rel: JsonRelation, implicit: bool):
            # Relations implied by nesting (`condition` etc.) are marked as such.
            if implicit:
                rel["implicit"] = True
            relations.append(rel)

        for body in self.bodies:
            for other in body.simultaneous_list:
                key = frozenset((id(body), id(other)))
                if other is body or key in seen_simultaneous or id(other) not in self._body_ids:
                    continue
                seen_simultaneous.add(key)
                add_relation(
                    {"kind": "simultaneous", "from": self.body_id(body), "to": self.body_id(other)},
                    nested_pair(body, other),
                )
            for other in body.independent_list:
                if id(other) in self._body_ids and other is not body:
                    add_relation(
                        {"kind": "independent", "from": self.body_id(body), "to": self.body_id(other)},
                        nested_pair(body, other),
                    )
            for rel in body.relations:
                end = rel.end
                if id(end) not in self._body_ids:
                    continue
                # Normalize, so that "from" is scheduled before "to" when a priority is defined.
                first, second = body, end
                if rel.priority == Priority.RIGHT:
                    first, second = end, body
                # The relation added by `Body.context` between a body and a body nested in it.
                implicit = (
                    self._parent(end) is body
                    and not rel.conflict
                    and rel.priority == Priority.LEFT
                    and bool(rel.ready_dependent)
                )
                add_relation(
                    {
                        "kind": "conflict" if rel.conflict else "priority",
                        "from": self.body_id(first),
                        "to": self.body_id(second),
                        "ordered": rel.priority != Priority.UNDEFINED,
                        "ready_dependent": bool(rel.ready_dependent),
                    },
                    implicit,
                )

        return {
            "format": "transactron-graph",
            "version": GRAPH_FORMAT_VERSION,
            "name": self.name,
            "modules": modules,
            "nodes": nodes,
            "calls": calls,
            "relations": relations,
            "types": types.entries,
        }

    def to_json(self, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def write_json(self, path: str | os.PathLike, indent: int | None = None):
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.to_json(indent))

    def dump(self, fp: IO[str], format: GraphFormat, options: GraphExportOptions | None = None):
        """Write the graph in the given format.

        The `options` are used only by the diagram formats, not by JSON.
        """
        if format == "json":
            fp.write(self.to_json())
            fp.write("\n")
            return
        dumper = {"dot": self.dump_dot, "elk": self.dump_elk, "mermaid": self.dump_mermaid}[format]
        dumper(fp, options)

    def dump_dot(self, fp: IO[str], options: GraphExportOptions | None = None):
        """Write the graph in the Graphviz format."""
        _DotWriter(_View(self.to_dict(), options or GraphExportOptions()), fp).write()

    def dump_elk(self, fp: IO[str], options: GraphExportOptions | None = None):
        """Write the graph in the ELK text format."""
        _ElkWriter(_View(self.to_dict(), options or GraphExportOptions()), fp).write()

    def dump_mermaid(self, fp: IO[str], options: GraphExportOptions | None = None):
        """Write the graph as a Mermaid flowchart."""
        _MermaidWriter(_View(self.to_dict(), options or GraphExportOptions()), fp).write()


def _relpath(path: str) -> str:
    try:
        rel = os.path.relpath(path)
    except ValueError:
        return path
    return path if rel.startswith("..") else rel


def _defined_bodies(objs: Iterable[Transaction | Method]) -> Iterator[Body]:
    for obj in objs:
        try:
            yield obj._body
        except RuntimeError:
            # declared, but never defined
            continue


def extract_graph(
    elaboratable: HasElaborate,
    *,
    platform=None,
    name: str | None = None,
) -> TransactronGraph:
    """Elaborate a design and extract its transaction/method graph.

    Parameters
    ----------
    elaboratable: HasElaborate
        The design. If it is not a `TransactronContextElaboratable` (or
        `TransactronContextComponent`), it is wrapped in one. Note that
        the active `DependencyContext` (if any) is used for the wrapper,
        so call this function in the same context in which the design
        was constructed.
    platform: optional
        The platform passed to `elaborate`.
    name: str, optional
        Name of the graph. Defaults to the class name of the design.
    """
    if not isinstance(elaboratable, TransactronContextElaboratable):
        # Reuse the active dependency manager (if any), so that transactions
        # created when constructing the design are not lost.
        current = DependencyContext.stack[-1] if DependencyContext.stack else None
        elaboratable = TransactronContextElaboratable(elaboratable, dependency_manager=current)

    TracingFragment.get(elaboratable, platform)
    manager: DependencyManager = elaboratable.manager

    builder = _HierarchyBuilder()
    design = _unwrap(elaboratable.elaboratable)
    root = builder.build(design, type(design).__name__)

    # Original transactions and methods. The transactions created by the transaction
    # manager when merging simultaneous transactions are registered in a separate
    # dependency context, so they do not appear here.
    transactions = list(_defined_bodies(manager.get_dependency(TransactionsKey())))
    methods = list(_defined_bodies(manager.get_dependency(DefinedMethodsKey())))
    transaction_ids = {id(t) for t in transactions}

    # Also include everything reachable by calls (e.g. methods defined in nested contexts).
    bodies: dict[int, Body] = {}
    stack = [*transactions, *methods]
    while stack:
        body = stack.pop()
        if id(body) in bodies:
            continue
        bodies[id(body)] = body
        for method_obj in body.method_calls:
            stack.append(method_obj._body)

    # Assign bodies to modules.
    orphans: dict[int, _Module] = {}
    for body in bodies.values():
        owner = body.owner
        module = builder.by_obj.get(id(_unwrap(owner))) if owner is not None else None
        if module is None:
            key = id(owner)
            if key not in orphans:
                label = f"<{type(owner).__name__}>" if owner is not None else "<no owner>"
                orphans[key] = _Module(
                    id=builder._make_id(root, label),
                    name=label,
                    cls=type(owner).__name__ if owner is not None else "",
                    parent=root,
                    obj=owner,
                )
                root.children.append(orphans[key])
            module = orphans[key]
        module.bodies.append(body)

    return TransactronGraph(name or root.cls, root, bodies.values(), transaction_ids)


# ---- Diagram exports ----


def _type_short(types: list[JsonType], idx: int, depth: int = 1) -> str:
    """Short, one-line description of a shape. `depth` limits the expansion of anonymous structures."""
    t = types[idx]
    match t["kind"]:
        case "unsigned" | "signed":
            return f"{t['kind']}({t['width']})"
        case "enum" | "other":
            return t["name"]
        case "array":
            return t.get("name") or f"{_type_short(types, t['elem'], depth)}[{t['length']}]"
        case _:
            if "name" in t:
                return t["name"]
            if not t["fields"]:
                return "{}"
            if depth <= 0:
                return "{…}"
            return "{" + ", ".join(f"{name}: {_type_short(types, ty, depth - 1)}" for name, _, ty in t["fields"]) + "}"


def _anonymous_fields(t: JsonType) -> list[tuple[str, int, int]] | None:
    if (t["kind"] == "struct" or t["kind"] == "union" or t["kind"] == "flexible") and "name" not in t:
        return t["fields"]


def _signature(types: list[JsonType], node: JsonNode) -> str:
    """One-line signature of a method, e.g. ``read() → {data: unsigned(8)}``."""
    in_fields = _anonymous_fields(types[node["in_type"]])
    if in_fields is not None:
        args = ", ".join(f"{name}: {_type_short(types, ty, 0)}" for name, _, ty in in_fields)
    else:
        args = f"{node['in_width']} bits" if node["in_width"] else ""
    out_fields = _anonymous_fields(types[node["out_type"]])
    ret = "" if out_fields == [] else _type_short(types, node["out_type"], 1)
    return f"{node['name']}({args})" + (f" → {ret}" if ret else "")


type _EdgeStyle = Literal["call", "conditional", "nodata", "simultaneous", "independent", "conflict", "priority"]


@dataclass
class _Edge:
    src: str
    dst: str
    arrow: Literal["forward", "both", "none"]
    style: _EdgeStyle


@dataclass
class _Container:
    """A module, or (in the ``inside`` nesting mode) a transaction/method with nested ones."""

    id: str
    label: str
    body: str | None = None
    """For a transaction/method with nested ones: its node."""
    nodes: list[str] = field(default_factory=list)
    children: list[_Container] = field(default_factory=list)
    parent: _Container | None = None

    def empty(self) -> bool:
        return not self.nodes and self.body is None and all(c.empty() for c in self.children)

    def path(self) -> list[str]:
        return ([] if self.parent is None else self.parent.path()) + [self.id]


class _View:
    """Diagram contents after applying the export options. Shared by all diagram formats."""

    def __init__(self, graph: JsonGraph, options: GraphExportOptions):
        self.options = options
        self.name: str = graph["name"]
        self.types = graph["types"]
        self.nodes = {n["id"]: n for n in graph["nodes"]}
        self._idents: dict[str, str] = {}
        self._used_idents: set[str] = set()
        self._make_containers(graph["modules"])
        self.edges: list[_Edge] = []
        self._make_call_edges(graph["calls"])
        self._make_relation_edges(graph["relations"])

    def _make_containers(self, modules_data: list[JsonModule]):
        options = self.options

        def outermost(node_id: str) -> str:
            while (parent := self.nodes[node_id].get("parent")) in self.nodes:
                node_id = parent
            return node_id

        merged = options.nesting == "merged"
        self.rep = {i: outermost(i) if merged else i for i in self.nodes}
        shown = [i for i in self.nodes if self.rep[i] == i]

        modules: dict[str, _Container] = {}
        self.roots: list[_Container] = []
        for m in modules_data:
            label = m["name"] if m["name"] == m["class"] or not m["class"] else f"{m['name']}: {m['class']}"
            cont = modules[m["id"]] = _Container(self.ident("m", m["id"]), label)
            if m["parent"] is None:
                self.roots.append(cont)
            else:
                cont.parent = modules[m["parent"]]
                cont.parent.children.append(cont)

        nested_parents: set[str] = set()
        if options.nesting == "inside":
            nested_parents = {p for i in shown if (p := self.nodes[i].get("parent")) in self.nodes}
        groups: dict[str, _Container] = {}

        def container_of(node_id: str) -> _Container:
            parent = self.nodes[node_id].get("parent")
            if options.nesting == "inside" and parent in self.nodes:
                return group_of(parent)
            return modules[self.nodes[node_id]["module"]]

        def group_of(node_id: str) -> _Container:
            if node_id not in groups:
                outer = container_of(node_id)
                group = _Container(self.ident("g", node_id), self.label(node_id), body=node_id, parent=outer)
                groups[node_id] = group
                outer.children.append(group)
            return groups[node_id]

        self.container: dict[str, _Container] = {}
        """The container in which a node is drawn. For nodes with nested ones, their own container."""
        for i in shown:
            if i in nested_parents:
                self.container[i] = group_of(i)
            else:
                self.container[i] = cont = container_of(i)
                cont.nodes.append(i)

    def _make_call_edges(self, calls_data: list[JsonCall]):
        # (caller, callee) -> [forward data, backward data, conditional]
        calls: dict[tuple[str, str], list[bool]] = {}
        for call in calls_data:
            caller, callee = self.rep[call["caller"]], self.rep[call["callee"]]
            if caller == callee and call["caller"] != call["callee"]:
                continue  # merged into one node
            callee_node = self.nodes[call["callee"]]
            conditional = call["conditional"] or caller != call["caller"]
            prev = calls.setdefault((caller, callee), [False, False, True])
            prev[0] |= callee_node["in_width"] > 0
            prev[1] |= callee_node["out_width"] > 0
            prev[2] &= conditional

        for (caller, callee), (forward, back, conditional) in calls.items():
            style: _EdgeStyle = "conditional" if conditional else "call" if forward or back else "nodata"
            if self.options.edge_direction == "call" or (forward and not back):
                self.edges.append(_Edge(caller, callee, "forward", style))
            elif forward and back:
                self.edges.append(_Edge(caller, callee, "both", style))
            elif back:
                self.edges.append(_Edge(callee, caller, "forward", style))
            else:
                self.edges.append(_Edge(caller, callee, "none", style))

    def _make_relation_edges(self, relations_data: list[JsonRelation]):
        seen: set[tuple[str, str, str]] = set()
        for rel in relations_data:
            kind = rel["kind"]
            if kind not in self.options.relations or (rel.get("implicit") and self.options.nesting != "separate"):
                continue
            src, dst = self.rep[rel["from"]], self.rep[rel["to"]]
            if src == dst:
                continue
            ordered = kind == "priority" or rel.get("ordered", False)
            if not ordered:
                src, dst = sorted((src, dst))
            if (kind, src, dst) in seen:
                continue
            seen.add((kind, src, dst))
            self.edges.append(_Edge(src, dst, "forward" if ordered else "none", kind))

    def ident(self, prefix: str, name: str) -> str:
        """A unique identifier, valid in all diagram formats."""
        key = f"{prefix}:{name}"
        if key not in self._idents:
            base = f"{prefix}_" + re.sub(r"[^A-Za-z0-9_]", "_", name)
            ident = base
            n = 1
            while ident in self._used_idents:
                ident = f"{base}_{n}"
                n += 1
            self._used_idents.add(ident)
            self._idents[key] = ident
        return self._idents[key]

    def node_ident(self, node_id: str) -> str:
        return self.ident("n", node_id)

    def label(self, node_id: str) -> str:
        node = self.nodes[node_id]
        if self.options.signatures and node["kind"] == "method":
            return _signature(self.types, node)
        return node["name"]

    def is_transaction(self, node_id: str) -> bool:
        return self.nodes[node_id]["kind"] == "transaction"

    def dashed(self, node_id: str) -> bool:
        return self.options.nesting != "merged" and bool(self.nodes[node_id].get("nested_conditional"))


def _quote(s: str) -> str:
    """Quoting for dot and ELK text."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class _DotWriter:
    edge_attrs: ClassVar[dict[_EdgeStyle, str]] = {
        "call": "",
        "conditional": "style=dashed",
        "nodata": "color=gray",
        "simultaneous": "style=dotted, color=blue, constraint=false",
        "independent": "style=dotted, color=gray, constraint=false",
        "conflict": "color=red, constraint=false",
        "priority": "color=darkorange, constraint=false",
    }

    def __init__(self, view: _View, fp: IO[str]):
        self.view = view
        self.fp = fp

    def write(self):
        view = self.view
        self.fp.write(f"digraph {_quote(view.name)} {{\n")
        for root in view.roots:
            self.write_container(root, "    ")
        for edge in view.edges:
            attrs = [self.edge_attrs[edge.style]] if self.edge_attrs[edge.style] else []
            if edge.arrow != "forward":
                attrs.append(f"dir={edge.arrow}")
            attr_str = f" [{', '.join(attrs)}]" if attrs else ""
            self.fp.write(f"    {view.node_ident(edge.src)} -> {view.node_ident(edge.dst)}{attr_str};\n")
        self.fp.write("}\n")

    def write_node(self, node_id: str, indent: str):
        view = self.view
        attrs = [f"label={_quote(view.label(node_id))}"]
        if view.is_transaction(node_id):
            attrs.append("shape=box")
        if view.dashed(node_id):
            attrs.append("style=dashed")
        self.fp.write(f"{indent}{view.node_ident(node_id)} [{', '.join(attrs)}];\n")

    def write_container(self, cont: _Container, indent: str):
        if cont.empty():
            return
        self.fp.write(f"{indent}subgraph cluster_{cont.id} {{\n")
        if cont.body is not None:
            self.fp.write(f'{indent}    label="";\n')
            self.fp.write(f"{indent}    style={'dashed' if self.view.dashed(cont.body) else 'rounded'};\n")
            self.write_node(cont.body, indent + "    ")
        else:
            self.fp.write(f"{indent}    label={_quote(cont.label)};\n")
        for node_id in cont.nodes:
            self.write_node(node_id, indent + "    ")
        for child in cont.children:
            self.write_container(child, indent + "    ")
        self.fp.write(f"{indent}}}\n")


def _mermaid_quote(s: str) -> str:
    return '"' + s.replace("&", "#amp;").replace('"', "#quot;").replace("<", "#lt;").replace(">", "#gt;") + '"'


class _MermaidWriter:
    arrows: ClassVar[dict[tuple[str, bool], str]] = {
        ("forward", False): "-->",
        ("both", False): "<-->",
        ("none", False): "---",
        ("forward", True): "-.->",
        ("both", True): "<-.->",
        ("none", True): "-.-",
    }
    link_styles: ClassVar[dict[_EdgeStyle, str]] = {
        "nodata": "stroke:gray",
        "simultaneous": "stroke:blue",
        "independent": "stroke:gray",
        "conflict": "stroke:red",
        "priority": "stroke:darkorange",
    }

    def __init__(self, view: _View, fp: IO[str]):
        self.view = view
        self.fp = fp
        self.dashed: list[str] = []

    def write(self):
        view = self.view
        self.fp.write("flowchart TB\n")
        for root in view.roots:
            self.write_container(root, "    ")
        styled = defaultdict[str, list[int]](list)
        for n, edge in enumerate(view.edges):
            dotted = edge.style in ("conditional", "simultaneous", "independent")
            arrow = self.arrows[(edge.arrow, dotted)]
            self.fp.write(f"    {view.node_ident(edge.src)} {arrow} {view.node_ident(edge.dst)}\n")
            if edge.style in self.link_styles:
                styled[self.link_styles[edge.style]].append(n)
        for style, indices in styled.items():
            self.fp.write(f"    linkStyle {','.join(map(str, indices))} {style}\n")
        if self.dashed:
            self.fp.write("    classDef nested stroke-dasharray: 5 5\n")
            self.fp.write(f"    class {','.join(self.dashed)} nested\n")

    def write_node(self, node_id: str, indent: str):
        view = self.view
        ident = view.node_ident(node_id)
        label = _mermaid_quote(view.label(node_id))
        shape = f"[{label}]" if view.is_transaction(node_id) else f"([{label}])"
        self.fp.write(f"{indent}{ident}{shape}\n")
        if view.dashed(node_id):
            self.dashed.append(ident)

    def write_container(self, cont: _Container, indent: str):
        if cont.empty():
            return
        label = _mermaid_quote(" " if cont.body is not None else cont.label)
        self.fp.write(f"{indent}subgraph {cont.id}[{label}]\n")
        if cont.body is not None:
            self.write_node(cont.body, indent + "    ")
            if self.view.dashed(cont.body):
                self.dashed.append(cont.id)
        for node_id in cont.nodes:
            self.write_node(node_id, indent + "    ")
        for child in cont.children:
            self.write_container(child, indent + "    ")
        self.fp.write(f"{indent}end\n")


class _ElkWriter:
    """ELK text format.

    Modules, transactions and methods with nested definitions are nodes,
    other methods are ports of the node containing them.
    """

    def __init__(self, view: _View, fp: IO[str]):
        self.view = view
        self.fp = fp
        # Edges by the path of the container in which they are defined, with relative paths of the ends.
        self.edges: defaultdict[tuple[str, ...], list[tuple[_Edge, str, str]]] = defaultdict(list)
        for edge in view.edges:
            self.place_edge(edge)

    def element_path(self, node_id: str) -> list[str]:
        cont = self.view.container[node_id]
        if cont.body == node_id:
            return cont.path()
        return cont.path() + [self.view.node_ident(node_id)]

    def place_edge(self, edge: _Edge):
        """Place an edge in the lowest container containing both its ends."""
        src, dst = self.element_path(edge.src), self.element_path(edge.dst)
        common = 0
        while common < min(len(src), len(dst)) - 1 and src[common] == dst[common]:
            common += 1
        self.edges[tuple(src[:common])].append((edge, ".".join(src[common:]), ".".join(dst[common:])))

    def write(self):
        self.fp.write("hierarchyHandling: INCLUDE_CHILDREN\n")
        self.fp.write("elk.direction: DOWN\n")
        for root in self.view.roots:
            self.write_container(root, "")
        self.write_edges((), "")

    def write_edges(self, path: tuple[str, ...], indent: str):
        for edge, s, d in self.edges.get(path, []):
            label = f" {{ label {_quote(edge.style)} }}" if edge.style not in ("call", "conditional", "nodata") else ""
            self.fp.write(f"{indent}edge {s} -> {d}{label}\n")

    def write_node(self, node_id: str, indent: str):
        view = self.view
        ident = view.node_ident(node_id)
        label = _quote(view.label(node_id))
        if view.is_transaction(node_id):
            self.fp.write(f"{indent}node {ident} {{\n")
            self.fp.write(f'{indent}    nodeSize.constraints: "[NODE_LABELS, MINIMUM_SIZE]"\n')
            self.fp.write(f'{indent}    nodeLabels.placement: "[H_CENTER, V_CENTER, INSIDE]"\n')
            self.fp.write(f"{indent}    label {label}\n")
            self.fp.write(f"{indent}}}\n")
        else:
            self.fp.write(f"{indent}port {ident} {{ label {label} }}\n")

    def write_container(self, cont: _Container, indent: str):
        if cont.empty():
            return
        label = self.view.label(cont.body) if cont.body is not None else cont.label
        self.fp.write(f"{indent}node {cont.id} {{\n")
        self.fp.write(f"{indent}    considerModelOrder.components: INSIDE_PORT_SIDE_GROUPS\n")
        self.fp.write(f'{indent}    nodeSize.constraints: "[PORTS, PORT_LABELS, MINIMUM_SIZE]"\n')
        self.fp.write(f'{indent}    nodeLabels.placement: "[H_LEFT, V_TOP, OUTSIDE]"\n')
        self.fp.write(f'{indent}    portLabels.placement: "[INSIDE]"\n')
        self.fp.write(f"{indent}    feedbackEdges: true\n")
        self.fp.write(f"{indent}    label {_quote(label)}\n")
        for node_id in cont.nodes:
            self.write_node(node_id, indent + "    ")
        for child in cont.children:
            self.write_container(child, indent + "    ")
        self.write_edges(tuple(cont.path()), indent + "    ")
        self.fp.write(f"{indent}}}\n")
