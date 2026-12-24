import pytest
from collections.abc import Sequence
from contextlib import ExitStack
from itertools import product
from typing import Literal
from amaranth import *
from amaranth.back import rtlil
from amaranth.sim import *
from transactron.testing.method_mock import MethodMock, def_method_mock
from transactron.testing.testbenchio import TestbenchIO

import transactron.core.manager
from transactron.utils import Bdd, BddNetwork, DependencyContext, DependencyManager, ModuleConnector

from transactron.testing import SimpleTestCircuit, TestCaseWithSimulator, TestbenchContext

from transactron import *
from transactron.lib import Adapter, Connect, ConnectTrans


def empty_method(m: TModule, method: Method):
    @def_method(m, method)
    def _():
        pass


class SimultaneousDiamondTestCircuit(Elaboratable):
    def __init__(self):
        self.method_l = Method()
        self.method_r = Method()
        self.method_u = Method()
        self.method_d = Method()

    def elaborate(self, platform):
        m = TModule()

        empty_method(m, self.method_l)
        empty_method(m, self.method_r)
        empty_method(m, self.method_u)
        empty_method(m, self.method_d)

        # the only possibilities for the following are: (l, u, r) or (l, d, r)
        self.method_l.simultaneous_alternatives(self.method_u, self.method_d)
        self.method_r.simultaneous_alternatives(self.method_u, self.method_d)

        return m


class TestSimultaneousDiamond(TestCaseWithSimulator):
    def test_diamond(self):
        circ = SimpleTestCircuit(SimultaneousDiamondTestCircuit())

        async def process(sim: TestbenchContext):
            methods = {"l": circ.method_l, "r": circ.method_r, "u": circ.method_u, "d": circ.method_d}
            for i in range(1 << len(methods)):
                enables: dict[str, bool] = {}
                for k, n in enumerate(methods):
                    enables[n] = bool(i & (1 << k))
                    methods[n].set_enable(sim, enables[n])
                dones: dict[str, bool] = {}
                for n in methods:
                    dones[n] = bool(methods[n].get_done(sim))
                await sim.tick()
                for n in methods:
                    if not enables[n]:
                        assert not dones[n]
                if enables["l"] and enables["r"] and (enables["u"] or enables["d"]):
                    assert dones["l"]
                    assert dones["r"]
                    assert dones["u"] or dones["d"]
                else:
                    assert not any(dones.values())

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)


class UnsatisfiableTriangleTestCircuit(Elaboratable):
    def __init__(self):
        self.method_l = Method()
        self.method_u = Method()
        self.method_d = Method()

    def elaborate(self, platform):
        m = TModule()

        empty_method(m, self.method_l)
        empty_method(m, self.method_u)
        empty_method(m, self.method_d)

        # the following is unsatisfiable
        self.method_l.simultaneous_alternatives(self.method_u, self.method_d)
        self.method_u.simultaneous(self.method_d)

        return m


class TestUnsatisfiableTriangle(TestCaseWithSimulator):
    def test_unsatisfiable(self):
        circ = SimpleTestCircuit(UnsatisfiableTriangleTestCircuit())

        with pytest.raises(RuntimeError):
            with self.run_simulation(circ) as _:
                pass


class SimultaneousConditionalTestCircuit(Elaboratable):
    def __init__(self, use_enable: bool, deep_condition: bool):
        self.cond = Signal()
        self.method_a = Method()
        self.method_b = Method()
        self.internal_method = Method()
        self.use_enable = use_enable
        self.deep_condition = deep_condition

    def elaborate(self, platform):
        m = TModule()

        if self.deep_condition:
            internal2 = Method()

            @def_method(m, internal2)
            def _():
                with Transaction().body(m) as t:
                    self.method_b(m)

                internal2.simultaneous(t)

            @def_method(m, self.method_a)
            def _():
                if self.use_enable:
                    internal2(m, enable_call=self.cond)
                else:
                    with m.If(self.cond):
                        internal2(m)

        else:

            @def_method(m, self.method_a)
            def _():
                if self.use_enable:
                    self.method_b(m, enable_call=self.cond)
                else:
                    with m.If(self.cond):
                        self.method_b(m)

        empty_method(m, self.internal_method)
        empty_method(m, self.method_b)

        self.internal_method.simultaneous(self.method_b)

        return m


