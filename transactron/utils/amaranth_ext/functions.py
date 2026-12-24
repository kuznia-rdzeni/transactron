from typing import Any, overload
from amaranth import *
from amaranth.hdl import ShapeCastable, ValueCastable
from amaranth.hdl._ast import SwitchValue
from amaranth.utils import bits_for, ceil_log2
from amaranth.lib import enum
from collections.abc import Callable, Iterable, Sequence
import operator

from amaranth_types import FlatValueLike, ModuleLike, SrcLoc, SwitchKey
from amaranth_types.types import ValueLike, ShapeLike
from transactron.utils.transactron_helpers import SourceLocation
from transactron.utils.logging import top_assertion

__all__ = [
    "and_value",
    "binary_tree_reduce",
    "clear_lowest_set_bit",
    "const_of",
    "count_leading_zeros",
    "count_trailing_zeros",
    "cyclic_mask",
    "cyclic_mask_count",
    "extract_lowest_set_bit",
    "generic_min_value",
    "mask_after_first_set_bit",
    "mask_before_first_set_bit",
    "mask_from_first_set_bit",
    "mask_until_first_set_bit",
    "max_value",
    "min_value",
    "mod_add",
    "mod_incr",
    "mux",
    "one_hot_mux",
    "or_value",
    "popcount",
    "rotate_left",
    "rotate_right",
    "shape_of",
    "sum_value",
    "switch_value",
    "to_signal",
    "top_module",
]


def mod_incr(value: ValueLike, mod: int) -> Value:
    """Increment a signal modulo a constant.

    Performs ``(value + 1) % mod`` operation. If ``mod`` is a power of two,
    overflow arithmetic is used for performance.

    Parameters
    ----------
    sig : ValueLike
        The signal to increment. Assumed to be unsigned and less or equal than
        ``mod``.
    mod : int
        The modulus. Must be positive.
    """
    assert mod > 0
    value = Value.cast(value)[: ceil_log2(mod)]
    if not (mod & (mod - 1)):
        return (value + 1) & (mod - 1)
    return Mux(value == mod - 1, 0, value + 1)


def mod_add(value: ValueLike, mod: int, incr: ValueLike, max_incr: int) -> Value:
    """Add a signal to another small signal modulo a constant.

    Performs ``(value + incr) % mod`` operation, for ``0 <= incr <= max_incr, mod``
    and ``value < mod``.
    If ``mod`` is a power of two, overflow arithmetic is used for performance.
    For other values of ``mod``, the circuit size is linear in size with
    respect to ``max_incr``.

    Parameters
    ----------
    value : ValueLike
        The signal to add to. Assumed to be unsigned and less than ``mod``.
    mod : int
        The modulus. Must be positive.
    incr : ValueLike
        The signal to be added. Assumed to be unsigned and less or equal than
        ``max_incr``.
    max_incr : int
        The maximum value of ``incr``. Must be less or equal than ``mod``.
    """
    assert mod > 0
    assert max_incr >= 0
    assert max_incr <= mod
    value = Value.cast(value)[: ceil_log2(mod)]
    incr = Value.cast(incr)[: bits_for(max_incr)]
    if not (mod & (mod - 1)):
        return (value + incr) & (mod - 1)
    res = value + incr
    return SwitchValue(res, [(mod + i, i) for i in range(max_incr)] + [(None, res)])


def popcount(value: ValueLike) -> Value:
    """Computes the number of set bits in a signal.

    Parameters
    ----------
    value : ValueLike
        The input signal.
    """
    value = Value.cast(value)
    return binary_tree_reduce(
        *[value[i] for i in range(len(value))],
        neutral=C(0, 0),
        operator=operator.add,
    )[: bits_for(len(value))]


def count_trailing_zeros(value: ValueLike) -> Value:
    """Computes the number of trailing zeros in a signal.

    Trailing zeros are the zeros after the last non-zero digit. In other
    words, the computed value is the position of the least significant
    set bit, or the signal width if the input is 0.

    Parameters
    ----------
    value : ValueLike
        The input signal.
    """

    def iter(s: Value, step: int) -> Value:
        # if no bits left - return empty value
        if step == 0:
            return C(0, 0)

        # boudaries of upper and lower halfs of the value
        partition = 2 ** (step - 1)

        if len(s) < partition:
            return Cat(iter(s, step - 1), 0)

        # recursive call
        upper_value = iter(s[partition:], step - 1)
        lower_value = iter(s[:partition], step - 1)

        # if there are lit bits in lowerhalf - take result directly from recursive value
        # otherwise add 1 << (step - 1) to upper value and return
        return Mux(s[:partition].any(), Cat(lower_value, 0), Cat(upper_value, 1))

    value = Value.cast(value)
    return iter(value.as_unsigned(), ceil_log2(len(value) + 1))


