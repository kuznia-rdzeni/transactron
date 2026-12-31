import random
from amaranth import *
from amaranth.sim import *
from amaranth.lib.data import StructLayout
import pytest

from transactron import *
from transactron.testing import TestCaseWithSimulator, TestbenchContext, SimpleTestCircuit, TestbenchIO
from transactron.utils import UniformObject
from transactron.testing.method_mock import MethodMock, def_method_mock, def_method_mocks
from transactron.lib import *

from test.src_loc import find_src_loc_re


class SimpleMethodMockTestCircuit(Elaboratable):
    method: Required[Method]
    wrapper: Provided[Method]

    def __init__(self, width: int):
        self.method = Method(i=StructLayout({"input": width}), o=StructLayout({"output": width}))
        self.wrapper = Method(i=StructLayout({"input": width}), o=StructLayout({"output": width}))

    def elaborate(self, platform):
        m = TModule()

        @def_method(m, self.wrapper)
        def _(input):
            return {"output": self.method(m, input).output + 1}

        return m


class DerivedMethodMockTestCircuit(SimpleMethodMockTestCircuit):
    pass


class MroTestBase:
    method: int
    wrapper: int


class MroMethodMockTestCircuit(SimpleMethodMockTestCircuit, MroTestBase):  # type: ignore
    pass


@pytest.mark.parametrize(
    "test_circuit", [SimpleMethodMockTestCircuit, DerivedMethodMockTestCircuit, MroMethodMockTestCircuit]
)
class TestMethodMock(TestCaseWithSimulator):
    async def process(self, sim: TestbenchContext):
        for _ in range(20):
            val = random.randrange(2**self.width)
            ret = await self.dut.wrapper.call(sim, input=val)
            assert ret.output == (val + 2) % 2**self.width

    @def_method_mock(lambda self: self.dut.method, enable=lambda _: bool(random.randint(0, 1)))
    def method_mock(self, input):
        return {"output": input + 1}

    def test_method_mock_simple(self, test_circuit):
        random.seed(42)
        self.width = 4
        self.dut = SimpleTestCircuit(test_circuit(self.width))

        with self.run_simulation(self.dut) as sim:
            sim.add_testbench(self.process)

    def test_method_mock_exclude(self, test_circuit):
        self.dut = SimpleTestCircuit(test_circuit(1), exclude={"wrapper"})

        assert not hasattr(self.dut, "wrapper")

        with self.run_simulation(self.dut):
            pass


class ReverseMethodMockTestCircuit(Elaboratable):
    def __init__(self, width):
        self.method = Method(i=StructLayout({"input": width}), o=StructLayout({"output": width}))

    def elaborate(self, platform):
        m = TModule()

        @def_method(m, self.method)
        def _(input):
            return input + 1

        return m


class TestReverseMethodMock(TestCaseWithSimulator):
    async def active(self, sim: TestbenchContext):
        for _ in range(10):
            await sim.tick()

    @def_method_mock(lambda self: self.m.method, enable=lambda _: bool(random.randint(0, 1)))
    def method_mock(self, output: int):
        input = random.randrange(0, 2**self.width)

        @MethodMock.effect
        def _():
            assert output == (input + 1) % 2**self.width

        return {"input": input}

    def test_reverse_method_mock(self):
        random.seed(42)
        self.width = 4
        self.m = SimpleTestCircuit(ReverseMethodMockTestCircuit(self.width))
        self.accepted_val = 0
        with self.run_simulation(self.m) as sim:
            sim.add_testbench(self.active)


class SimpleMethodMocksTestCircuit(Elaboratable):
    method: Required[Methods]
    wrapper: Provided[Methods]

    def __init__(self, count: int, width: int):
        self.method = Methods(count, i=StructLayout({"input": width}), o=StructLayout({"output": width}))
        self.wrapper = Methods(count, i=StructLayout({"input": width}), o=StructLayout({"output": width}))

    def elaborate(self, platform):
        m = TModule()

        @def_methods(m, self.wrapper)
        def _(k, input):
            return {"output": self.method[k](m, input).output + k}

        return m


class TestMethodMocks(TestCaseWithSimulator):
    def make_process(self, k: int):
        async def process(sim: TestbenchContext):
            for _ in range(20):
                val = random.randrange(2**self.width)
                ret = await self.dut.wrapper[k].call(sim, input=val)
                assert ret.output == (val + 2 * k) % 2**self.width

        return process

    @def_method_mocks(lambda self: self.dut.method, enable=lambda self, k: bool(random.randint(0, 1)))
    def method_mock(self, k, input):
        return {"output": input + k}

    def test_method_mocks(self):
        random.seed(42)
        self.count = 3
        self.width = 10
        self.dut = SimpleTestCircuit(SimpleMethodMocksTestCircuit(self.count, self.width))

        with self.run_simulation(self.dut) as sim:
            for k in range(self.count):
                sim.add_testbench(self.make_process(k))


class TestMethodMocksEnable(TestCaseWithSimulator):
    def make_process(self, k: int):
        async def process(sim: TestbenchContext):
            for _ in range(20):
                val = random.randrange(2**self.width)
                ret = await self.dut.wrapper[k].call_try(sim, input=val)
                if k % 2 == 0:
                    assert ret is not None
                    assert ret.output == (val + 2 * k) % 2**self.width
                else:
                    assert ret is None

        return process

    def test_method_mocks_enable(self):
        random.seed(42)
        self.count = 4
        self.width = 10
        self.dut = SimpleTestCircuit(SimpleMethodMocksTestCircuit(self.count, self.width))

        @def_method_mocks(self.dut.method, enable=lambda k: k % 2 == 0)
        def method_mock(k, input):
            return {"output": input + k}

        with self.run_simulation(self.dut) as sim:
            for k in range(self.count):
                sim.add_testbench(self.make_process(k))


