r"""Exporting the transaction/method graph of a Transactron design.

Example (run from the Coreblocks source directory)::

    transactron-graph -o core.dot \\
        -i coreblocks.params:GenParams -i coreblocks.params:configurations \\
        "test.test_core:CoreTestElaboratable(GenParams(configurations.basic))"
"""

import argparse
import importlib
import os
import sys
from typing import Any, cast, get_args

from amaranth import Elaboratable

from transactron.graph import GraphExportOptions, GraphFormat, RelationKind, extract_graph
from transactron.utils import DependencyContext, DependencyManager

_extensions: dict[str, GraphFormat] = {
    ".json": "json",
    ".dot": "dot",
    ".gv": "dot",
    ".elkt": "elk",
    ".mmd": "mermaid",
}


def _import(spec: str) -> tuple[str, Any]:
    module_name, sep, attr = spec.partition(":")
    module = importlib.import_module(module_name)
    if not sep:
        return module_name.rpartition(".")[2], module
    obj: Any = module
    for part in attr.split("."):
        obj = getattr(obj, part)
    return attr.rpartition(".")[2], obj


def _load_design(target: str, imports: list[str]) -> Any:
    """Load the design described by `target`.

    `target` is either ``module:attr`` (an elaboratable, a class or a
    function, called without arguments if not an elaboratable), or
    ``module:expression`` (a Python expression evaluated in the namespace
    of the module).
    """
    module_name, sep, expr = target.partition(":")
    if not sep:
        raise SystemExit(f"Invalid target '{target}', expected 'module:attribute' or 'module:expression'")
    module = importlib.import_module(module_name)
    namespace = dict(vars(module))
    for spec in imports:
        name, obj = _import(spec)
        namespace[name] = obj
    obj = eval(expr, namespace)
    if not isinstance(obj, Elaboratable) and callable(obj):
        obj = obj()
    if not isinstance(obj, Elaboratable) and not hasattr(obj, "elaborate"):
        raise SystemExit(f"'{target}' is not an elaboratable")
    return obj


def _relation_kinds(arg: str) -> frozenset[RelationKind]:
    kinds = frozenset(k.strip() for k in arg.split(",") if k.strip())
    valid = get_args(RelationKind.__value__)
    for kind in kinds:
        if kind not in valid:
            raise argparse.ArgumentTypeError(f"invalid relation kind '{kind}' (choose from {', '.join(valid)})")
    return cast(frozenset[RelationKind], kinds)


def main(argv: list[str] | None = None):
    defaults = GraphExportOptions()
    parser = argparse.ArgumentParser(
        description="Extract the transaction/method graph of a Transactron design. "
        "The JSON output can be opened in the transactron-sprotty viewer.",
    )
    parser.add_argument(
        "target",
        help="design: 'module:attribute' (an elaboratable, or a class/function called "
        "without arguments) or 'module:expression' (evaluated in the module's namespace)",
    )
    parser.add_argument("-o", "--output", default=None, help="output file (default: standard output)")
    parser.add_argument(
        "-f",
        "--format",
        choices=get_args(GraphFormat.__value__),
        default=None,
        help="output format (default: based on the output file extension, or json)",
    )
    parser.add_argument(
        "-i",
        "--import",
        dest="imports",
        action="append",
        default=[],
        metavar="MODULE[:NAME]",
        help="make an additional name available when evaluating the target expression",
    )
    parser.add_argument("-n", "--name", default=None, help="name of the design")
    parser.add_argument(
        "--edge-direction",
        choices=["dataflow", "call"],
        default=defaults.edge_direction,
        help="direction of call edges in diagrams (default: %(default)s)",
    )
    parser.add_argument(
        "--nesting",
        choices=["inside", "merged", "separate"],
        default=defaults.nesting,
        help="display of nested transactions/methods in diagrams (default: %(default)s)",
    )
    parser.add_argument(
        "--relations",
        type=_relation_kinds,
        default=defaults.relations,
        metavar="KIND[,KIND...]",
        help="relations shown in diagrams, from: simultaneous, independent, conflict, priority (default: simultaneous)",
    )
    parser.add_argument("--signatures", action="store_true", help="label methods with signatures in diagrams")
    args = parser.parse_args(argv)

    fmt: GraphFormat | None = args.format
    if fmt is None:
        ext = os.path.splitext(args.output)[1] if args.output is not None else ""
        fmt = _extensions.get(ext, "json")

    options = GraphExportOptions(
        edge_direction=args.edge_direction,
        nesting=args.nesting,
        relations=args.relations,
        signatures=args.signatures,
    )

    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())

    with DependencyContext(DependencyManager()):
        design = _load_design(args.target, args.imports)
        graph = extract_graph(design, name=args.name)

    if args.output is None:
        graph.dump(sys.stdout, fmt, options)
    else:
        with open(args.output, "w", encoding="utf-8") as f:
            graph.dump(f, fmt, options)


if __name__ == "__main__":
    main()