def count_leading_zeros(value: ValueLike) -> Value:
    """Computes the number of leading zeros in a signal.

    Leading zeros are the zeroz before the first non-zero digit.

    Parameters
    ----------
    value : ValueLike
        The input signal.
    """
    value = Value.cast(value)
    return count_trailing_zeros(value[::-1])


def rotate_right(value: Value, shift: ValueLike) -> Value:
    """Computes the rotation of a signal to the right by given amount.

    Parameters
    ----------
    value : Value
        The input signal.
    shift : ValueLike
        Amount of bits to rotate by. Must be ``< len(value)``.
    """
    if isinstance(shift, int):
        return value.rotate_right(shift)
    shift = Value.cast(shift)[: ceil_log2(len(value))]
    return (value.replicate(2) >> shift)[: len(value)]


def rotate_left(value: Value, shift: ValueLike) -> Value:
    """Computes the rotation of a signal to the left by given amount.

    Parameters
    ----------
    value : Value
        The input signal.
    shift : ValueLike
        Amount of bits to rotate by. Must be ``< len(value)``.
    """
    if isinstance(shift, int):
        return value.rotate_left(shift)
    shift = Value.cast(shift)[: ceil_log2(len(value))]
    return (value.replicate(2) << shift)[len(value) :][: len(value)]


def cyclic_mask_count(bits: int, start: ValueLike, count: ValueLike):
    """
    Generate ``bits`` bit-wide mask with ones from ``start`` position and ``count`` bits long
    wrapping around if necessary.

    Parameters
    ----------
    bits : int
        Width of the mask.
    start : ValueLike
        The position of the first bit to set. Must be ``< bits``.
    count : ValueLike
        Count of bits to set. Must be ``<= bits``.
    """
    data = ~(C(~0, bits) << count)[:bits]  # mask with ``count`` ones starting from bit 0
    return rotate_left(data, start)


def cyclic_mask(bits: int, start: ValueLike, end: ValueLike):
    """
    Generate ``bits`` bit-wide mask with ones from ``start`` to ``end``
    position, including both ends. If ``end`` value is less than ``start``,
    the mask wraps around.
    """
    start = Value.cast(start)[: ceil_log2(bits)]
    end = Value.cast(end)[: ceil_log2(bits)]

    ge_start = (C(~0, bits) << start)[:bits]
    gt_end = (C(~1, bits) << end)[:bits]

    return ge_start ^ gt_end ^ (start > end).replicate(bits)


def shape_of(value: ValueLike) -> Shape | ShapeCastable:
    """Computes the shape of a ``ValueLike``.

    * For ``Value`` and ``ValueCastable``, returns ``value.shape()``.
    * For ``Enum``, returns ``type(value)``.
    * Otherwise, returns `Value.cast(value).shape()`.

    Parameters
    ----------
    value : ValueLike
        The input.
    """
    value_type = type(value)
    if isinstance(value, ValueCastable):
        shape = value.shape()
        assert isinstance(shape, (Shape, ShapeCastable))
        return shape
    elif isinstance(value_type, enum.EnumType):  # hack for enums
        return value_type
    else:
        return Value.cast(value).shape()


def const_of(value: int, shape: ShapeLike) -> Any:
    """Creates a constant of a given shape from its bit representation.

    Parameters
    ----------
    value : int
        The bit representation of the constant.
    shape : ShapeLike
        The shape of the constant.

    Returns
    -------
    Any
        For a ``ShapeCastable``, the result of ``shape.from_bits(value)``.
        Otherwise, a ``Const`` of the given shape.
    """
    if isinstance(shape, ShapeCastable):
        return shape.from_bits(value)
    else:
        return C(value, Shape.cast(shape))


@overload
def _uniformize_values(
    values: Iterable[FlatValueLike],
) -> tuple[Callable[[Value], Value], list[Value]]: ...


@overload
def _uniformize_values[T: ValueCastable](
    values: Iterable[T],
) -> tuple[Callable[[Value], T], list[Value]]: ...


