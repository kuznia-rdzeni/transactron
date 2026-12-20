import gc
import importlib
import itertools
import random
import sys
from collections.abc import Callable, Sequence
from typing import Literal

import pytest
from amaranth import *

from transactron.testing import TestCaseWithSimulator, TestbenchContext
from transactron.utils import Bdd, BddManager, BddNetwork


def cudd_available() -> bool:
    try:
        importlib.import_module("dd.cudd")
        return True
    except ImportError:
        return False


backends = pytest.mark.parametrize(
    "backend",
    ["python", pytest.param("cudd", marks=pytest.mark.skipif(not cudd_available(), reason="dd.cudd not available"))],
)

Assignment = tuple[bool, ...]


def evaluate(f: Bdd, variables: Sequence[Bdd], assignment: Assignment) -> bool:
    for var, value in zip(variables, assignment):
        f = f.cofactor(var, value)
    assert f.is_true or f.is_false
    return f.is_true


def truth_table(f: Bdd, variables: Sequence[Bdd]) -> list[bool]:
    return [evaluate(f, variables, a) for a in itertools.product([False, True], repeat=len(variables))]


def random_formula(
    rng: random.Random, variables: Sequence[Bdd], depth: int
) -> tuple[Bdd, Callable[[Assignment], bool]]:
    """Returns a random BDD and a Python function computing the same."""
    if depth == 0 or rng.random() < 0.2:
        i = rng.randrange(len(variables))
        return variables[i], lambda a: a[i]
    match rng.choice(["&", "|", "^", "~", "ite", "const"]):
        case "~":
            f, ff = random_formula(rng, variables, depth - 1)
            return ~f, lambda a: not ff(a)
        case "ite":
            (c, fc), (t, ft), (e, fe) = (random_formula(rng, variables, depth - 1) for _ in range(3))
            return c.ite(t, e), lambda a: ft(a) if fc(a) else fe(a)
        case "const":
            value = rng.random() < 0.5
            f, ff = random_formula(rng, variables, depth - 1)
            return f & value, lambda a: ff(a) and value
        case op:
            (f, ff), (g, fg) = (random_formula(rng, variables, depth - 1) for _ in range(2))
            if op == "&":
                return f & g, lambda a: ff(a) and fg(a)
            if op == "|":
                return f | g, lambda a: ff(a) or fg(a)
            return f ^ g, lambda a: ff(a) != fg(a)


def flip(a: Assignment, j: int, v: bool) -> Assignment:
    return a[:j] + (v,) + a[j + 1 :]


def pairs_equal(mgr: BddManager, n: int) -> Bdd:
    """Equality of `n` pairs of variables, with all first variables of pairs created first."""
    xs = [mgr.var(Signal(name=f"x{i}")) for i in range(n)]
    ys = [mgr.var(Signal(name=f"y{i}")) for i in range(n)]
    f = mgr.true
    for x, y in zip(xs, ys):
        f &= ~(x ^ y)
    return f


def assignments(n: int):
    return list(itertools.product([False, True], repeat=n))


