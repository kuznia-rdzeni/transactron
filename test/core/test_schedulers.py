from dataclasses import dataclass, field

import hypothesis.strategies as st
from amaranth import *
from hypothesis import given

from transactron.core.schedulers import eager_deterministic_cc_scheduler
from transactron.testing import TestCaseWithSimulator, TestbenchContext


@dataclass(eq=False)
class MockTransaction:
    name: str
    ready: Signal = field(default_factory=Signal)
    runnable: Signal = field(default_factory=Signal)
    run: Signal = field(default_factory=Signal)


class TestEagerDeterministicScheduler(TestCaseWithSimulator):
    @given(st.data())
    def test_grants(self, data: st.DataObject):
        count = data.draw(st.integers(1, 12), label="count")

        # Bit indexes encode transaction numbers, in order of priority
        masks = st.integers(0, 2**count - 1)
        conflicts = [data.draw(st.integers(0, 2**i - 1), label=f"conflicts[{i}]") for i in range(count)]
        steps = data.draw(st.lists(st.tuples(masks, masks), min_size=1, max_size=50), label="steps")

        transactions = [MockTransaction(f"t{i}") for i in range(count)]
        gr = {t: set[MockTransaction]() for t in transactions}
        for i, t1 in enumerate(transactions):
            for j, t2 in enumerate(transactions[:i]):
                if conflicts[i] >> j & 1:
                    gr[t1].add(t2)
                    gr[t2].add(t1)
        porder = {t: i for i, t in enumerate(transactions)}

        m = eager_deterministic_cc_scheduler(None, gr, set(transactions), porder)  # type: ignore

        async def process(sim: TestbenchContext):
            for ready, runnable in steps:
                expected = set[MockTransaction]()
                for i, t in enumerate(transactions):
                    sim.set(t.ready, ready >> i & 1)
                    sim.set(t.runnable, runnable >> i & 1)
                    if (ready & runnable) >> i & 1 and not gr[t] & expected:
                        expected.add(t)
                await sim.delay(1e-9)
                assert {t for t in transactions if sim.get(t.run)} == expected

        with self.run_simulation(m) as sim:
            sim.add_testbench(process)