class TestSimultaneousConditional(TestCaseWithSimulator):
    @pytest.mark.parametrize("use_enable", [False, True])
    @pytest.mark.parametrize("deep_condition", [False, True])
    def test_simultaneous_conditional(self, use_enable: bool, deep_condition: bool):
        dut = SimultaneousConditionalTestCircuit(use_enable, deep_condition)
        circ = SimpleTestCircuit(dut, exclude=["method_b"])

        async def process(sim: TestbenchContext):
            for en_a, en_int, cond in product([0, 1], [0, 1], [0, 1]):
                circ.method_a.set_enable(sim, en_a)
                circ.internal_method.set_enable(sim, en_int)
                sim.set(dut.cond, cond)
                done_a = circ.method_a.get_done(sim)
                done_int = circ.internal_method.get_done(sim)
                b_run = sim.get(dut.method_b.run)

                # method_b and internal_method run together, only when method_b is called
                assert b_run == done_int == (en_a and en_int and cond)
                # the inactive call still locks internal_method
                assert done_a == (en_a and en_int)

                await sim.tick()

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)


class ConditionalConnectTestCircuit(Elaboratable):
    """Each source writes to its own `Connect`, the sink reads from all of them."""

    def __init__(self, writers: int, write_conditional: bool, read_conditional: bool):
        self.write_conds = Signal(writers)
        self.read_cond = Signal()
        self.write_runs = Signal(writers)
        self.read_runs = Signal(writers)
        self.sources = Methods(writers)
        self.sink = Method()
        self.write_conditional = write_conditional
        self.read_conditional = read_conditional

    def elaborate(self, platform):
        m = TModule()

        connects = [Connect() for _ in self.sources]
        m.submodules += connects

        for source, connect, write_cond in zip(self.sources, connects, self.write_conds):

            @def_method(m, source)
            def _():
                connect.write(m, enable_call=write_cond if self.write_conditional else C(1))

        @def_method(m, self.sink)
        def _():
            for connect in connects:
                connect.read(m, enable_call=self.read_cond if self.read_conditional else C(1))

        m.d.comb += self.write_runs.eq(Cat(connect.write.run for connect in connects))
        m.d.comb += self.read_runs.eq(Cat(connect.read.run for connect in connects))

        return m


class TestConditionalConnect(TestCaseWithSimulator):
    @pytest.mark.parametrize("writers", [1, 2])
    @pytest.mark.parametrize("write_conditional", [False, True])
    @pytest.mark.parametrize("read_conditional", [False, True])
    def test_conditional_connect(self, writers: int, write_conditional: bool, read_conditional: bool):
        dut = ConditionalConnectTestCircuit(writers, write_conditional, read_conditional)
        circ = SimpleTestCircuit(dut)

        async def process(sim: TestbenchContext):
            for en_srcs, en_sink, write_conds, read_cond in product(
                product([0, 1], repeat=writers), [0, 1], product([0, 1], repeat=writers), [0, 1]
            ):
                for source, en_src in zip(circ.sources, en_srcs):
                    source.set_enable(sim, en_src)
                circ.sink.set_enable(sim, en_sink)
                sim.set(dut.write_conds, Cat(write_conds))
                sim.set(dut.read_cond, read_cond)

                # which calls are active (unconditional calls always are)
                writes = [cond or not write_conditional for cond in write_conds]
                read = read_cond or not read_conditional
                # all transactions are merged into one group, which locks all of them
                group = all(en_srcs) and en_sink
                transfer = group and read and all(writes)

                # every write runs exactly with its read
                assert sim.get(dut.write_runs) == sim.get(dut.read_runs) == (2**writers - 1 if transfer else 0)
                # a transaction with an active call runs only if the transfer happens
                for source, write in zip(circ.sources, writes):
                    assert source.get_done(sim) == (group and (not write or transfer))
                assert circ.sink.get_done(sim) == (group and (not read or transfer))

                await sim.tick()

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)


