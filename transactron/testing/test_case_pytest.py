import pytest
from .test_case import TestCaseWithSimulatorBase


__all__ = ["TestCaseWithSimulator"]


class TestCaseWithSimulator(TestCaseWithSimulatorBase):
    """Base class for pytest test classes which simulate Transactron designs.

    Before each test, sets up a testing environment, which includes a fresh
    `DependencyManager`, hardware logging, and (if enabled) generation of
    traces, profiles and event logs. For Hypothesis tests, a new environment
    is set up for every example. Use `run_simulation` to run simulations.

    Method mocks defined using `def_method_mock` or `def_method_mocks` are
    automatically added to the simulation if they are either members of the
    test class, or local variables of the function calling `run_simulation`,
    defined before the call.

    Examples
    --------
    .. highlight:: python
    .. code-block:: python

        class TestFIFO(TestCaseWithSimulator):
            def test_write_read(self):
                dut = SimpleTestCircuit(BasicFifo([("data", 8)], 4))

                async def process(sim: TestbenchContext):
                    await dut.write.call(sim, data=42)
                    result = await dut.read.call(sim)
                    assert result.data == 42

                with self.run_simulation(dut) as sim:
                    sim.add_testbench(process)
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for attr in list(vars(cls).values()):
            if hasattr(attr, "hypothesis"):
                attr.hypothesis.inner_test = TestCaseWithSimulator.wrap_testing_env_next(attr.hypothesis.inner_test)

    @pytest.fixture(autouse=True)
    def fixture_initialize_testing_env(self, request):
        # Hypothesis creates a single instance of a test class, which is later reused multiple times.
        # This means that pytest fixtures are only run once. We can take advantage of this behaviour and
        # initialise hypothesis related variables. This is done in `self.testing_env()`.

        # Base name which will be used later to create file names for particular outputs
        base_output_file_name = ".".join(request.node.nodeid.split("/"))
        with self.ctx_testing_env(base_output_file_name):
            yield
