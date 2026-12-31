from collections.abc import Generator, Iterable
from warnings import deprecated
from amaranth import *
from amaranth.lib.data import View, StructLayout
from amaranth.sim._async import SimulatorContext, TestbenchContext, TickTrigger
from amaranth_types import ValueLike
from typing import Any

from transactron.lib import AdapterBase
from transactron.utils.typing import MethodStruct
from .functions import MethodData


__all__ = ["CallTrigger", "TestbenchIO"]


class CallTrigger:
    """A trigger which allows to call multiple methods and sample signals.

    The `call()`, `call_try()` and `call_must()` methods on a `TestbenchIO` always wait at least one clock cycle.
    It follows that these methods can't be used to perform calls to multiple methods in a single clock cycle. Usually
    this is not a problem, as different methods can be called from different simulation processes. But in cases
    when more control over the time when different calls happen is needed, this trigger class allows to call
    many methods in a single clock cycle.
    """

    def __init__(
        self,
        sim: SimulatorContext,
        _calls: Iterable[ValueLike | tuple["TestbenchIO", dict[str, Any] | None]] = (),
    ):
        """
        Parameters
        ----------
        sim: SimulatorContext
            Amaranth simulator context.
        """
        self.sim = sim
        self.calls_and_values: list[ValueLike | tuple[TestbenchIO, dict[str, Any] | None]] = list(_calls)

    def sample(self, *values: "ValueLike | TestbenchIO"):
        """Sample a signal or a method result on a clock edge.

        Values are sampled like in standard Amaranth `TickTrigger`. Sampling a method result works like `call()`,
        but the method is not called - another process can do that instead. If the method was not called, the
        sampled value is `None`.

        Parameters
        ----------
        *values: ValueLike | TestbenchIO
            Value or method to sample.
        """
        new_calls_and_values: list[ValueLike | tuple["TestbenchIO", None]] = []
        for value in values:
            if isinstance(value, TestbenchIO):
                new_calls_and_values.append((value, None))
            else:
                new_calls_and_values.append(value)
        return CallTrigger(self.sim, (*self.calls_and_values, *new_calls_and_values))

    def call(self, tbio: "TestbenchIO", data: dict[str, Any] = {}, /, **kwdata):
        """Call a method and sample its result.

        Adds a method call to the trigger. The method result is sampled on a clock edge. If the call did not
        succeed, the sampled value is `None`.

        Parameters
        ----------
        tbio: TestbenchIO
            The method to call.
        data: dict[str, Any]
            Method call arguments stored in a dict.
        **kwdata: Any
            Method call arguments passed as keyword arguments. If keyword arguments are used,
            the `data` argument should not be provided.
        """
        if data and kwdata:
            raise TypeError("call() takes either a single dict or keyword arguments")
        return CallTrigger(self.sim, (*self.calls_and_values, (tbio, data or kwdata)))

    async def until_done(self) -> Any:
        """Wait until at least one of the calls succeeds.

        The `CallTrigger` normally acts like `TickTrigger`, e.g. awaiting on it advances the clock to the next
        clock edge. It is possible that none of the calls could not be performed, for example because the called
        methods were not enabled. In case we only want to focus on the cycles when one of the calls succeeded,
        `until_done` can be used. This works like `until()` in `TickTrigger`.
        """
        async for results in self:
            if any(res is not None for res in results):
                return results

    async def until_all_done(self) -> Any:
        """Same as `until_done` but wait for all results instead of any result."""
        async for results in self:
            if all(res is not None for res in results):
                return results

    def __await__(self) -> Generator[Any, Any, tuple]:
        only_calls = [t for t in self.calls_and_values if isinstance(t, tuple)]
        only_values = [t for t in self.calls_and_values if not isinstance(t, tuple)]

        for tbio, data in only_calls:
            if data is not None:
                tbio.call_init(self.sim, data)

        def layout_for(tbio: TestbenchIO):
            return StructLayout({"outputs": tbio.adapter.data_out.shape(), "done": 1})

        trigger = (
            self.sim.tick()
            .sample(*(View(layout_for(tbio), Cat(tbio.outputs, tbio.done)) for tbio, _ in only_calls))
            .sample(*only_values)
        )
        _, _, *results = yield from trigger.__await__()

        for tbio, data in only_calls:
            if data is not None:
                tbio.disable(self.sim)

        values_it = iter(results[len(only_calls) :])
        calls_it = (s.outputs if s.done else None for s in results[: len(only_calls)])

        def ret():
            for v in self.calls_and_values:
                if isinstance(v, tuple):
                    yield next(calls_it)
                else:
                    yield next(values_it)

        return tuple(ret())

    async def __aiter__(self):
        while True:
            yield await self


