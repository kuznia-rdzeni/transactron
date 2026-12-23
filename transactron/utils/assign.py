from enum import Enum
from typing import cast, TYPE_CHECKING
from collections.abc import Sequence, Iterable, Mapping
from amaranth import *
from amaranth.hdl import ValueCastable
from amaranth.hdl._ast import ArrayProxy, Slice
from amaranth.lib import data
from amaranth_types import ValueLike
from transactron.utils.amaranth_ext.functions import shape_of

if TYPE_CHECKING:
    from amaranth.hdl._ast import Assign

__all__ = [
    "AssignType",
    "assign",
]


class AssignType(Enum):
    """Selects which fields are assigned by `assign`.

    Used in calls of the form `assign(lhs, rhs, fields=assign_type)`.

    If the selected assign type cannot be performed because of missing fields,
    `assign` raises an exception.
    """

    COMMON = 1
    """Only common fields are assigned."""

    LHS = 2
    """All fields present in left hand side are assigned."""

    RHS = 3
    """All fields present in right hand side are assigned."""

    ALL = 4
    """Require both left and right hand side to have the same fields."""


type AssignFields = AssignType | Iterable[str | int] | Mapping[str | int, AssignFields]
type AssignArg = ValueLike | Mapping[str, AssignArg] | Mapping[int, AssignArg] | Sequence[AssignArg]


def arrayproxy_fields(proxy: ArrayProxy) -> set[str | int] | None:
    def flatten_elems(proxy: ArrayProxy):
        for elem in proxy.elems:
            if isinstance(elem, ArrayProxy):
                yield from flatten_elems(elem)
            else:
                yield elem

    elems = list(flatten_elems(proxy))
    if elems and all(isinstance(el, data.View) for el in elems):
        return set.intersection(*[set(cast(data.View, el).shape().members.keys()) for el in elems])


def assign_arg_fields(val: AssignArg) -> set[str | int] | None:
    if isinstance(val, ArrayProxy):
        return arrayproxy_fields(val)
    elif isinstance(val, (data.View, data.Const)):
        layout = val.shape()
        if isinstance(layout, data.StructLayout):
            return set(layout.members)
        if isinstance(layout, data.ArrayLayout):
            return set(range(layout.length))
    elif isinstance(val, dict):
        return set(val.keys())
    elif isinstance(val, list):
        return set(range(len(val)))


def is_union(val: AssignArg):
    return isinstance(val, data.View) and isinstance(val.shape(), data.UnionLayout)


def assign(
    lhs: AssignArg, rhs: AssignArg, *, fields: AssignFields = AssignType.RHS, lhs_strict=False, rhs_strict=False
) -> Iterable["Assign"]:
    r"""Safe structured assignment.

    This function recursively generates assignment statements for
    field-containing structures. This includes:
    Amaranth `View`\s using `StructLayout`, Python `dict`\s. In case of
    mismatching fields or bit widths, error is raised.

    When both `lhs` and `rhs` are field-containing, `assign` generates
    assignment statements according to the value of the `field` parameter.
    If either of `lhs` or `rhs` is not field-containing, `assign` checks for
    the same bit width and generates a single assignment statement.

    The bit width check is performed if:

    - Any of `lhs` or `rhs` is a `View`.
    - Both `lhs` and `rhs` have an explicitly defined shape (e.g. are a
      `Signal`, a field of a `View`).

    The resulting assignment statements should be assigned to an Amaranth
    control domain.

    Warnings
    --------
    Be careful when passing `View`\s with non-`Signal` underlying values,
    as they get duplicated for every field assigned.

    Parameters
    ----------
    lhs : View or Value-castable or dict
        View, signal or dict being assigned.
    rhs : View or Value-castable or dict
        View, signal or dict containing assigned values.
    fields : AssignType or Iterable or Mapping, optional
        Determines which fields will be assigned. Possible values:

        AssignType
            Fields are determined from available ones in `lhs` and `rhs`,
            according to the chosen `AssignType` constant.
        Mapping
            Keys are field names, values follow the format for `fields`.
        Iterable
            Items are field names. For subfields, AssignType.ALL is assumed.

    Returns
    -------
    Iterable[Assign]
        Generated assignment statements, which should be added to an Amaranth
        control domain.

    Raises
    ------
    ValueError
        If the assignment can't be safely performed.
    """
    return _assign(lhs, rhs, fields=fields, lhs_strict=lhs_strict, rhs_strict=rhs_strict, path=())