class TestBdd:
    @backends
    @pytest.mark.parametrize("seed", range(10))
    def test_operations(self, backend: Literal["python", "cudd"], seed: int):
        rng = random.Random(seed)
        mgr = BddManager(backend=backend)
        signals = [Signal(name=f"x{i}") for i in range(5)]
        variables = [mgr.var(s) for s in signals]
        f, ff = random_formula(rng, variables, 5)
        g, fg = random_formula(rng, variables, 5)

        assert truth_table(f, variables) == [ff(a) for a in assignments(5)]
        assert truth_table(g, variables) == [fg(a) for a in assignments(5)]
        assert (f <= g) == all(fg(a) for a in assignments(5) if ff(a))
        assert (f < g) == (f <= g and f != g)
        assert (f >= g) == (g <= f)
        assert (f > g) == (g < f)
        assert (True <= f) == f.is_true
        assert (f <= False) == f.is_false
        assert f.is_false == (not any(ff(a) for a in assignments(5)))
        assert f.is_true == all(ff(a) for a in assignments(5))

        i = rng.randrange(5)
        assert truth_table(f.exists(variables[i]), variables) == [
            ff(flip(a, i, False)) or ff(flip(a, i, True)) for a in assignments(5)
        ]
        assert truth_table(f.forall(variables[i]), variables) == [
            ff(flip(a, i, False)) and ff(flip(a, i, True)) for a in assignments(5)
        ]

        support = [j for j in range(5) if any(ff(flip(a, j, False)) != ff(flip(a, j, True)) for a in assignments(5))]
        assert f.support == [variables[j] for j in support]

        picked = f.pick()
        if f.is_false:
            assert picked is None
        else:
            assert picked is not None
            partial = {next(j for j, s in enumerate(signals) if s is value): v for value, v in picked}
            # every completion of the picked assignment satisfies f
            assert all(ff(a) for a in assignments(5) if all(a[j] == v for j, v in partial.items()))

    @backends
    @pytest.mark.parametrize("seed", range(10))
    def test_canonicity(self, backend: Literal["python", "cudd"], seed: int):
        rng = random.Random(seed)
        mgr = BddManager(backend=backend)
        variables = [mgr.var(Signal(name=f"x{i}")) for i in range(5)]
        f, _ = random_formula(rng, variables, 4)
        g, _ = random_formula(rng, variables, 4)
        h, _ = random_formula(rng, variables, 4)

        for x, y in [
            (f & (g | h), (f & g) | (f & h)),
            (~(f & g), ~f | ~g),
            (f ^ g ^ g, f),
            (f.ite(g, h), (f & g) | (~f & h)),
            (f.implies(g), ~f | g),
        ]:
            assert x == y
            assert hash(x) == hash(y)
        assert (f == ~f) is False

    @backends
    @pytest.mark.parametrize("seed", range(10))
    def test_restrict(self, backend: Literal["python", "cudd"], seed: int):
        rng = random.Random(seed)
        mgr = BddManager(backend=backend)
        variables = [mgr.var(Signal(name=f"x{i}")) for i in range(6)]
        f, ff = random_formula(rng, variables, 5)
        care, fcare = random_formula(rng, variables, 4)
        r = f.restrict(care)
        table = truth_table(r, variables)
        assert all(table[k] == ff(a) for k, a in enumerate(assignments(6)) if fcare(a))

    @backends
    def test_restrict_simplifies(self, backend: Literal["python", "cudd"]):
        mgr = BddManager(backend=backend)
        a, b, c = (mgr.var(Signal(name=n)) for n in "abc")
        # a and b never both true
        f = (a & c) | (b & ~c) | (a & b)
        r = f.restrict(~(a & b))
        assert (r & ~(a & b)) == (f & ~(a & b))
        assert r.size < f.size
        # only a matters if a implies b
        assert (a & b).restrict(a.ite(b, True)) == a

    @backends
    @pytest.mark.parametrize("seed", range(5))
    def test_reorder(self, backend: Literal["python", "cudd"], seed: int):
        rng = random.Random(seed)
        mgr = BddManager(backend=backend)
        variables = [mgr.var(Signal(name=f"x{i}")) for i in range(6)]
        functions = [random_formula(rng, variables, 5) for _ in range(5)]
        mgr.reorder()
        for f, ff in functions:
            assert truth_table(f, variables) == [ff(a) for a in assignments(6)]

    @backends
    def test_reorder_reduces(self, backend: Literal["python", "cudd"]):
        mgr = BddManager(backend=backend)
        f = pairs_equal(mgr, 8)
        # exponential with all x before all y, linear with pairs interleaved
        assert f.size > 256
        mgr.reorder()
        assert f.size <= 3 * 8 + 1

    @pytest.mark.skipif(not cudd_available(), reason="dd.cudd not available")
    def test_dynamic_reordering(self):
        f = pairs_equal(BddManager(backend="cudd", dynamic_reordering=True), 20)
        # over 2 million nodes with all x before all y
        assert f.size < 1000

    @backends
    @pytest.mark.parametrize("nvars", range(3))
    def test_reorder_few_vars(self, backend: Literal["python", "cudd"], nvars: int):
        mgr = BddManager(backend=backend)
        f = mgr.true
        for _ in range(nvars):
            f &= mgr.var(Signal())
        mgr.reorder()
        assert f.size == nvars + 1

    def test_errors(self):
        mgr = BddManager()
        other = BddManager()
        x = mgr.var(Signal())
        with pytest.raises(TypeError):
            mgr.var(Signal(2))
        with pytest.raises(TypeError):
            bool(x)
        with pytest.raises(ValueError):
            _ = x & other.var(Signal())
        with pytest.raises(ValueError):
            (x & mgr.var(Signal())).exists(~x)
        assert (x & True) == x
        assert (x | True).is_true

    def test_variable_identity(self):
        mgr = BddManager()
        s = Signal()
        t = Signal(3)
        assert mgr.var(s) == mgr.var(s)
        assert mgr.var(s) == mgr.var(s[0])
        assert mgr.var(t[1]) == mgr.var(t[1])
        assert mgr.var(t[1]) != mgr.var(t[2])
        e = t.any()
        assert mgr.var(e) == mgr.var(e)
        assert mgr.var(t.any()) != mgr.var(t.any())

    @backends
    def test_network_in_cycle(self, backend: Literal["python", "cudd"]):
        # `dd` complains when its manager is collected in a reference cycle with live nodes
        class Circuit(Elaboratable):
            def __init__(self):
                self.cycle = self

            def elaborate(self, platform):
                m = Module()
                mgr = BddManager(backend=backend)
                x, y = mgr.var(Signal()), mgr.var(Signal())
                m.submodules.net = net = BddNetwork(out=x & y)
                m.d.comb += Signal().eq(net.out)
                return m

        circuit = Circuit()
        Fragment.get(circuit, None)
        del circuit
        unraisable = []
        hook, sys.unraisablehook = sys.unraisablehook, unraisable.append
        try:
            gc.collect()
        finally:
            sys.unraisablehook = hook
        assert not unraisable


