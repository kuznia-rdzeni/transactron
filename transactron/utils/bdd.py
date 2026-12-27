import importlib
import importlib.util
from typing import TYPE_CHECKING, Literal, final

from dd import autoref, bdd as dd_bdd

from amaranth import *
from amaranth.hdl._ast import Assign, SignalKey, Slice
from amaranth.lib import wiring
from amaranth.lib.wiring import Out
from amaranth_types import ValueLike

__all__ = ["Bdd", "BddManager", "BddNetwork"]


@final
class BddManager:
    """Manager of binary decision diagrams over 1-bit Amaranth values.

    A manager owns the variables, their order and all the BDDs built from them.
    BDDs from different managers can't be combined.
    """

    def __init__(self, *, backend: Literal["python", "cudd"] | None = None, dynamic_reordering: bool = False):
        """
        Parameters
        ----------
        backend : "python" or "cudd", optional
            The `dd` backend used. By default, CUDD is used if available.
            The backends can reorder variables differently, so circuits
            generated from the BDDs can depend on the backend.
        dynamic_reordering : bool
            If set, variables are reordered automatically when the BDDs grow
            large. Has no effect with the "python" backend.
        """
        if backend is None:
            backend = "cudd" if importlib.util.find_spec("dd.cudd") is not None else "python"
        self._backend = backend
        if backend == "cudd":
            # `dd.cudd` is untyped, and its objects are typed as their `dd.autoref` counterparts.
            # This is a lie, but both backends implement the interface specified in `dd._abc`.
            self._bdd: autoref.BDD = importlib.import_module("dd.cudd").BDD()
        else:
            self._bdd = autoref.BDD()
        # dynamic reordering in the "python" backend sifts variables in a hash-randomized order,
        # so circuits generated from the BDDs would differ between runs
        self._bdd.configure(reordering=dynamic_reordering and backend == "cudd")
        self._var_keys: dict[tuple[str, SignalKey, int] | tuple[str, int], str] = {}
        self._values: dict[str, Value] = {}
        self._var_order: dict[str, int] = {}

    @property
    def true(self) -> "Bdd":
        return Bdd(self, self._bdd.true)

    @property
    def false(self) -> "Bdd":
        return Bdd(self, self._bdd.false)

    def var(self, value: ValueLike) -> "Bdd":
        """Returns the BDD variable for a 1-bit value.

        The same signal bit always gives the same variable. Other values are
        identified by object identity.

        Parameters
        ----------
        value : ValueLike
            A 1-bit value.
        """
        value = Value.cast(value)
        if len(value) != 1:
            raise TypeError(f"BDD variable must be 1-bit, got {value!r}")
        if isinstance(value, Signal):
            key = ("bit", SignalKey(value), 0)
        elif isinstance(value, Slice) and isinstance(value.value, Signal):
            key = ("bit", SignalKey(value.value), value.start)
        else:
            key = ("id", id(value))
        if key not in self._var_keys:
            name = f"v{len(self._var_keys)}"
            self._bdd.declare(name)
            self._var_keys[key] = name
            self._values[name] = value
            self._var_order[name] = len(self._var_order)
        return Bdd(self, self._bdd.var(self._var_keys[key]))

    def reorder(self):
        """Reorders the variables to reduce the total size of the BDDs.

        Existing BDDs remain valid.
        """

        def size() -> int:
            if self._backend == "python":
                self._bdd.collect_garbage()
            return len(self._bdd)

        if len(self._var_order) < 2:
            return
        # sifting is repeated while it reduces the size
        while True:
            old_size = size()
            if self._backend == "python":
                # `dd`'s `reorder` sifts variables in a hash-randomized order, so results
                # would differ between runs; sift them in creation order instead.
                table = self._bdd._bdd
                levels = table._levels()
                for name in sorted(table.vars, key=self._var_order.__getitem__):
                    dd_bdd._reorder_var(table, name, levels)
            else:
                self._bdd.reorder()
            if size() >= old_size:
                break

    def _wrap(self, other: "Bdd | bool") -> autoref.Function:
        if isinstance(other, bool):
            return self._bdd.true if other else self._bdd.false
        if not isinstance(other, Bdd):
            raise TypeError(f"Expected a Bdd or bool, got {other!r}")
        if other.manager is not self:
            raise ValueError("BDDs from different managers can't be combined")
        return other._f

    def _var_name(self, var: "Bdd") -> str:
        name = var._f.var
        if var.manager is not self or name is None or var._f != self._bdd.var(name):
            raise ValueError(f"{var!r} is not a variable")
        return name


