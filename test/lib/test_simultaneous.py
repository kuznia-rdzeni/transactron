import pytest
from itertools import product

from amaranth import *
from transactron import *
from transactron.lib.adapters import Adapter
from transactron.lib.simultaneous import *
from transactron.testing.method_mock import MethodMock
from transactron.utils import ModuleConnector
from transactron.testing import (
    SimpleTestCircuit,
    TestCaseWithSimulator,
    def_method_mock,
    TestbenchIO,
    TestbenchContext,
)


class ConditionTestCircuit(Elaboratable):
    def __init__(self, target: Method, *, nonblocking: bool, priority: bool, catchall: bool):
        self.target = target
        self.source = Method(i=[("cond1", 1), ("cond2", 1), ("cond3", 1)])
        self.nonblocking = nonblocking
        self.priority = priority
        self.catchall = catchall

    def elaborate(self, platform):
        m = TModule()

        @def_method(m, self.source, single_caller=True)
        def _(cond1, cond2, cond3):
            with condition(m, nonblocking=self.nonblocking, priority=self.priority) as branch:
                with branch(cond1):
                    self.target(m, cond=1)
                with branch(cond2):
                    self.target(m, cond=2)
                with branch(Cat(0, cond3)):
                    self.target(m, cond=3)
                if self.catchall:
                    with branch():
                        self.target(m, cond=0)

        return m


class TestCondition(TestCaseWithSimulator):
    @pytest.mark.parametrize("nonblocking", [False, True])
    @pytest.mark.parametrize("priority", [False, True])
    @pytest.mark.parametrize("catchall", [False, True])
    def test_condition(self, nonblocking: bool, priority: bool, catchall: bool):
        target = TestbenchIO(Adapter(i=[("cond", 2)]))

        circ = SimpleTestCircuit(
            ConditionTestCircuit(target.adapter.iface, nonblocking=nonblocking, priority=priority, catchall=catchall),
        )
        m = ModuleConnector(test_circuit=circ, target=target)

        selection: int | None

        @def_method_mock(target)
        def target_process(cond):
            @MethodMock.effect
            def eff():
                nonlocal selection
                selection = cond

        async def process(sim: TestbenchContext):
            nonlocal selection
            await sim.tick()  # TODO workaround for mocks inactive in first cycle
            for c1, c2, c3 in product([0, 1], [0, 1], [0, 1]):
                selection = None
                res = await circ.source.call_try(sim, cond1=c1, cond2=c2, cond3=c3)

                if catchall or nonblocking:
                    assert res is not None

                if res is None:
                    assert selection is None
                    assert not catchall or nonblocking
                    assert (c1, c2, c3) == (0, 0, 0)
                elif selection is None:
                    assert nonblocking
                    assert (c1, c2, c3) == (0, 0, 0)
                elif priority:
                    assert selection == c1 + 2 * c2 * (1 - c1) + 3 * c3 * (1 - c2) * (1 - c1)
                else:
                    assert selection in [c1, 2 * c2, 3 * c3]

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)


class UncalledMethodTestCircuit(Elaboratable):
    def __init__(self):
        self.sig = Signal()

    def elaborate(self, platform):
        m = TModule()

        uncalled_method = Method()
        internal_method = Method()

        @def_method(m, uncalled_method)
        def _():
            with condition(m, nonblocking=True) as branch:
                with branch(True):
                    internal_method(m)

        @def_method(m, internal_method)
        def _():
            m.d.comb += self.sig.eq(1)

        return m


class TestUncalledMethod(TestCaseWithSimulator):
    def test_uncalled_method(self):
        circ = UncalledMethodTestCircuit()

        async def process(sim: TestbenchContext):
            _, _, val = await sim.tick().sample(circ.sig)
            assert val == 0

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)