class TestBddSimulation(TestCaseWithSimulator):
    @pytest.mark.parametrize("seed", range(5))
    def test_network(self, seed: int):
        rng = random.Random(seed)
        mgr = BddManager()
        signals = [Signal(name=f"x{i}") for i in range(6)]
        variables = [mgr.var(s) for s in signals]
        functions = [random_formula(rng, variables, 6) for _ in range(4)]
        functions.append((mgr.true, lambda a: True))
        functions.append((~variables[0], lambda a: not a[0]))

        net = BddNetwork(**{f"out{i}": f for i, (f, _) in enumerate(functions)})
        outs = [getattr(net, f"out{i}") for i in range(len(functions))]
        m = Module()
        m.submodules.net = net

        async def process(sim: TestbenchContext):
            for assignment in assignments(len(signals)):
                for s, v in zip(signals, assignment):
                    sim.set(s, v)
                for out, (_, ff) in zip(outs, functions):
                    assert sim.get(out) == ff(assignment)

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)

    def test_network_deep(self):
        # parity has a node per level, each used by both branches of the level above
        rng = random.Random(0)
        mgr = BddManager()
        signals = [Signal(name=f"x{i}") for i in range(24)]
        parity = mgr.false
        for s in signals:
            parity ^= mgr.var(s)

        net = BddNetwork(parity=parity)
        out = net.parity
        m = Module()
        m.submodules.net = net

        async def process(sim: TestbenchContext):
            for _ in range(20):
                values = [rng.randrange(2) for _ in signals]
                for s, v in zip(signals, values):
                    sim.set(s, v)
                assert sim.get(out) == sum(values) % 2

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)
