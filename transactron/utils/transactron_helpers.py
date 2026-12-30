import os
import sys
from contextlib import contextmanager
from typing import Any, Concatenate, TypeIs
from collections.abc import Callable, Mapping, Sequence, Iterable
from .typing import ROGraph, GraphCC, MethodLayout, MethodStruct, LayoutList, LayoutListField
from amaranth_types import SrcLoc, ShapeLike
from inspect import Parameter, signature
from itertools import count
from amaranth import *
from amaranth import tracer
from amaranth.lib.data import StructLayout
import amaranth.lib.data as data
import dataclasses
from warnings import deprecated


__all__ = [
    "NestedCollection",
    "SourceLocation",
    "SrcLoc",
    "UniformObject",
    "async_mock_def_helper",
    "dataclass_asdict",
    "def_helper",
    "extend_layout",
    "from_method_layout",
    "get_caller_class_name",
    "get_src_loc",
    "is_nested_collection",
    "longest_common_prefix",
    "make_layout",
    "method_def_helper",
    "mock_def_helper",
    "nested_collection_items",
    "silence_mustuse",
]


def _graph_ccs[T](gr: ROGraph[T]) -> list[GraphCC[T]]:
    """_graph_ccs

    Find connected components in a graph.

    Parameters
    ----------
    gr : Mapping[T, Iterable[T]]
        Graph in which we should find connected components. Encoded using
        adjacency lists.

    Returns
    -------
    ccs : List[Set[T]]
        Connected components of the graph `gr`.
    """
    ccs = []
    cc = set()
    visited = set()

    for v in gr.keys():
        q = [v]
        while q:
            w = q.pop()
            if w in visited:
                continue
            visited.add(w)
            cc.add(w)
            q.extend(gr[w])
        if cc:
            ccs.append(cc)
            cc = set()

    return ccs


def longest_common_prefix[T](*seqs: Sequence[T]) -> Sequence[T]:
    if not seqs:
        raise ValueError("no arguments")
    for i, letter_group in enumerate(zip(*seqs)):
        if len(set(letter_group)) > 1:
            return seqs[0][:i]
    return min(seqs, key=lambda s: len(s))


def has_first_param[T, U](func: Callable[..., T], name: str, tp: type[U]) -> TypeIs[Callable[Concatenate[U, ...], T]]:
    parameters = signature(func).parameters
    return (
        len(parameters) >= 1
        and next(iter(parameters)) == name
        and parameters[name].kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.POSITIONAL_ONLY}
        and parameters[name].annotation in {Parameter.empty, tp}
    )


def def_helper[T, U](description, func: Callable[..., T], tp: type[U], arg: U, /, **kwargs) -> T:
    try:
        parameters = signature(func).parameters
    except ValueError:
        raise TypeError(f"Invalid python method signature for {func} (missing `self` for class-level mock?)")

    kw_parameters = {
        n for n, p in parameters.items() if p.kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}
    }
    if len(parameters) == 1 and has_first_param(func, "arg", tp):
        return func(arg)
    elif kw_parameters <= kwargs.keys():
        return func(**kwargs)
    else:
        raise TypeError(f"Invalid {description}: {func}")


def mock_def_helper[T](tb, func: Callable[..., T], arg: Mapping[str, Any]) -> T:
    return def_helper(f"mock definition for {tb}", func, Mapping[str, Any], arg, **arg)


def async_mock_def_helper[T](tb, func: Callable[..., T], arg: "data.Const[StructLayout]") -> T:
    marg = {}
    for k, _ in arg.shape():
        marg[k] = arg[k]
    return def_helper(f"mock definition for {tb}", func, Mapping[str, Any], marg, **marg)


def method_def_helper[T](method, func: Callable[..., T], arg: MethodStruct) -> T:
    kwargs = {k: arg[k] for k in arg.shape().members}
    return def_helper(f"method definition for {method}", func, MethodStruct, arg, **kwargs)  # type: ignore