# (transaction, transaction, first call conditional, second call conditional)
type SimultaneityEdge = tuple[int, int, bool, bool]
type Structure = Literal["independent", "elif", "switch", "nested"]

GRAPHS: dict[str, tuple[int, list[SimultaneityEdge]]] = {
    "path": (4, [(0, 1, True, False), (1, 2, True, True), (2, 3, False, True)]),
    "star": (4, [(0, 1, False, True), (0, 2, False, True), (0, 3, True, True)]),
    "multi": (3, [(0, 1, True, True), (0, 1, True, False), (1, 2, True, True), (2, 0, False, True)]),
    "complete": (
        4,
        [
            (0, 1, True, False),
            (0, 2, False, True),
            (0, 3, True, False),
            (1, 2, False, True),
            (1, 3, True, False),
            (2, 3, False, True),
        ],
    ),
    # disabling T0 because of T5 reaches T4 the long way around the cycle
    "cycle": (
        6,
        [
            (0, 5, False, True),
            (0, 1, False, False),
            (1, 2, False, False),
            (2, 3, False, False),
            (3, 4, False, False),
            (4, 0, True, False),
        ],
    ),
}


class SimultaneityGraphTestCircuit(Elaboratable):
    """Transactions connected by pairs of simultaneous methods, one called by each transaction.

    The conditional calls of a transaction are guarded by their own conditions
    (structure "independent"), form an `If`/`Elif` chain ("elif") or the cases
    of a priority `Switch` ("switch"), so that at most one is active, or are
    nested in each other ("nested"). With `via_method`, the conditional calls
    are made by a method called by the transaction.
    """

    def __init__(
        self,
        transactions: int,
        edges: list[SimultaneityEdge],
        structure: Structure = "independent",
        via_method: bool = False,
    ):
        self.transactions = transactions
        self.edges = edges
        self.structure = structure
        self.via_method = via_method
        self.ready = Signal(transactions)
        self.conds = Signal(sum(cond1 + cond2 for _, _, cond1, cond2 in edges))
        self.runs = Signal(transactions)
        self.call_runs = Signal(2 * len(edges))

    def call_conditions(self, cond_values: Sequence[int]) -> list[int]:
        """Which calls are active (in the order of `call_runs`) for the given values of `conds`."""
        values = iter(cond_values)
        conds = [next(values) if conditional else None for _, _, *ends in self.edges for conditional in ends]
        trs = [tr for tr1, tr2, _, _ in self.edges for tr in (tr1, tr2)]
        # conditions of the previous conditional calls of each transaction
        guards = [1] * self.transactions
        result = []
        for tr, cond in zip(trs, conds):
            match cond, self.structure:
                case None, _:
                    result.append(1)
                case _, "independent":
                    result.append(cond)
                case _, "elif" | "switch":
                    result.append(guards[tr] & cond)
                    guards[tr] &= 1 - cond
                case _, "nested":
                    guards[tr] &= cond
                    result.append(guards[tr])
        return result

    def elaborate(self, platform):
        m = TModule()

        conds = iter(self.conds)
        calls = [list[tuple[Method, Value | None]]() for _ in range(self.transactions)]
        methods = []
        for tr1, tr2, cond1, cond2 in self.edges:
            method1, method2 = Method(), Method()
            empty_method(m, method1)
            empty_method(m, method2)
            method1.simultaneous(method2)
            calls[tr1].append((method1, next(conds) if cond1 else None))
            calls[tr2].append((method2, next(conds) if cond2 else None))
            methods += [method1, method2]

        def call_conditional(conditional: list[tuple[Method, Value]]):
            match self.structure:
                case "independent":
                    for method, cond in conditional:
                        method(m, enable_call=cond)
                case "elif":
                    for k, (method, cond) in enumerate(conditional):
                        with m.If(cond) if k == 0 else m.Elif(cond):
                            method(m)
                case "switch":
                    with m.Switch(Cat(cond for _, cond in conditional)):
                        for k, (method, _) in enumerate(conditional):
                            # the first matching case is taken
                            with m.Case("-" * (len(conditional) - k - 1) + "1" + "-" * k):
                                method(m)
                case "nested":
                    with ExitStack() as stack:
                        for method, cond in conditional:
                            stack.enter_context(m.If(cond))
                            method(m)

        transactions = []
        for i in range(self.transactions):
            conditional = [(method, cond) for method, cond in calls[i] if cond is not None]
            wrapper = Method(name=f"W{i}") if self.via_method else None
            if wrapper is not None:

                @def_method(m, wrapper)
                def _():
                    call_conditional(conditional)

            with Transaction(name=f"T{i}").body(m, ready=self.ready[i]) as transaction:
                for method, cond in calls[i]:
                    if cond is None:
                        method(m)
                if wrapper is not None:
                    wrapper(m)
                else:
                    call_conditional(conditional)
            transactions.append(transaction)

        m.d.comb += self.runs.eq(Cat(transaction.run for transaction in transactions))
        m.d.comb += self.call_runs.eq(Cat(method.run for method in methods))

        return m