class TestbenchIO(Elaboratable):
    """Testbench wrapper for Transactron methods.

    Allows to control methods from testbenches via adapter modules. Wraps
    an `AdapterBase` instance and exposes API for the Amaranth simulator.
    Used both for calling existing methods (with `AdapterTrans`) and
    method mocking (with `Adapter`).

    Can be automatically created by `SimpleTestCircuit`.

    Test writers should prefer using `call`, `call_try`, `call_must`
    and `CallTrigger` for method calling, and `def_method_mock` for method
    mocking.
    """

    def __init__(self, adapter: AdapterBase):
        """
        Parameters
        ----------
        adapter: AdapterBase
            The adapter to wrap.
        """
        self.adapter = adapter

    def __repr__(self) -> str:
        method = self.adapter.iface
        return f"<TestbenchIO of '{method.name}' at {method.src_loc}>"

    def elaborate(self, platform):
        m = Module()
        m.submodules += self.adapter
        return m

    # Low-level operations

    def set_enable(self, sim: SimulatorContext, en: bool) -> None:
        """Changes the `en` signal of the adapter.

        - For `AdapterTrans`: enables or disables the calling transaction.
        - For `Adapter`: enables or disables the mocked method.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.
        en: bool
            Enable value.
        """
        sim.set(self.adapter.en, 1 if en else 0)

    def enable(self, sim: SimulatorContext) -> None:
        """Sets the `en` signal of the adapter to 1.

        Equivalent to `set_enable(sim, 1)`.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.
        """
        self.set_enable(sim, True)

    def disable(self, sim: SimulatorContext) -> None:
        """Clears the `en` signal of the adapter.

        Equivalent to `set_enable(sim, 0)`.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.
        """
        self.set_enable(sim, False)

    @property
    def done(self) -> Value:
        """Adapter `done` signal.

        True if method call is performed in the current clock cycle.
        """
        return self.adapter.done

    @property
    def outputs(self) -> MethodStruct:
        """Adapter `data_out` signal.

        - For `AdapterTrans`: output of the called method.
        - For `Adapter`: input of the mocked method.
        """
        return self.adapter.data_out

    def set_inputs(self, sim: SimulatorContext, data) -> None:
        """Sets the `data_in` signal of the adapter.

        - For `AdapterTrans`: input of the called method.
        - For `Adapter`: output of the mocked method.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.
        data: Any
            Value to be set.
        """
        sim.set(self.adapter.data_in, data)

    def get_done(self, sim: TestbenchContext) -> bool:
        """Gets the `done` signal of the adapter.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.

        Returns
        -------
        bool
            True if method call is performed in the current clock cycle.
        """
        return bool(sim.get(self.adapter.done))

    def get_outputs(self, sim: TestbenchContext) -> MethodData:
        """Gets the `data_out` signal of the adapter.

        - For `AdapterTrans`: output of the called method.
        - For `Adapter`: input of the mocked method.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.

        Returns
        -------
        MethodData
            Signal value in the current clock cycle.
        """
        return sim.get(self.adapter.data_out)

    @deprecated("Use CallTrigger.sample instead")
    def sample_outputs(self, sim: SimulatorContext) -> TickTrigger:
        return sim.tick().sample(self.adapter.data_out)

    @deprecated("Use CallTrigger.until_done instead")
    def sample_outputs_until_done(self, sim: SimulatorContext):
        return self.sample_outputs(sim).until(self.adapter.done)

    @deprecated("Use CallTrigger.sample instead")
    def sample_outputs_done(self, sim: SimulatorContext) -> TickTrigger:
        return sim.tick().sample(self.adapter.data_out, self.adapter.done)

    # Operations for AdapterTrans

    def call_init(self, sim: SimulatorContext, data={}, /, **kwdata) -> None:
        """Starts a method call.

        Low-level function, use only when necessary.

        Equivalent to `enable` and `set_inputs`. Does not advance the
        simulation time. Call stays enabled until changed explicitly
        (e.g. using `disable` or `call_do`).

        See Also
        --------
        call: Performs a method call.
        """
        if data and kwdata:
            raise TypeError("call_init() takes either a single dict or keyword arguments")
        if not data:
            data = kwdata
        self.enable(sim)
        try:
            self.set_inputs(sim, data)
        except Exception as e:
            e.add_note(f"In call of {self.adapter.iface!r}")
            raise

    def get_call_result(self, sim: TestbenchContext) -> MethodData | None:
        """Gets the result of a method call in the current clock cycle.

        Low-level function, use only when necessary.

        Does not advance the simulation time.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.

        Returns
        -------
        MethodData | None
            The call result, or `None` if the method was not called.
        """
        if self.get_done(sim):
            return self.get_outputs(sim)
        return None

    async def call_result(self, sim: SimulatorContext) -> MethodData | None:
        """Samples the result of a method call on the next clock edge.

        Low-level function, use only when necessary.

        The adapter is not disabled afterwards.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.

        Returns
        -------
        MethodData | None
            The call result, or `None` if the method was not called.
        """
        *_, data, done = await self.sample_outputs_done(sim)
        if done:
            return data
        return None

    async def call_do(self, sim: SimulatorContext) -> MethodData:
        """Waits until a method call is performed and finishes it.

        Low-level function, use only when necessary.

        Waits for the first clock edge at which the call is performed, then
        disables the adapter. Requires the call to be started first, usually
        with `call_init`.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.

        Returns
        -------
        MethodData
            The call result.
        """
        *_, outputs = await self.sample_outputs_until_done(sim)
        self.disable(sim)
        return outputs

    async def call_try(self, sim: SimulatorContext, data={}, /, **kwdata) -> MethodData | None:
        """Tries to perform a method call in the current clock cycle.

        If the method call succeeds, the result is returned, otherwise
        returns `None`. Control is resumed in the following cycle.

        See Also
        --------
        call: Performs a method call.

        Returns
        -------
        MethodData | None
            The call result, or `None` if the method was not called.
        """
        return (await CallTrigger(sim).call(self, data, **kwdata))[0]

    async def call_must(self, sim: SimulatorContext, data={}, /, **kwdata) -> MethodData:
        """Performs a method call in the current clock cycle.

        If the call cannot be performed, exception is raised.

        See Also
        --------
        call: Performs a method call.

        Returns
        -------
        MethodData
            The call result.
        """
        ret = await self.call_try(sim, data, **kwdata)
        if ret is None:
            raise AssertionError(f"Call to {self.adapter.iface!r} did not succeed")
        return ret

    async def call(self, sim: SimulatorContext, data={}, /, **kwdata) -> MethodData:
        """Performs a method call.

        Blocks until the call is performed and returns the call result.
        Control is resumed in the cycle immediately following the call.

        Notes
        -----
        Equivalent to `call_init` followed by `call_do`.

        Typically used with `AdapterTrans`. If used with `Adapter`,
        provides a single output for the mocked method and returns
        the input for that call.

        Parameters
        ----------
        sim: SimulatorContext
            Simulator context.
        data: Any, optional
            Method input. Can be given as a `dict`. Method arguments are
            usually passed as kwargs instead.
        **kwdata: Any
            Named method arguments. When used, `data` should be omitted.

        Returns
        -------
        MethodData
            The call result.
        """
        return (await CallTrigger(sim).call(self, data, **kwdata).until_done())[0]