@final
class Bdd:
    """A boolean function represented as a binary decision diagram.

    BDDs are created by a `BddManager`. Unlike Amaranth values, `==` compares
    the functions and returns a `bool`; equivalent functions are equal and have
    equal hashes. Likewise, `<=` decides if one function implies the other.
    """

    __slots__ = ("_f", "manager")

    manager: BddManager

    def __init__(self, manager: BddManager, f: autoref.Function):
        self.manager = manager
        self._f = f

    def __and__(self, other: "Bdd | bool") -> "Bdd":
        other_f = self.manager._wrap(other)
        return Bdd(self.manager, self._f & other_f)

    __rand__ = __and__

    def __or__(self, other: "Bdd | bool") -> "Bdd":
        other_f = self.manager._wrap(other)
        return Bdd(self.manager, self._f | other_f)

    __ror__ = __or__

    def __xor__(self, other: "Bdd | bool") -> "Bdd":
        other_f = self.manager._wrap(other)
        return Bdd(self.manager, self.manager._bdd.apply("xor", self._f, other_f))

    __rxor__ = __xor__

    def __invert__(self) -> "Bdd":
        return Bdd(self.manager, ~self._f)

    def implies(self, other: "Bdd | bool") -> "Bdd":
        """Returns the implication from this function to `other`."""
        other_f = self.manager._wrap(other)
        return Bdd(self.manager, ~self._f | other_f)

    def ite(self, then: "Bdd | bool", else_: "Bdd | bool") -> "Bdd":
        """Returns `then` where this function is true, `else_` otherwise."""
        manager = self.manager
        then_f, else_f = manager._wrap(then), manager._wrap(else_)
        return Bdd(manager, manager._bdd.ite(self._f, then_f, else_f))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Bdd):
            return NotImplemented
        return self.manager is other.manager and self._f == other._f

    def __le__(self, other: "Bdd | bool") -> bool:
        return self._f <= self.manager._wrap(other)

    def __lt__(self, other: "Bdd | bool") -> bool:
        return self._f < self.manager._wrap(other)

    def __ge__(self, other: "Bdd | bool") -> bool:
        return self.manager._wrap(other) <= self._f

    def __gt__(self, other: "Bdd | bool") -> bool:
        return self.manager._wrap(other) < self._f

    def __hash__(self) -> int:
        return hash(self._f)

    def __bool__(self) -> bool:
        raise TypeError("A Bdd can't be used as a bool; use `is_true` or `is_false`")

    def __repr__(self) -> str:
        return f"Bdd({self.manager._bdd.to_expr(self._f)})"

    @property
    def is_true(self) -> bool:
        return self._f == self.manager._bdd.true

    @property
    def is_false(self) -> bool:
        return self._f == self.manager._bdd.false

    @property
    def size(self) -> int:
        """The number of nodes of the diagram."""
        return self._f.dag_size

    @property
    def support(self) -> list["Bdd"]:
        """The variables this function depends on, in creation order."""
        manager = self.manager
        names = sorted(manager._bdd.support(self._f), key=manager._var_order.__getitem__)
        return [Bdd(manager, manager._bdd.var(name)) for name in names]

    def pick(self) -> list[tuple[Value, bool]] | None:
        """Returns an assignment of the support variables satisfying this function, or `None`."""
        manager = self.manager
        assignment = manager._bdd.pick(self._f)
        if assignment is None:
            return None
        names = sorted(assignment, key=manager._var_order.__getitem__)
        return [(manager._values[name], bool(assignment[name])) for name in names]

    def cofactor(self, var: "Bdd", value: bool) -> "Bdd":
        """Returns this function with the variable `var` set to `value`."""
        manager = self.manager
        name = manager._var_name(var)
        return Bdd(manager, manager._bdd.let({name: value}, self._f))

    def exists(self, *vars: "Bdd") -> "Bdd":
        """Existentially quantifies the variables `vars`."""
        manager = self.manager
        names = [manager._var_name(var) for var in vars]
        return Bdd(manager, manager._bdd.exist(names, self._f))

    def forall(self, *vars: "Bdd") -> "Bdd":
        """Universally quantifies the variables `vars`."""
        manager = self.manager
        names = [manager._var_name(var) for var in vars]
        return Bdd(manager, manager._bdd.forall(names, self._f))

    def restrict(self, care: "Bdd") -> "Bdd":
        """Simplifies this function using a care set.

        The result is equal to this function wherever `care` is true, and is
        arbitrary elsewhere. It is usually smaller than this function.

        Parameters
        ----------
        care : Bdd
            The care set.
        """
        manager = self.manager
        return Bdd(manager, _restrict(manager._bdd, self._f, manager._wrap(care), {}))


