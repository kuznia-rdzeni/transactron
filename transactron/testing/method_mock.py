from contextlib import contextmanager
import functools
from typing import Any, NotRequired, Optional, Unpack
from collections.abc import Callable, Mapping

from amaranth.sim._async import SimulatorContext
from transactron.core.body import AdapterBodyParams
from transactron.lib.adapters import Adapter, AdapterBase
from transactron.utils.transactron_helpers import (
    async_mock_def_helper,
    NestedCollection,
    nested_collection_items,
    SourceLocation,
    SrcLoc,
)
from .testbenchio import TestbenchIO
from transactron.utils.typing import NameIntDict


__all__ = ["MethodMock", "def_method_mock", "def_method_mocks"]


class MethodMockParams(AdapterBodyParams):
    validate_arguments: NotRequired[Callable[..., bool]]
    enable: NotRequired[Callable[..., bool]]
    delay: NotRequired[float]


class MethodMock:
    """Method mock object.

    Low level implementation of a method mock. Mocks should be created using
    `def_method_mock` and `def_method_mocks`, which return `MethodMock`
    objects.

    Mock instances are automatically discovered by the simulator when using
    `TestCaseWithSimulator`. In case the discovery is not possible or
    not wanted, they can be added to `PysimSimulator` using `add_mock`.
    """

    def __init__(
        self,
        adapter: AdapterBase,
        function: Callable[..., NameIntDict | None],
        *,
        validate_arguments: Callable[..., bool] | None = None,
        enable: Callable[[], bool] = lambda: True,
        delay: float = 0,
        src_loc: int | SrcLoc = 0,
        **kwargs: Unpack[AdapterBodyParams],
    ):
        if isinstance(adapter, Adapter):
            adapter.set(with_validate_arguments=validate_arguments is not None).update_args(**kwargs)
        else:
            assert validate_arguments is None
            assert kwargs == {}
        self.adapter = adapter
        self.function = function
        self.validate_arguments = validate_arguments
        self.enable = enable
        self.delay = delay
        self.src_loc = SourceLocation.get(src_loc)
        self._effects: list[Callable[[], None]] = []
        self._freeze = False

    def __repr__(self) -> str:
        method = self.adapter.iface
        return f"<MethodMock of '{method.name}' at {method.src_loc} defined at {self.src_loc}>"

    _current_mock: Optional["MethodMock"] = None

    @staticmethod
    def effect(effect: Callable[[], None]):
        """Register an effect of the method mock.

        Method mock functions should be idempotent: multiple calls (with no
        state change in between) should lead to the same result. This is
        because Transactron method results are computed combinationally,
        and therefore the same method body might be reevaluated multiple
        times in a single clock cycle with different intermediate values of
        the inputs. In order to change state in a method mock body, the code
        modifying the state should be wrapped by a function passed to
        `effect`. Such an effect function will be called once per cycle,
        after combinational signal propagation.

        Typically, `effect` is used as a decorator. It can also be used
        directly on a function defined in different way, e.g. a lambda.
        It can be called multiple times from a single mock -- the effect
        functions will then be executed in sequence.

        Examples
        --------
        .. highlight:: python
        .. code-block:: python

            @def_method_mock(m.target)
            def process(value):
                @MethodMock.effect
                def _():
                    queue.append(value)
                return {"ret": value + 42}
        """
        if MethodMock._current_mock is None:
            raise RuntimeError("MethodMock.effect called outside of a method mock")
        MethodMock._current_mock._effects.append(effect)

    @contextmanager
    def _context(self):
        assert MethodMock._current_mock is None
        MethodMock._current_mock = self
        try:
            yield
        finally:
            MethodMock._current_mock = None

    async def output_process(
        self,
        sim: SimulatorContext,
    ) -> None:
        sync = sim._design.lookup_domain("sync", None)  # type: ignore
        async for *_, done, arg, clk in sim.changed(self.adapter.done, self.adapter.data_out).edge(sync.clk, 1):
            if clk:
                self._freeze = True
            if not done or self._freeze:
                continue
            self._effects = []
            with self._context():
                ret = async_mock_def_helper(self, self.function, arg)
            try:
                sim.set(self.adapter.data_in, ret)
            except Exception as e:
                e.add_note(f"In return value of {self!r}")
                raise

    async def validate_arguments_process(self, sim: SimulatorContext) -> None:
        assert self.validate_arguments is not None
        assert isinstance(self.adapter, Adapter)

        sync = sim._design.lookup_domain("sync", None)  # type: ignore
        async for *args, clk, _ in (
            sim.changed(*(a for a, _ in self.adapter.validators)).edge(sync.clk, 1).edge(self.adapter.en, 1)
        ):
            assert len(args) == len(self.adapter.validators)  # TODO: remove later
            if clk:
                self._freeze = True
            if self._freeze:
                continue
            for arg, r in zip(args, (r for _, r in self.adapter.validators)):
                sim.set(r, bool(async_mock_def_helper(self, self.validate_arguments, arg)))

    async def effect_process(self, sim: SimulatorContext) -> None:
        sim.set(self.adapter.en, bool(self.enable()))
        async for *_, done in sim.tick().sample(self.adapter.done):
            # Disabling the method on each cycle forces an edge when it is reenabled again.
            # The method body won't be executed until the effects are done.
            sim.set(self.adapter.en, False)

            # First, perform pending effects, updating internal state.
            with sim.critical():
                if done:
                    for eff in self._effects:
                        eff()

            # Ensure that the effects of all mocks are applied. Delay 0 also does this!
            await sim.delay(self.delay)

            # Next, enable the method. The output will be updated by a combinational process.
            self._effects = []
            self._freeze = False
            sim.set(self.adapter.en, bool(self.enable()))


