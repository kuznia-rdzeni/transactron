import pytest
from .test_case import TestCaseWithSimulatorBase


__all__ = ["TestCaseWithSimulator"]


class TestCaseWithSimulator(TestCaseWithSimulatorBase):
    """Base class for pytest tests that run Transactron simulations.

    An autouse fixture sets up a dependency context for the test. Each
    Hypothesis example gets its own context, even though pytest reuses
    the test instance.

    Define mocks before entering `run_simulation`. It discovers decorated
    mocks on the test instance and in the caller's local variables.
    Register testbenches inside the block; the simulation runs when the
    block exits normally.

    Examples
    --------
    Given a circuit `dut` and an asynchronous testbench `self.process`::

        with self.run_simulation(dut) as sim:
            sim.add_testbench(self.process)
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