def get_caller_class_name(default: str | None = None) -> tuple[Elaboratable | None, str]:
    try:
        for d in count(2):
            caller_frame = sys._getframe(d)
            if "self" in caller_frame.f_locals:
                owner = caller_frame.f_locals["self"]
                if isinstance(owner, Elaboratable):
                    return owner, owner.__class__.__name__
    except ValueError:
        pass

    if default is not None:
        return None, default
    else:
        raise RuntimeError("Not called from a method")


@contextmanager
def silence_mustuse(elaboratable: Elaboratable):
    try:
        yield
    except Exception:
        elaboratable._MustUse__silence = True  # type: ignore
        raise


class SourceLocation(tuple[str, int]):
    """Source location: a file path and a line number. Displayed as ``path:line``.

    Use it for storing locations. Parameters should accept any `SrcLoc`, and convert it using `get`.
    """

    __slots__ = ()

    @staticmethod
    def get(src_loc: int | SrcLoc, extra_depth: int = 0) -> "SourceLocation":
        """Returns the given source location, or finds one on the call stack.

        For `0`, it is the location from which the function calling `get` was called.
        A stack depth given as `src_loc` is increased by `extra_depth`.
        """
        if isinstance(src_loc, int):
            return SourceLocation(tracer.get_src_loc(1 + src_loc + extra_depth))
        return SourceLocation(src_loc)

    def relative(self) -> "SourceLocation":
        """Returns this location with the path relative to the current directory."""
        return SourceLocation((os.path.relpath(self[0]), self[1]))

    def __str__(self) -> str:
        return f"{self[0]}:{self[1]}"

    def __repr__(self) -> str:
        return f"SourceLocation({tuple(self)!r})"


@deprecated("Use `SourceLocation.get` instead.")
def get_src_loc(src_loc: int | SrcLoc) -> SourceLocation:
    # Skips two additional stack frames: this function and the wrapper added by `deprecated`.
    return SourceLocation.get(src_loc, extra_depth=2)


def from_layout_field(shape: ShapeLike | LayoutList) -> ShapeLike:
    if isinstance(shape, list):
        return from_method_layout(shape)
    else:
        return shape


def make_layout(*fields: LayoutListField) -> StructLayout:
    return from_method_layout(fields)


def extend_layout(layout: StructLayout, *fields: LayoutListField) -> StructLayout:
    return StructLayout(layout.members | from_method_layout(fields).members)


def from_method_layout(layout: MethodLayout) -> StructLayout:
    if isinstance(layout, StructLayout):
        return layout
    else:
        return StructLayout({k: from_layout_field(v) for k, v in layout})


def dataclass_asdict(obj: Any) -> dict[str, Any]:
    # Workaround for dataclass.asdict calling deepcopy without a reason, see:
    # https://github.com/python/cpython/issues/88071
    return {field.name: getattr(obj, field.name) for field in dataclasses.fields(obj)}


class UniformObject[T]:
    """Object with attributes of type `T`."""

    def __init__(self, **kwargs: T):
        self.__dict__.update(kwargs)

    # Called at runtime only for missing attributes; gives the type checker the attribute type.
    def __getattr__(self, name: str) -> T:
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __repr__(self):
        return f"{type(self).__name__}({vars(self)!r})"


type NestedCollection[T] = (
    T | list[NestedCollection[T]] | dict[str, NestedCollection[T]] | UniformObject[NestedCollection[T]]
)


def is_nested_collection[T](cont: Any, *t: type[T]) -> TypeIs[NestedCollection[T]]:
    if isinstance(cont, (list, dict, UniformObject)):
        if isinstance(cont, dict):
            cont = cont.values()
        elif isinstance(cont, UniformObject):
            cont = vars(cont).values()
        return all(is_nested_collection(elem, *t) for elem in cont)
    elif isinstance(cont, t):
        return True
    else:
        return False


def nested_collection_items[T](collection: NestedCollection[T]) -> Iterable[tuple[tuple[int | str, ...], T]]:
    if isinstance(collection, (list, dict, UniformObject)):
        if isinstance(collection, dict):
            items = collection.items()
        elif isinstance(collection, UniformObject):
            items = vars(collection).items()
        else:
            items = enumerate(collection)
        for idx, elem in items:
            for key, val in nested_collection_items(elem):
                yield ((idx, *key), val)
    else:
        yield ((), collection)