class NotRunningConditionCallingCircuit(Elaboratable):
    def __init__(self):
        self.sig = Signal()

    def elaborate(self, platform):
        m = TModule()

        cond = Method()
        called = Method()

        @def_method(m, cond)
        def _():
            with condition(m) as branch:
                with branch():
                    called(m)

        @def_method(m, called)
        def _():
            m.d.comb += self.sig.eq(1)

        with Transaction().body(m):
            with m.If(0):
                cond(m)

        return m


class TestNotRunningConditionCalling(TestCaseWithSimulator):
    def test_not_running_condition(self):
        circ = NotRunningConditionCallingCircuit()

        async def process(sim: TestbenchContext):
            _, _, val = await sim.tick().sample(circ.sig)
            assert val == 0

        with self.run_simulation(circ) as sim:
            sim.add_testbench(process)


class ConditionUnderIfTestCircuit(Elaboratable):
    def __init__(self, target: Method, *, nonblocking: bool, use_switch: bool):
        self.target = target
        self.source = Method(i=[("en", 1), ("cond", 1)])
        self.nonblocking = nonblocking
        self.use_switch = use_switch

    def elaborate(self, platform):
        m = TModule()

        def body(cond):
            with condition(m, nonblocking=self.nonblocking) as branch:
                with branch(cond):
                    self.target(m)

        @def_method(m, self.source, single_caller=True)
        def _(en, cond):
            if self.use_switch:
                with m.Switch(en):
                    with m.Case(1):
                        body(cond)
            else:
                with m.If(en):
                    body(cond)

        return m


class TestConditionUnderIf(TestCaseWithSimulator):
    @pytest.mark.parametrize("nonblocking", [False, True])
    @pytest.mark.parametrize("use_switch", [False, True])
    def test_condition_under_if(self, nonblocking: bool, use_switch: bool):
        target = TestbenchIO(Adapter(i=[]))

        circ = SimpleTestCircuit(
            ConditionUnderIfTestCircuit(target.adapter.iface, nonblocking=nonblocking, use_switch=use_switch)
        )
        m = ModuleConnector(test_circuit=circ, target=target)

        called: bool
        target_enabled: bool = True

        @def_method_mock(lambda: target, enable=lambda: target_enabled)
        def target_process():
            @MethodMock.effect
            def eff():
                nonlocal called
                called = True

        async def process(sim: TestbenchContext):
            nonlocal called, target_enabled
            await sim.tick()  # TODO workaround for mocks inactive in first cycle
            for en, cond, target_enabled in product([0, 1], [0, 1], [False, True]):
                called = False
                res = await circ.source.call_try(sim, en=en, cond=cond)

                if not en:
                    # condition is inside an inactive `If`, it must not block the method
                    assert res is not None
                    assert not called
                elif cond:
                    assert (res is not None) == target_enabled
                    assert called == target_enabled
                else:
                    assert (res is not None) == nonblocking
                    assert not called

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)


class ConditionalConditionTestCircuit(Elaboratable):
    def __init__(self, target: Method):
        self.target = target
        self.source = Method()
        self.call = Signal()
        self.cond = Signal()

    def elaborate(self, platform):
        m = TModule()

        inner = Method()

        @def_method(m, inner)
        def _():
            with condition(m) as branch:
                with branch(self.cond):
                    self.target(m)

        @def_method(m, self.source)
        def _():
            with m.If(self.call):
                inner(m)

        return m


class TestConditionalCondition(TestCaseWithSimulator):
    def test_conditional_condition(self):
        target = TestbenchIO(Adapter())
        dut = ConditionalConditionTestCircuit(target.adapter.iface)
        circ = SimpleTestCircuit(dut)
        m = ModuleConnector(test_circuit=circ, target=target)

        async def process(sim: TestbenchContext):
            for en_src, en_target, call, cond in product([False, True], repeat=4):
                circ.source.set_enable(sim, en_src)
                target.set_enable(sim, en_target)
                sim.set(dut.call, call)
                sim.set(dut.cond, cond)

                # the inactive call still locks the condition branch
                assert circ.source.get_done(sim) == (en_src and cond and en_target)
                assert target.get_done(sim) == (en_src and call and cond and en_target)

                await sim.tick()

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)