class NestedMethodMocksSub:
    a: Provided[Method]
    b: Provided[Method]

    def __init__(self, width: int):
        self.a = Method(i=StructLayout({"input": width}), o=StructLayout({"output": width}))
        self.b = Method(i=StructLayout({"input": width}), o=StructLayout({"output": width}))


class NestedMethodMocksTestCircuit(Elaboratable):
    sub: Required[NestedMethodMocksSub]
    wrapper: Provided[dict[str, Method]]

    def __init__(self, width: int):
        self.sub = NestedMethodMocksSub(width)
        self.wrapper = {
            name: Method(i=StructLayout({"input": width}), o=StructLayout({"output": width})) for name in ["a", "b"]
        }

    def elaborate(self, platform):
        m = TModule()

        for name, method in vars(self.sub).items():

            @def_method(m, self.wrapper[name])
            def _(input):
                return {"output": method(m, input).output}

        return m


class TestNestedObjectMethodMocks(TestCaseWithSimulator):
    @def_method_mocks(lambda self: self.dut.sub)
    def method_mock(self, key, input):
        return {"output": input + {"a": 1, "b": 2}[key]}

    def test_nested_object(self):
        self.width = 10
        self.dut = SimpleTestCircuit(NestedMethodMocksTestCircuit(self.width))

        assert isinstance(self.dut.sub, UniformObject)
        assert set(vars(self.dut.sub)) == {"a", "b"}
        assert isinstance(self.dut.sub.a, TestbenchIO)
        assert isinstance(self.dut.wrapper, dict)

        async def process(sim: TestbenchContext):
            for _ in range(10):
                val = random.randrange(2**self.width)
                assert (await self.dut.wrapper["a"].call(sim, input=val)).output == (val + 1) % 2**self.width
                assert (await self.dut.wrapper["b"].call(sim, input=val)).output == (val + 2) % 2**self.width

        with self.run_simulation(self.dut) as sim:
            sim.add_testbench(process)


class TestMethodMockEffect(TestCaseWithSimulator):
    async def process(self, sim: TestbenchContext):
        for _ in range(20):
            val = random.randrange(2**self.width)
            self.called.append(val)
            await self.dut.wrapper.call(sim, input=val)

    @def_method_mock(lambda self: self.dut.method, enable=lambda _: bool(random.randint(0, 1)))
    def method_mock(self, input):
        @MethodMock.effect
        def _():
            self.effects.append(("first", input))

        @MethodMock.effect
        def _():
            self.effects.append(("second", input))

        return {"output": input}

    def test_effect(self):
        random.seed(42)
        self.width = 4
        self.called = []
        self.effects = []
        self.dut = SimpleTestCircuit(SimpleMethodMockTestCircuit(self.width))

        with self.run_simulation(self.dut) as sim:
            sim.add_testbench(self.process)

        assert self.effects == [(name, val) for val in self.called for name in ["first", "second"]]

    def test_effect_outside_mock(self):
        with pytest.raises(RuntimeError, match="outside of a method mock"):
            MethodMock.effect(lambda: None)


class TestMethodMockErrors(TestCaseWithSimulator):
    def run_circuit(self, ret: dict[str, int], call: dict[str, int]):
        self.dut = SimpleTestCircuit(SimpleMethodMockTestCircuit(4))

        @def_method_mock(lambda: self.dut.method)
        def mock(input):
            return ret

        async def process(sim: TestbenchContext):
            await self.dut.wrapper.call(sim, call)

        with self.run_simulation(self.dut) as sim:
            sim.add_mock(mock())
            sim.add_testbench(process)

    def test_invalid_return(self):
        with pytest.raises(ValueError) as exc_info:
            self.run_circuit({"bar": 1}, {"input": 1})
        mock_loc = find_src_loc_re(TestMethodMockErrors.run_circuit, "@def_method_mock(")
        decl_loc = find_src_loc_re(SimpleMethodMockTestCircuit.__init__, "self.method = Method(")
        exc_info.match(f"return value of <MethodMock of 'method' at {decl_loc} defined at {mock_loc}>")

    def test_invalid_call(self):
        decl_loc = find_src_loc_re(SimpleMethodMockTestCircuit.__init__, "self.wrapper = Method(")
        with pytest.raises(ValueError, match=f"call of <Method 'wrapper' at {decl_loc}>"):
            self.run_circuit({"output": 1}, {"bar": 1})


class TestMethodMockEnableMultibit(TestCaseWithSimulator):
    @def_method_mock(lambda self: self.dut.method, enable=lambda _: 2)  # type: ignore
    def method_mock(self, input):
        return {"output": input}

    def test_method_mock_enable_multibit(self):
        self.dut = SimpleTestCircuit(SimpleMethodMockTestCircuit(2))

        async def process(sim: TestbenchContext):
            assert (await self.dut.wrapper.call_try(sim, input=0)) is not None

        with self.run_simulation(self.dut) as sim:
            sim.add_testbench(process)