def _bind_mock_args(
    func_self: Any, tb_getter: Any, func: Callable[..., Any], kwargs: Mapping[str, Any]
) -> tuple[Any, Callable[..., Any], Mapping[str, Any]]:
    """Get the mocked testbenches and the arguments for a mock decorator.

    When a mock is defined as a method, `func_self` is the object the method
    is accessed from. The testbench getter, the mock function and the
    function-valued keyword arguments are then bound to it.
    """
    if func_self is None:
        return (tb_getter() if callable(tb_getter) else tb_getter), func, kwargs

    def bind(value: Any) -> Any:
        bind_value = getattr(value, "__get__", None)
        return bind_value(func_self) if bind_value else value

    tb = bind(tb_getter)() if callable(tb_getter) else tb_getter
    return tb, bind(func), {k: bind(v) for k, v in kwargs.items()}


def def_method_mock(
    tb_getter: TestbenchIO | Callable[[], TestbenchIO] | Callable[[Any], TestbenchIO],
    *,
    src_loc: int | SrcLoc = 0,
    **kwargs: Unpack[MethodMockParams],
) -> Callable[[Callable[..., NameIntDict | None]], Callable[[], MethodMock]]:
    """Define a method mock.

    Decorator function to create method mock handlers. It should be applied on
    a function which describes functionality which we want to invoke on method call.
    This function will be called on every clock cycle when the method is active,
    and also on combinational changes to inputs.

    The decorated function can have a single argument `arg`, which receives
    the arguments passed to a method as a `data.Const`, or multiple named arguments,
    which correspond to named arguments of the method.

    This decorator can be applied to function definitions or method definitions.
    When applied to a method definition, lambdas passed to `def_method_mock`
    need to take a `self` argument, which should be the first.

    Mocks defined at class level or at test level are automatically discovered and
    don't need to be manually added to the simulation.

    Any side effects (state modification, assertions, etc.) need to be guarded
    using the `MethodMock.effect` decorator.

    Make sure to defer accessing state, since decorators are evaluated eagerly
    during function declaration.

    Parameters
    ----------
    tb_getter : TestbenchIO | Callable[[], TestbenchIO] | Callable[[Any], TestbenchIO]
        Function to get the TestbenchIO of the mocked method.
    enable : Callable[[], bool] | Callable[[Any], bool]
        Function which decides if the method is enabled in a given clock cycle.
    validate_arguments : Callable[..., bool]
        Function which validates call arguments. This applies only to Adapters
        with `with_validate_arguments` set to True.
    delay : float
        Simulation time delay for method mock calling. Used for synchronization
        between different mocks and testbench processes.
    src_loc: int | SrcLoc
        How many stack frames deep the source location of the definition is taken from.
        Alternatively, the source location to use instead of the default.

    Example
    -------
    ```
    @def_method_mock(m.target)
    def process(arg):
        return {"data": arg["data"] + k}
    ```
    or for class methods
    ```
    @def_method_mock(lambda self: self.target)
    def process(self, data):
        return {"data": data + k}
    ```
    """
    src_loc = SourceLocation.get(src_loc)

    def decorator(func: Callable[..., NameIntDict | None]) -> Callable[[], MethodMock]:
        @functools.wraps(func)
        def mock(func_self=None, /) -> MethodMock:
            tb, f, kw = _bind_mock_args(func_self, tb_getter, func, kwargs)
            assert isinstance(tb, TestbenchIO)
            return MethodMock(tb.adapter, f, src_loc=src_loc, **kw)

        mock._transactron_method_mock = 1  # type: ignore
        return mock

    return decorator


def def_method_mocks(
    tb_getter: TestbenchIO
    | Callable[[], NestedCollection[TestbenchIO]]
    | Callable[[Any], NestedCollection[TestbenchIO]],
    *,
    src_loc: int | SrcLoc = 0,
    **kwargs: Unpack[MethodMockParams],
) -> Callable[[Callable[..., NameIntDict | None]], Callable[[], list[MethodMock]]]:
    """Define multiple, similar method mocks.

    Decorator function for defining multiple method mocks for similar function
    definitions. Should be used like ``def_method_mock``, but on lists or
    dicts of ``TestbenchIO`` objects. The decorated function will receive
    additional positional arguments depending on the index of the mocked
    method, similar to ``def_methods``. The ``enable`` function receives the same
    additional positional arguments.

    Example
    -------
    ```
    @def_method_mocks(m.target, enable=lambda k: k % 2 == 0)
    def process(k, arg):
        return {"data": arg["data"] + k}
    ```
    or for class methods
    ```
    @def_method_mocks(lambda self: self.target, enable=lambda self, k: k % 2 == 0)
    def process(self, k, data):
        return {"data": data + k}
    ```
    """
    src_loc = SourceLocation.get(src_loc)

    def decorator(func: Callable[..., NameIntDict | None]) -> Callable[[], list[MethodMock]]:
        @functools.wraps(func)
        def mock(func_self=None, /) -> list[MethodMock]:
            tbs, f, kw = _bind_mock_args(func_self, tb_getter, func, kwargs)

            def bind_key(key) -> dict[str, Any]:
                return {k: functools.partial(v, *key) if k == "enable" else v for k, v in kw.items()}

            return [
                MethodMock(tb.adapter, functools.partial(f, *key), src_loc=src_loc, **bind_key(key))
                for key, tb in nested_collection_items(tbs)
            ]

        mock._transactron_method_mock = 1  # type: ignore
        return mock

    return decorator
