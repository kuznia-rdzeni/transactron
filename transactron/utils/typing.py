from typing import (
    Concatenate,
    Protocol,
    TypeAlias,
    cast,
    runtime_checkable,
    Any,
)
from collections.abc import Callable
from collections.abc import Iterable, Mapping
from amaranth import *
from amaranth.hdl import ValueCastable
from amaranth.lib.data import StructLayout, View
from amaranth_types import ShapeLike, ValueLike

__all__ = [
    "DebugBundle",
    "Graph",
    "GraphCC",
    "HasDebugSignals",
    "LayoutIterable",
    "LayoutList",
    "LayoutListField",
    "MethodLayout",
    "MethodStruct",
    "NameIntDict",
    "NameValueDict",
    "Owned",
    "ROGraph",
    "ReturnDict",
]

# Internal Transactron types
type DebugBundle = Value | ValueCastable | Iterable[DebugBundle] | Mapping[str, DebugBundle]
type LayoutListField = tuple[str, ShapeLike | LayoutList]
type LayoutList = list[LayoutListField]
type LayoutIterable = Iterable[LayoutListField]
type MethodLayout = StructLayout | LayoutIterable
MethodStruct: TypeAlias = "View[StructLayout]"  # noqa: UP040 # defined as TypeAlias because of def_method logic

type NameIntDict = Mapping[str, int | NameIntDict]
type NameValueDict = Mapping[str, ValueLike | NameValueDict]
type ReturnDict = ValueLike | NameValueDict

type ROGraph[T] = Mapping[T, Iterable[T]]
type Graph[T] = dict[T, set[T]]
type GraphCC[T] = set[T]


@runtime_checkable
class HasDebugSignals(Protocol):
    def debug_signals(self) -> DebugBundle: ...


class Owned(Protocol):
    name: str
    owner: Elaboratable | None

    @property
    def owned_name(self):
        if self.owner is not None and self.owner.__class__.__name__ != self.name:
            return f"{self.owner.__class__.__name__}_{self.name}"
        else:
            return self.name


def type_self_kwargs_as[**P](as_func: Callable[Concatenate[Any, P], Any]):
    """
    Decorator used to annotate `**kwargs` type to be the same as named arguments from `as_func` method.

    Works only with methods with (self, **kwargs) signature. `self` parameter is also required in `as_func`.
    """

    def return_func[T](func: Callable[Concatenate[Any, ...], T]) -> Callable[Concatenate[Any, P], T]:
        return cast(Callable[Concatenate[Any, P], T], func)

    return return_func


def type_self_add_1pos_kwargs_as[**P, T, U](
    as_func: Callable[Concatenate[Any, P], Any],
) -> Callable[[Callable[Concatenate[Any, T, ...], U]], Callable[Concatenate[Any, T, P], U]]:
    """
    Decorator used to annotate `**kwargs` type to be the same as named arguments from `as_func` method.

    Works only with methods with (self, **kwargs) signature. `self` parameter is also required in `as_func`.
    """

    def return_func(func: Callable[Concatenate[Any, T, ...], U]) -> Callable[Concatenate[Any, T, P], U]:
        return cast(Callable[Concatenate[Any, T, P], U], func)

    return return_func