def _assign(
    lhs: AssignArg,
    rhs: AssignArg,
    *,
    fields: AssignFields,
    lhs_strict: bool,
    rhs_strict: bool,
    path: tuple[str | int, ...],
) -> Iterable["Assign"]:
    lhs_fields = assign_arg_fields(lhs)
    rhs_fields = assign_arg_fields(rhs)

    # the paths are updated on final single-field structure unwrapping
    lhs_path = rhs_path = path

    def context() -> str:
        lhs_subscripts = "".join(f"[{name!r}]" for name in lhs_path)
        rhs_subscripts = "".join(f"[{name!r}]" for name in rhs_path)
        return f"(lhs{lhs_subscripts}: {lhs!r}, rhs{rhs_subscripts}: {rhs!r})"

    def sorted_names(names: Iterable[str | int]) -> list[str | int]:
        return sorted(names, key=str)

    def rec_call(name: str | int):
        subfields = fields
        if isinstance(fields, Mapping):
            subfields = fields[name]
        elif isinstance(fields, Iterable):
            subfields = AssignType.ALL

        return _assign(
            lhs[name],  # type: ignore
            rhs[name],  # type: ignore
            fields=subfields,
            lhs_strict=isinstance(lhs, ValueLike) and not isinstance(lhs[name], int),  # type: ignore
            rhs_strict=isinstance(rhs, ValueLike) and not isinstance(rhs[name], int),  # type: ignore
            path=(*path, name),
        )

    if lhs_fields is not None and rhs_fields is not None:
        # asserts for type checking
        assert (
            isinstance(lhs, ArrayProxy)
            or isinstance(lhs, Mapping)
            or isinstance(lhs, Sequence)
            or isinstance(lhs, data.View)
            or isinstance(lhs, data.Const)
        )
        assert (
            isinstance(rhs, ArrayProxy)
            or isinstance(rhs, Mapping)
            or isinstance(rhs, Sequence)
            or isinstance(rhs, data.View)
            or isinstance(rhs, data.Const)
        )

        if fields is AssignType.COMMON:
            names = lhs_fields & rhs_fields
        elif fields is AssignType.LHS:
            names = lhs_fields
        elif fields is AssignType.RHS:
            names = rhs_fields
        elif fields is AssignType.ALL:
            names = lhs_fields | rhs_fields
        else:
            names = set(fields)

        if not names and (lhs_fields or rhs_fields):
            raise ValueError(
                f"No fields to assign for fields={fields}, lhs fields: {sorted_names(lhs_fields)}, "
                f"rhs fields: {sorted_names(rhs_fields)} {context()}"
            )

        for side, side_fields in [("lhs", lhs_fields), ("rhs", rhs_fields)]:
            if missing := names - side_fields:
                raise KeyError(
                    f"Fields {sorted_names(missing)} not present in {side}, available: {sorted_names(side_fields)}, "
                    f"requested by fields={fields} {context()}"
                )

        for name in names:
            yield from rec_call(name)
    elif is_union(lhs) and isinstance(rhs, Mapping) or isinstance(lhs, Mapping) and is_union(rhs):
        mapping, union = (lhs, rhs) if isinstance(lhs, Mapping) else (rhs, lhs)

        # asserts for type checking
        assert isinstance(mapping, Mapping)
        assert isinstance(union, data.View)

        if len(mapping) != 1:
            raise ValueError(f"Non-singleton mapping on union assignment, keys: {list(mapping)} {context()}")
        name = next(iter(mapping))

        if name not in union.shape().members:
            raise ValueError(
                f"Field {name!r} not present in union, available: {sorted_names(union.shape().members)} {context()}"
            )
        if isinstance(fields, Mapping) and name not in fields:
            raise KeyError(f"Union field {name!r} not present in fields={fields} {context()}")

        yield from rec_call(name)
    else:
        if not isinstance(fields, AssignType):
            raise ValueError(f"Explicit fields={fields} given when assigning non-structures {context()}")
        if not isinstance(lhs, ValueLike) or not isinstance(rhs, ValueLike):
            raise TypeError(f"Unsupported assignment of {type(rhs).__name__} to {type(lhs).__name__} {context()}")

        # If a single-value structure, assign its only field
        while lhs_fields is not None and len(lhs_fields) == 1:
            name = next(iter(lhs_fields))
            lhs = lhs[name]  # type: ignore
            lhs_path = (*lhs_path, name)
            lhs_fields = assign_arg_fields(lhs)
        while rhs_fields is not None and len(rhs_fields) == 1:
            name = next(iter(rhs_fields))
            rhs = rhs[name]  # type: ignore
            rhs_path = (*rhs_path, name)
            rhs_fields = assign_arg_fields(rhs)

        def has_explicit_shape(val: ValueLike):
            return isinstance(val, (Signal, ArrayProxy, Slice, ValueCastable))

        if (
            isinstance(lhs, ValueCastable)
            or isinstance(rhs, ValueCastable)
            or (lhs_strict or has_explicit_shape(lhs))
            and (rhs_strict or has_explicit_shape(rhs))
        ):
            if shape_of(lhs) != shape_of(rhs):
                raise ValueError(f"Shapes not matching: lhs: {shape_of(lhs)} rhs: {shape_of(rhs)} {context()}")

        lhs_val = Value.cast(lhs)
        rhs_val = Value.cast(rhs)

        yield lhs_val.eq(rhs_val)