@overload
def _uniformize_values(
    values: Iterable[ValueLike],
) -> tuple[Callable[[Value], Value | ValueCastable], list[Value]]: ...


def _uniformize_values(
    values: Iterable[ValueLike],
) -> tuple[Callable[[Value], Value | ValueCastable], list[Value]]:
    values = list(values)
    shapes = [shape_of(v) for v in values]
    shapecastable_shapes = [shape for shape in shapes if isinstance(shape, ShapeCastable)]
    if not shapecastable_shapes:
        return (lambda v: v), [Value.cast(v) for v in values]

    shape = shapecastable_shapes[0]
    if any(case_shape != shape for case_shape in shapecastable_shapes):
        raise ValueError("Different ShapeCastables for different shapes")

    def unify(v):
        return Value.cast(v) if isinstance(v, (Value, ValueCastable)) else Value.cast(shape.const(v))

    return (lambda v: shape(v)), [unify(v) for v in values]


def binary_tree_reduce[T](*values: T, neutral: T, operator: Callable[[T, T], T]) -> T:
    """Reduces values using a binary operator, arranged in a balanced tree.

    The values are combined pairwise, layer by layer, which gives a circuit
    of logarithmic depth. The operator is assumed to be associative.

    Parameters
    ----------
    *values : T
        The values to reduce.
    neutral : T
        The value returned when no values are given.
    operator : Callable[[T, T], T]
        The binary operator used for combining values.
    """
    min_layers = list(values)
    if not min_layers:
        min_layers.append(neutral)

    while len(min_layers) > 1:
        tail = [min_layers[-1]] if len(min_layers) % 2 else []
        min_layers = [operator(a, b) for a, b in zip(min_layers[::2], min_layers[1::2])] + tail

    return min_layers[0]


def sum_value(*values: ValueLike) -> Value:
    """Computes the sum of the input values.

    The width of the result is large enough to avoid overflow.
    If no values are given, returns a zero-width constant.

    Parameters
    ----------
    *values : ValueLike
        The values to sum.
    """
    return binary_tree_reduce(*(Value.cast(v) for v in values), neutral=C(0, 0), operator=operator.add)


def or_value(*values: ValueLike) -> Value:
    """Computes the bitwise OR of the input values.

    If no values are given, returns a zero-width constant.

    Parameters
    ----------
    *values : ValueLike
        The values to OR.
    """
    return binary_tree_reduce(*(Value.cast(v) for v in values), neutral=C(0, 0), operator=operator.or_)


def and_value(*values: ValueLike) -> Value:
    """Computes the bitwise AND of the input values.

    If no values are given, returns ``C(-1)``, which has all bits set.

    Parameters
    ----------
    *values : ValueLike
        The values to AND.
    """
    return binary_tree_reduce(*(Value.cast(v) for v in values), neutral=C(-1), operator=operator.and_)


def generic_min_value(*values: ValueLike, operator: Callable[[Value, Value], Value]) -> Value:
    """Selects the minimum of the input values according to a comparison.

    If no values are given, returns ``C(0)``.

    Parameters
    ----------
    *values : ValueLike
        The values to compare.
    operator : Callable[[Value, Value], Value]
        The comparison. When ``operator(v1, v2)`` is true, ``v1`` is selected,
        otherwise ``v2``.
    """

    def binary_min(v1: Value, v2: Value) -> Value:
        return Mux(operator(v1, v2), v1, v2)

    return binary_tree_reduce(*(Value.cast(v) for v in values), neutral=C(0), operator=binary_min)


def min_value(*values: ValueLike) -> Value:
    """Computes the minimum of the input values.

    If no values are given, returns ``C(0)``.

    Parameters
    ----------
    *values : ValueLike
        The values to compare.
    """
    return generic_min_value(*values, operator=operator.lt)


def max_value(*values: ValueLike) -> Value:
    """Computes the maximum of the input values.

    If no values are given, returns ``C(0)``.

    Parameters
    ----------
    *values : ValueLike
        The values to compare.
    """
    return generic_min_value(*values, operator=operator.gt)


@overload
def switch_value(
    test: ValueLike,
    cases: Iterable[tuple[SwitchKey | tuple[SwitchKey, ...] | None, FlatValueLike]],
    *,
    src_loc: int | SrcLoc = 0,
) -> Value: ...