def _cofactors(f: autoref.Function, var: str) -> tuple[autoref.Function, autoref.Function]:
    """Cofactors of `f` w.r.t. `var`, which is not below the top variable of `f`."""
    if f.var != var:
        return f, f
    low, high = f.low, f.high
    assert low is not None and high is not None
    if f.negated:
        return ~low, ~high
    return low, high


def _top_var(f: autoref.Function, care: autoref.Function) -> str:
    if f.var is None:
        assert care.var is not None
        return care.var
    if care.var is None or f.level <= care.level:
        return f.var
    return care.var


def _restrict(
    bdd: autoref.BDD,
    f: autoref.Function,
    care: autoref.Function,
    memo: dict[tuple[autoref.Function, autoref.Function], autoref.Function],
) -> autoref.Function:
    """Restrict [1]_ with two-sided sibling matching (`tsm_td` in [2]_); smaller results than `dd.cudd.restrict`.

    References
    ----------
    .. [1] O. Coudert, C. Berthet, J. C. Madre, "Verification of synchronous sequential machines
       based on symbolic execution", Automatic Verification Methods for Finite State Systems,
       LNCS 407, Springer, 1989.
    .. [2] T. R. Shiple, R. Hojati, A. L. Sangiovanni-Vincentelli, R. K. Brayton, "Heuristic
       minimization of BDDs using don't cares", DAC 1994.
    """
    if care == bdd.false:
        return bdd.false
    if care == bdd.true:
        return f
    f = f & care
    if f == bdd.false:
        return bdd.false
    if f == care:
        return bdd.true
    key = (f, care)
    if key in memo:
        return memo[key]
    var = _top_var(f, care)
    f0, f1 = _cofactors(f, var)
    c0, c1 = _cofactors(care, var)
    if c0 == bdd.false:
        result = _restrict(bdd, f1, c1, memo)
    elif c1 == bdd.false:
        result = _restrict(bdd, f0, c0, memo)
    elif (bdd.apply("xor", f0, f1) & c0 & c1) == bdd.false:
        result = _restrict(bdd, (f0 & c0) | (f1 & c1), c0 | c1, memo)
    else:
        result = bdd.ite(bdd.var(var), _restrict(bdd, f1, c1, memo), _restrict(bdd, f0, c0, memo))
    memo[key] = result
    return result


class BddNetwork(wiring.Component):
    """Circuit computing BDDs.

    The size of the circuit is linear in the size of the diagrams.

    Attributes
    ----------
    <name> : Signal, out
        Output computing the function given as the keyword argument `name`.
    """

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Value: ...

    def __init__(self, **functions: Bdd):
        """
        Parameters
        ----------
        **functions : Bdd
            The functions to compute. All must come from one manager.
            The names must be valid public attribute names which are not
            used by `Component`, e.g. `signature` or `elaborate`.
        """
        managers = {id(f.manager): f.manager for f in functions.values()}
        if len(managers) > 1:
            raise ValueError("All outputs of a BddNetwork must come from one manager")
        super().__init__({name: Out(1) for name in functions})
        # The circuit is built here, so that the BDDs are not kept: elaborated designs contain
        # reference cycles, and `dd` complains when its manager is collected in a cycle with live nodes.
        self._assigns: list[Assign] = []
        if not managers:
            return
        manager = next(iter(managers.values()))

        def regular(f: autoref.Function) -> autoref.Function:
            return ~f if f.negated else f

        uses: dict[autoref.Function, int] = {}

        def count(f: autoref.Function):
            f = regular(f)
            if f.var is None:
                return
            assert f.low is not None and f.high is not None
            uses[f] = uses.get(f, 0) + 1
            if uses[f] == 1:
                count(f.low)
                count(f.high)

        for f in functions.values():
            count(f._f)

        # each node shared between outputs or reused within them gets its own signal,
        # so that the circuit size is linear in the size of the diagrams
        exprs: dict[autoref.Function, Value] = {}

        def expr(f: autoref.Function) -> Value:
            if f == manager._bdd.true:
                return C(1)
            if f == manager._bdd.false:
                return C(0)
            node = regular(f)
            if node not in exprs:
                assert node.var is not None and node.low is not None and node.high is not None
                node_expr = Mux(manager._values[node.var], expr(node.high), expr(node.low))
                if uses[node] > 1:
                    sig = Signal(name=f"node{len(exprs)}")
                    self._assigns.append(sig.eq(node_expr))
                    node_expr = sig
                exprs[node] = node_expr
            return ~exprs[node] if f.negated else exprs[node]

        for name, f in functions.items():
            self._assigns.append(getattr(self, name).eq(expr(f._f)))

        # `count` and `expr` are in reference cycles (recursive closures)
        uses.clear()
        exprs.clear()

    def elaborate(self, platform):
        m = Module()
        m.d.comb += self._assigns
        return m