class TestSimultaneityGraph(TestCaseWithSimulator):
    # the structure matters only for graphs with transactions with multiple conditional calls
    @pytest.mark.parametrize(
        "graph, structure",
        [(graph, "independent") for graph in GRAPHS]
        + [(graph, structure) for graph in ["multi", "complete"] for structure in ["elif", "switch", "nested"]],
    )
    @pytest.mark.parametrize("via_method", [False, True])
    def test_simultaneity_graph(self, graph: str, structure: Structure, via_method: bool):
        transactions, edges = GRAPHS[graph]
        dut = SimultaneityGraphTestCircuit(transactions, edges, structure, via_method)

        def valid(enables: tuple[int, ...], conds: list[int]) -> bool:
            return all(
                (enables[tr1] and cond1) == (enables[tr2] and cond2)
                for (tr1, tr2, _, _), cond1, cond2 in zip(edges, conds[::2], conds[1::2])
            )

        async def process(sim: TestbenchContext):
            for cond_values in product([0, 1], repeat=len(dut.conds)):
                sim.set(dut.conds, Cat(cond_values))
                conds = dut.call_conditions(cond_values)

                # the greatest solution is the union of all solutions
                enables = [0] * transactions
                for candidate in product([0, 1], repeat=transactions):
                    if valid(candidate, conds):
                        enables = [a | c for a, c in zip(enables, candidate)]
                call_enables = [enables[tr] for tr1, tr2, _, _ in edges for tr in (tr1, tr2)]
                call_runs = [a and cond for a, cond in zip(call_enables, conds)]

                # all transactions form one group, which runs only if all are ready
                for unready in [None, *range(transactions)]:
                    sim.set(dut.ready, Cat(i != unready for i in range(transactions)))
                    group = unready is None
                    assert sim.get(dut.runs) == (Const.cast(Cat(enables)).value if group else 0)
                    assert sim.get(dut.call_runs) == (Const.cast(Cat(call_runs)).value if group else 0)
                    await sim.tick()

        with self.run_simulation(dut) as sim:
            sim.add_testbench(process)


class TestExclusiveCallsSimplify:
    def test_exclusive_calls_simplify(self, monkeypatch: pytest.MonkeyPatch):
        sizes = []

        def network(**functions: Bdd) -> BddNetwork:
            sizes.append(sum(f.size for f in functions.values()))
            return BddNetwork(**functions)

        monkeypatch.setattr(transactron.core.manager, "BddNetwork", network)
        structure: Structure
        for structure in ("elif", "independent"):
            Fragment.get(
                TransactronContextElaboratable(lambda: SimultaneityGraphTestCircuit(*GRAPHS["multi"], structure)), None
            )

        # the transaction enables are the same functions of the call enables, but exclusivity of the enables
        # is known for "elif" and allows to simplify them
        elif_size, independent_size = sizes
        assert elif_size < independent_size