@overload
def switch_value[T: ValueCastable](
    test: ValueLike, cases: Iterable[tuple[SwitchKey | tuple[SwitchKey, ...] | None, T]], *, src_loc: int | SrcLoc = 0
) -> T: ...


@overload
def switch_value(
    test: ValueLike,
    cases: Iterable[tuple[SwitchKey | tuple[SwitchKey, ...] | None, ValueLike]],
    *,
    src_loc: int | SrcLoc = 0,
) -> ValueLike: ...


def switch_value(
    test: ValueLike,
    cases: Iterable[tuple[SwitchKey | tuple[SwitchKey, ...] | None, ValueLike]],
    *,
    src_loc: int | SrcLoc = 0,
) -> ValueLike:
    """Selects a value based on a test value, like a ``switch`` statement.

    Works like Amaranth's ``SwitchValue``, but supports ``ValueCastable``
    values. If any of the values is a ``ValueCastable``, all of them must have
    the same shape, and the result has that shape too. Plain constants are
    converted using the shape's ``const`` method.

    Parameters
    ----------
    test : ValueLike
        The value to match against the case keys.
    cases : Iterable[tuple[SwitchKey | tuple[SwitchKey, ...] | None, ValueLike]]
        Pairs of case keys and values. The first matching case is selected.
        A key of ``None`` matches any value.
    src_loc : int | SrcLoc, default 0
        How many stack frames deep the source location is taken from.
        Alternatively, the source location to use instead of the default.
    """
    src_loc = SourceLocation.get(src_loc)
    cases = list(cases)
    shape_cast, values = _uniformize_values(val for _, val in cases)
    ret_val = SwitchValue(test, [(key, val) for (key, _), val in zip(cases, values)], src_loc=src_loc)
    return shape_cast(ret_val)


@overload
def mux(sel: ValueLike, val1: FlatValueLike, val0: FlatValueLike) -> Value: ...


@overload
def mux[T: ValueCastable](sel: ValueLike, val1: T, val0: FlatValueLike) -> T: ...


@overload
def mux[T: ValueCastable](sel: ValueLike, val1: FlatValueLike, val0: T) -> T: ...


@overload
def mux[T: ValueCastable](sel: ValueLike, val1: T, val0: T) -> T: ...


@overload
def mux(sel: ValueLike, val1: ValueLike, val0: ValueLike) -> ValueLike: ...


def mux(sel: ValueLike, val1: ValueLike, val0: ValueLike) -> ValueLike:
    """Selects one of two values.

    Works like Amaranth's ``Mux``, but supports ``ValueCastable`` values,
    in the same way as ``switch_value``.

    Parameters
    ----------
    sel : ValueLike
        The selector. If nonzero, ``val1`` is selected, otherwise ``val0``.
    val1 : ValueLike
        The value selected when ``sel`` is nonzero.
    val0 : ValueLike
        The value selected when ``sel`` is zero.
    """
    return switch_value(sel, [(0, val0), (None, val1)], src_loc=1)


@overload
def one_hot_mux[T: ValueCastable](
    inputs: Sequence[tuple[ValueLike, T]],
    default: T | None = None,
    priority: bool = False,
    assert_one_hot: bool = True,
) -> T: ...


@overload
def one_hot_mux(
    inputs: Sequence[tuple[ValueLike, FlatValueLike]],
    default: FlatValueLike | None = None,
    priority: bool = False,
    assert_one_hot: bool = True,
) -> Value: ...


@overload
def one_hot_mux(
    inputs: Sequence[tuple[ValueLike, ValueLike]],
    default: ValueLike | None = None,
    priority: bool = False,
    assert_one_hot: bool = True,
) -> Value | ValueCastable: ...


def one_hot_mux(
    inputs: Sequence[tuple[ValueLike, ValueLike]],
    default: ValueLike | None = None,
    priority: bool = False,
    assert_one_hot: bool = False,
) -> Value | ValueCastable:
    """One-hot multiplexer.

    Takes n input values and n one-hot select signals and outputs the value corresponding to the set select signal.

    Parameters
    ----------
    inputs : Sequence[tuple[ValueLike, ValueLike]]
        Sequence of tuples, where each tuple contains a select signal and a corresponding value.
    default: ValueLike, optional
        Default value to output if no select signal is set. If not provided, when no select signal is set, the output
        is undefined.
    priority : bool, default False
        If True, the output corresponds to the lowest entry with set select signal.
        If False, the output is undefined if multiple select signals are set.
    assert_one_hot : bool, default False
        If True, an assertion is added that checks if undefined output is produced.
    """
    inputs = list(inputs)
    select = Cat(Value.cast(sel).bool() for sel, _ in inputs)
    data = [val for _, val in inputs]

    if not inputs and default is None:
        raise ValueError("No inputs provided to one_hot_mux")

    if default is None and assert_one_hot:
        top_assertion(
            select.any(),
            "Select signal must be one-hot, but no bits are set",
            src_loc=1,
        )

    select_first = extract_lowest_set_bit(select)
    select_one_hot = select_first if priority else select

    if not priority and assert_one_hot:
        top_assertion(
            select == select_first,
            "Select signal must be one-hot with priority=False, select: {:b}",
            select,
            src_loc=1,
        )

    all_sel = select_one_hot if default is None else Cat(select_one_hot, ~select.any())
    shape_cast, all_data = _uniformize_values(data if default is None else data + [default])

    if len(all_data) == 1:
        return shape_cast(all_data[0])

    return shape_cast(or_value(*(Mux(all_sel[i], all_data[i], C(0, 0)) for i in range(len(all_data)))))


def extract_lowest_set_bit(value: Value) -> Value:
    """
    Extracts the least significant set bit from the input value.
    If no bits are set, returns ``0``.
    For example ``0b010100`` -> ``0b000100``.
    Same as: ``(1 << count_trailing_zeros(value))[: len(value)]``.
    """
    return (value & -value)[: len(value)]


def clear_lowest_set_bit(value: Value) -> Value:
    """
    Clears the least significant set bit from the input value.
    If no bits are set, returns ``0``.
    For example ``0b110100`` -> ``0b110000``.
    Same as: ``value & ~extract_lowest_set_bit(value)``
    """
    return (value & (value - 1))[: len(value)]


def mask_from_first_set_bit(value: Value) -> Value:
    """
    Generates a mask from the least significant set bit (inclusive) in the input value upto its length.
    For example ``0b010100`` -> ``0b111100``.
    Same as: ``(-1 << count_trailing_zeros(value))[: len(value)]``.
    """
    return (value | -value)[: len(value)]


def mask_after_first_set_bit(value: Value) -> Value:
    """
    Generates a mask from the least significant set bit (exclusive) in the input value upto its length.
    For example ``0b010100`` -> ``0b111000``.
    """
    return (mask_from_first_set_bit(value) << 1)[: len(value)]


def mask_until_first_set_bit(value: Value) -> Value:
    """
    Generates a mask from the 0-th bit upto the least significant set bit in the input (inclusive).
    For example ``0b010100`` -> ``0b000111``.
    """
    return ~mask_after_first_set_bit(value)


def mask_before_first_set_bit(value: Value) -> Value:
    """
    Generates a mask from the 0-th bit upto the least significant set bit in the input (exclusive).
    For example ``0b010100`` -> ``0b000011``.
    Same as: ``extract_lowest_set_bit(value) - 1``.
    """
    return ~mask_from_first_set_bit(value)


def top_module(m: ModuleLike) -> Module:
    """Returns a top-level module, unaffected by condition contexts.

    Intended use: efficient combinational assignments which work with both
    ``TModule`` and plain ``Module``.
    """
    # This hack allows this function to work with both Module and TModule
    try:
        return m.submodules._top_module
    except AttributeError:
        m.submodules._top_module = Module()
        return m.submodules._top_module


@overload
def to_signal[T: ValueCastable](m: ModuleLike, value: T) -> T: ...


@overload
def to_signal(m: ModuleLike, value: FlatValueLike) -> Signal: ...


def to_signal(m: ModuleLike, value: ValueLike) -> Signal | ValueCastable:
    """Creates a Signal and immediately assigns it a value.

    Use to avoid expression duplication without a large increase in code size.

    Parameters
    ----------
    m : ModuleLike
        The module where the signal assignment will be performed.
    value : ValueLike
        The value to be assigned to a ``Signal``.

    Returns
    -------
    ValueLike
        The created signal. If ``value`` is a ``ValueCastable``, a
        ``ValueCastable`` of the same type will be returned. Otherwise,
        a bare ``Signal`` is returned.

    Notes
    -----
    Uses ``top_module`` internally.
    """
    sig = Signal.like(value)
    top_m = top_module(m)
    top_m.d.comb += Value.cast(sig).eq(Value.cast(value))
    return sig