class TestDeterministicGeneration:
    @pytest.mark.parametrize("graph", GRAPHS)
    def test_deterministic_generation(self, graph: str):
        def generate() -> str:
            dut = SimultaneityGraphTestCircuit(*GRAPHS[graph])
            with DependencyContext(DependencyManager()):
                fragment = Fragment.get(TransactronContextElaboratable(dut), None)
                return rtlil.convert(fragment, ports=[dut.ready, dut.conds, dut.runs, dut.call_runs])

        assert len({generate() for _ in range(10)}) == 1


class HelperConnect(Elaboratable):
    def __init__(self, source: Method, target: Method, ready: Signal, data: int):
        self.source = source
        self.target = target
        self.ready = ready
        self.data = data

    def elaborate(self, platform):
        m = TModule()

        with Transaction().body(m, ready=self.ready):
            self.target(m, self.data ^ self.source(m).data)

        return m


class TransitivityTestCircuit(Elaboratable):
    def __init__(self, target: Method, req1: Signal, req2: Signal):
        self.source1 = Method(i=[("data", 2)])
        self.source2 = Method(i=[("data", 2)])
        self.target = target
        self.req1 = req1
        self.req2 = req2

    def elaborate(self, platform):
        m = TModule()

        m.submodules.c1 = c1 = Connect([("data", 2)])
        m.submodules.c2 = c2 = Connect([("data", 2)])
        self.source1.provide(c1.write)
        self.source2.provide(c1.write)
        m.submodules.ct = ConnectTrans.create(c2.read, self.target)
        m.submodules.hc1 = HelperConnect(c1.read, c2.write, self.req1, 1)
        m.submodules.hc2 = HelperConnect(c1.read, c2.write, self.req2, 2)

        return m


class TestTransitivity(TestCaseWithSimulator):
    def test_transitivity(self):
        target = TestbenchIO(Adapter(i=[("data", 2)]))
        req1 = Signal()
        req2 = Signal()

        circ = SimpleTestCircuit(TransitivityTestCircuit(target.adapter.iface, req1, req2))
        m = ModuleConnector(test_circuit=circ, target=target)

        result: int | None

        @def_method_mock(target)
        def target_process(data: int):
            @MethodMock.effect
            def eff():
                nonlocal result
                result = data

        async def process(sim: TestbenchContext):
            nonlocal result
            for source, data, reqv1, reqv2 in product([circ.source1, circ.source2], [0, 1, 2, 3], [0, 1], [0, 1]):
                result = None
                sim.set(req1, reqv1)
                sim.set(req2, reqv2)
                call_result = await source.call_try(sim, data=data)

                if not reqv1 and not reqv2:
                    assert call_result is None
                    assert result is None
                else:
                    assert call_result is not None
                    possibles = reqv1 * [data ^ 1] + reqv2 * [data ^ 2]
                    assert result in possibles

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)


class UncalledConditionalConnectTestCircuit(Elaboratable):
    def __init__(self):
        self.cond = Signal()
        self.sink = Method(o=[("data", 2)])

    def elaborate(self, platform):
        m = TModule()

        m.submodules.connect = connect = Connect([("data", 2)])

        uncalled = Method()

        @def_method(m, uncalled)
        def _():
            with m.If(self.cond):
                connect.write(m, data=1)

        @def_method(m, self.sink)
        def _():
            return connect.read(m)

        return m


class TestUncalledConditionalConnect(TestCaseWithSimulator):
    def test_uncalled_conditional_connect(self):
        dut = UncalledConditionalConnectTestCircuit()
        circ = SimpleTestCircuit(dut)

        async def process(sim: TestbenchContext):
            circ.sink.enable(sim)
            for cond in [0, 1]:
                sim.set(dut.cond, cond)
                # the write is in a method which is never called, so the read can't run
                assert not circ.sink.get_done(sim)
                await sim.tick()

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)
