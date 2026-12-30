from collections.abc import Callable, Mapping, Sequence, Generator
from dataclasses import dataclass
from inspect import Parameter, signature
from typing import NotRequired, Protocol, TypedDict, Unpack, final, cast

from amaranth import *
from amaranth.lib import data
from amaranth_types import HasElaborate, ShapeLike, SrcLoc, ValueLike

from transactron.core import Method, TModule, def_method, Provided
from transactron.lib.connectors import ConnectTrans, Pipe, ClearableConnector
from transactron.lib.fifo import BasicFifo
from transactron.utils import MethodLayout, from_method_layout
from transactron.utils.amaranth_ext.data import transpose, transpose_layout
from transactron.utils.assign import AssignArg, AssignType, assign
from transactron.utils.transactron_helpers import SourceLocation

__all__ = ["PipelineBuilder", "PipelineNodeParams"]


class PipelineNodeParams(TypedDict):
    ready: NotRequired[ValueLike]
    no_dependency: NotRequired[bool]
    transpose: NotRequired[Sequence[str]]


# ---------------------------------------------------------------------------
# Node descriptor types
# ---------------------------------------------------------------------------


class _ConnectorModule(ClearableConnector, HasElaborate, Protocol): ...


type _ConnectorFactory = Callable[[MethodLayout], _ConnectorModule]


class _PipelineNodeProtocol(Protocol):
    def get_required_fields(self) -> dict[str, ShapeLike]: ...

    def get_generated_fields(self) -> dict[str, ShapeLike]: ...

    def finalize(self, m: TModule, method: Method) -> None: ...


@final
class _ProvidedMethodNode(_PipelineNodeProtocol):
    """Descriptor for a node where the pipeline provides (defines the body of) a Method."""

    def __init__(self, method: Method):
        self.method = method

    def get_required_fields(self):
        return self.method.layout_out.members

    def get_generated_fields(self):
        return self.method.layout_in.members

    def finalize(self, m: TModule, method: Method) -> None:
        self.method.provide(method)


@final
class _CalledMethodNode(_PipelineNodeProtocol):
    """Descriptor for a node where the pipeline calls an existing Method."""

    def __init__(self, method: Method):
        self.method = method

    def get_required_fields(self):
        return self.method.layout_in.members

    def get_generated_fields(self):
        return self.method.layout_out.members

    def finalize(self, m: TModule, method: Method) -> None:
        m.submodules += ConnectTrans.create(self.method, method)


def _columns_layout(layout: Mapping[str, ShapeLike], fields: Sequence[str]) -> dict[str, ShapeLike]:
    """Replaces each of `fields` (arrays of structures) by its columns."""
    members: list[tuple[str, ShapeLike]] = []
    for name, shape in layout.items():
        if name not in fields:
            members.append((name, shape))
            continue
        columns = transpose_layout(shape) if isinstance(shape, data.Layout) else None
        if not isinstance(columns, data.StructLayout):
            raise ValueError(f"Field {name} is not an ArrayLayout of StructLayouts")
        members += columns.members.items()
    if len({name for name, _ in members}) < len(members):
        raise ValueError("Transposing produces duplicate field names")
    return dict(members)


@final
class _TransposedNode(_PipelineNodeProtocol):
    """Wraps a node, presenting the given array of structures fields as columns to the pipeline."""

    def __init__(self, node: _PipelineNodeProtocol, fields: Sequence[str]):
        if isinstance(fields, str):
            raise TypeError("Transposed fields must be a sequence of field names, not a string")
        self.node = node
        self.fields = fields
        self.gen = node.get_generated_fields()
        self.req = node.get_required_fields()

        present = self.gen.keys() | self.req.keys()
        if missing := set(fields) - present:
            raise ValueError(f"Fields {missing} to transpose are not in the method layout")

    def get_required_fields(self):
        return _columns_layout(self.req, self.fields)

    def get_generated_fields(self):
        return _columns_layout(self.gen, self.fields)

    def finalize(self, m: TModule, method: Method) -> None:
        out_layout = data.StructLayout(self.req)
        in_layout = data.StructLayout(self.gen)
        adapted = Method(i=in_layout, o=out_layout)

        @def_method(m, adapted)
        def _(arg):
            columns = {}
            for name in in_layout.members:
                if name in self.fields:
                    transposed = transpose(arg[name])
                    columns.update((column, transposed[column]) for column in transposed.shape().members)
                else:
                    columns[name] = arg[name]

            res = method(m, columns)

            out = Signal(out_layout)
            for name in out_layout.members:
                if name in self.fields:
                    m.d.av_comb += assign(transpose(out[name]), res, fields=AssignType.LHS)
                else:
                    m.d.av_comb += out[name].eq(res[name])
            return out

        self.node.finalize(m, adapted)


# ---------------------------------------------------------------------------
# PipelineBuilder
# ---------------------------------------------------------------------------


class PipelineBuilder(Elaboratable):
    """Helper class for building transactional pipelines.

    Each node in the pipeline can be a function stage, a provided-method node,
    or a called-method node.

    By default all stages have strict happens-before relationships (if stage A is
    before stage B, then A must complete before B can start). Please note that this
    means that if stage A cannot complete if B is not ready (happens when e.g A and B
    are provided and the external module calls both in the same transaction), than A
    and B are in a deadlock. To break the strict happens-before and allow B to be called
    before the data from earlier stages is provided, you can set no_dependency=True for stage B.
    This allows B to be called once before data arrives and prevents the deadlock. However, it
    also means that B cannot consume any signals from earlier stages (since they may not be ready
    when B is called), so use this option with care.

    The happens-before relationships also apply across data instances: for any two elements
    entering the pipeline in order, that order is preserved at every stage and at the output.

    Attributes
    ----------
    allow_unused : bool
        If ``True``, allows pipeline stages to generate output fields that are not
        consumed by any later stage. Default: ``False``.
    allow_empty : bool
        If ``True``, allows points in the pipeline where no signals are "live"
        (all previous outputs have been consumed). Useful when there are stages
        that fully consume the state and handle it externally and later restore
        the state back into the pipeline. Default: ``False``.
    """

    clear: Provided[Method]

    @dataclass
    class _StageInfo:
        src_loc: SourceLocation
        stage_gen: Callable[[TModule, Method], Method]
        connector: _ConnectorFactory

    def __init__(
        self,
        allow_unused: bool = False,
        allow_empty: bool = False,
        default_connector: _ConnectorFactory = Pipe,
        src_loc: int | SrcLoc = 0,
    ):
        """Initialize a new pipeline builder.

        Parameters
        ----------
        allow_unused : bool
            If ``True``, allows pipeline stages to generate output fields that are not
            consumed by any later stage. Default: ``False``.
        allow_empty : bool
            If ``True``, allows points in the pipeline where no signals are "live"
            (all previous outputs have been consumed). Useful when there are stages
            that fully consume the state and handle it externally and later restore
            the state back into the pipeline. Default: ``False``.
        default_connector : _ConnectorFactory, optional
            If provided, this factory is used to create connectors between stages if
            the :meth:`connector` method was not called. Default: ``Pipe``.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.
        """
        self.allow_unused: bool = allow_unused
        self.allow_empty: bool = allow_empty
        self.src_loc: SourceLocation = SourceLocation.get(src_loc)

        self._frozen = False
        self._clear_frozen = False

        self._stages: list[PipelineBuilder._StageInfo] = []
        self._live_signal_shapes: dict[str, ShapeLike] = {}

        self._next_connector = None
        self._default_connector = default_connector

        self._clear_methods = []
        self.clear = Method()

        self._m: TModule | None = None
        self._stage_push: list[Method] = []
        self._stage_pull: list[Method] = []

    def add_external(
        self,
        method: Method,
        *,
        ready: ValueLike = C(1),
        no_dependency: bool = False,
        transpose: Sequence[str] = (),
        src_loc: int | SrcLoc = 0,
    ) -> None:
        r"""Add a node where the pipeline provides (defines the body of) a ``Method``.

        This can be used to define initial source signals, output sink signals,
        or interact with submodules in the middle of the pipeline (e.g. send
        a request to a submodule and later receive the response back into the pipeline).

        Parameters
        ----------
        method : Method
            The ``Method`` whose body the pipeline will define.
        ready : ValueLike
            Additional combinational ready condition (default: always ready).
        no_dependency : bool
            If ``True``, this node has no dependencies on prior pipeline state.
            The node will be decoupled from the pipeline. Such nodes cannot have required input signals.
            For more information, see :class:`~transactron.lib.pipeline.PipelineBuilder`.
            Default: ``False``.
        transpose : Sequence[str]
            Fields of the method's layout which are arrays of structures
            (`ArrayLayout`\s of `StructLayout`\s). The pipeline sees them as
            columns: one `ArrayLayout` field per structure member. Default: none.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.

        Returns
        -------
        None
        """
        node = _ProvidedMethodNode(method)
        self._add_node(
            node, ready, no_dependency=no_dependency, transpose=transpose, src_loc=SourceLocation.get(src_loc)
        )

    def create_external(
        self,
        *,
        i: MethodLayout,
        o: MethodLayout,
        name: str | None = None,
        src_loc: int | SrcLoc = 0,
        **kwargs: Unpack[PipelineNodeParams],
    ) -> Method:
        """Create a new Method and add a node where the pipeline provides (defines the body of) that Method.

        This is a convenience wrapper around :meth:`add_external` that creates a new Method for you.

        Parameters
        ----------
        i : MethodLayout
            The input layout of the created Method.
        o : MethodLayout
            The output layout of the created Method.
        name : Optional[str]
            Optional name for the created Method. Default: ``None``.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.
        **kwargs
            Additional keyword arguments are passed to the :ref:add_external node.

        Returns
        -------
        Method
            The created Method.
        """
        src_loc = SourceLocation.get(src_loc)
        method = Method(name=name, i=i, o=o, src_loc=src_loc)
        self.add_external(method, src_loc=src_loc, **kwargs)
        return method

    def call_method(
        self,
        method: Method,
        *,
        ready: ValueLike = C(1),
        no_dependency: bool = False,
        transpose: Sequence[str] = (),
        src_loc: int | SrcLoc = 0,
    ) -> None:
        r"""Add a node where the pipeline calls an existing ``Method``.

        The method's input fields are taken by name from the current pipeline
        layout. The method's output fields are merged into the pipeline layout.

        Similar to :meth:`add_external`, but of reversed polarity: the pipeline
        is a caller of the method rather than its provider.

        Parameters
        ----------
        method : Method
            The ``Method`` to call.  All of its input fields must be present in
            the pipeline layout at the point where :meth:`finalize` is called.
        ready : ValueLike
            Additional combinational ready condition (default: always ready).
        no_dependency : bool
            If ``True``, this node has no dependencies on prior pipeline state.
            The node will be decoupled from the pipeline. Such nodes cannot have required input signals.
            For more information, see :class:`~transactron.lib.pipeline.PipelineBuilder`.
            Default: ``False``.
        transpose : Sequence[str]
            Fields of the method's layout which are arrays of structures
            (`ArrayLayout`\s of `StructLayout`\s). The pipeline sees them as
            columns: one `ArrayLayout` field per structure member. Default: none.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.

        Returns
        -------
        None
        """
        node = _CalledMethodNode(method)
        self._add_node(
            node, ready, no_dependency=no_dependency, transpose=transpose, src_loc=SourceLocation.get(src_loc)
        )

    def stage(
        self,
        m: TModule,
        o: MethodLayout = (),
        *,
        i: MethodLayout | None = None,
        name: str | None = None,
        ready: ValueLike = C(1),
        no_dependency: bool = False,
        src_loc: int | SrcLoc = 0,
    ) -> Callable:
        """Decorator that registers a function-based pipeline stage.

        This decorator transforms a function into a transactional stage that can be
        added to the pipeline. The decorated function is called inside a transaction
        body and receives pipeline signals as keyword arguments (or as a single ``arg``
        struct) and must return a ``dict`` mapping output field names to Amaranth values,
        or ``None`` when it produces no new fields.

        Parameters
        ----------
        m : TModule
            The module to which the stage method will be added.
        o : MethodLayout
            Layout of the fields *produced* (or overwritten) by this stage.
            Default: no fields produced.
        i : Optional[MethodLayout]
            Layout of the fields *consumed* by this stage. If ``None`` (default),
            the input layout is automatically inferred from the decorated function's
            parameters by matching them to live pipeline signals.
        name : Optional[str]
            Optional name for the stage method. Default: ``None``.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.
        ready : ValueLike
            Additional combinational ready condition (default: always ready).
        no_dependency : bool
            If ``True``, this node has no dependencies on prior pipeline state.
            The node will be decoupled from the pipeline. Such nodes cannot have required input signals.
            For more information, see :class:`~transactron.lib.pipeline.PipelineBuilder`.
            Default: ``False``.

        Returns
        -------
        Callable
            A decorator that wraps the stage function and registers it with the pipeline.
            The decorator can be further modified by :meth:`fifo` before registration.
        """
        src_loc = SourceLocation.get(src_loc)

        def decorator(func: Callable[..., AssignArg | None]) -> None:
            params = signature(func).parameters
            i_layout_from_pipeline: dict[str, ShapeLike] = {}
            va_args_type = None
            for p in params.values():
                if p.name == "arg":
                    va_args_type = "named 'arg'"
                    break
                elif p.kind == Parameter.VAR_KEYWORD:
                    va_args_type = "**kwargs"
                    break

                if p.name not in self._live_signal_shapes:
                    raise TypeError(
                        f"Pipeline stage function has parameter {p.name} that is not a live signal in the pipeline"
                    )

                i_layout_from_pipeline[p.name] = self._live_signal_shapes[p.name]

            if va_args_type is not None:
                if i is None:
                    raise TypeError(
                        f"Pipeline stage function cannot have a parameter {va_args_type} "
                        + "when input layout is inferred (i=None)"
                    )

                if len(params) != 1:
                    raise TypeError(
                        f"Pipeline stage function cannot have a parameter {va_args_type} "
                        + "when it is not the only parameter"
                    )

                assert not i_layout_from_pipeline
                i_layout = from_method_layout(i)
                for var in i_layout.members.keys():
                    if var not in self._live_signal_shapes:
                        raise TypeError(
                            f"Pipeline stage function has input layout field {var} that "
                            + "is not a live signal in the pipeline"
                        )
                    i_layout_from_pipeline[var] = self._live_signal_shapes[var]

            if i is not None:
                i_layout = from_method_layout(i)
                # check if the input layout matches the i_layout_from_pipeline
                if i_layout.members != i_layout_from_pipeline:
                    raise TypeError(
                        "Pipeline stage function has an input layout that does not match "
                        "the live signal shapes in the pipeline"
                    )
            else:
                i_layout = from_method_layout(i_layout_from_pipeline.items())

            o_layout = from_method_layout(o)

            method = Method(
                name=name or f"pipeline_stage_{len(self._stages)}",
                i=i_layout,
                o=o_layout,
                src_loc=src_loc,
            )
            def_method(m, method)(func)

            self.call_method(method, src_loc=src_loc, ready=ready, no_dependency=no_dependency)

        return decorator

    def custom_stage(self, src_loc: int | SrcLoc = 0):
        """Add a custom stage to the pipeline.

        NOTE: This is power-user functionality that allows you to customize
        the functionality of the pipeline. Only use this if any other function
        doesn't provide your needs.

        The expected function interface of the wrapped function is:

        .. highlight:: python
        .. code-block:: python

            @p.custom_stage()
            def _(previous_stage_possible_shapes: dict[str, ShapeLike]):
                # previous_stage_possible_shapes are the signals that can be provided by
                # previous stages

                # This part of the function is called by the decorator, so any things that should
                # be bound from the context around should be re-assigned here

                # We need to specify the signal shapes that this stage can output/pass through.
                # This is the last stage where we can do any modifications to current `Module`.
                this_stage_possible_shapes: Mapping[str, ShapeLike]
                m, push = yield this_stage_possible_shapes

                # Please note that push can have some elements from this_stage_possible_shapes missing
                # due to next stages not using those signals

                # This part of the function will execute after the elaboration of current module
                # and after pipeline being soft-frozen - the only allowed operations on pipeline
                # is adding external clear methods (:meth:`add_external_clear`)

                # After getting `m : TModule`, and `push : Method` we must implement the stage by
                # calling `push` method whenever the stage wants to output and creating a `pull`
                # method that is called when the stage wants inputs.

                # Any additional clear methods can still be registered via :meth:`add_external_clear`

                # The `pull` method needs to be returned at the end
                return pull

        Please note that due to this mechanism not knowing the generated fields from this stage
        at the time of calling, the shape and variable availability checks are not performed for all
        later stages until the elaboration time. This can cause degradation in debugging experience.

        Please also note that the final part of the body will probably be called after current's module
        elaboration, as such use of caller's ``TModule`` should be avoided.

        Returns
        -------
        Callable
            decorator around the stage descriptor
        """
        src_loc = SourceLocation.get(src_loc)

        def decorator(
            func: Callable[[dict[str, ShapeLike]], Generator[Mapping[str, ShapeLike], tuple[TModule, Method], Method]],
        ):
            gen = func(self._live_signal_shapes)

            def stage_impl(m: TModule, push: Method) -> Method:
                try:
                    gen.send((m, push))
                except StopIteration as e:
                    return e.value
                assert False, f"Custom stage from {src_loc} did not return the pull method"

            self._add_custom_stage(next(gen), stage_impl, src_loc)

        return decorator

    def connector(self, connector: Callable[[MethodLayout], _ConnectorModule]) -> None:
        """Insert a custom connector module after the current pipeline stage.

        Parameters
        ----------
        connector : Callable[[MethodLayout], _ConnectorModule]
            The factory function that takes a layout and creates the connector.

        Returns
        -------
        None

        Raises
        ------
        RuntimeError
            If a custom connector is added twice for the same stage.
        """
        if self._frozen:
            raise RuntimeError("Called `connector` on frozen pipeline")

        if self._next_connector is not None:
            raise RuntimeError("Connector was added twice for the same stage")

        self._next_connector = connector

    def fifo(self, depth: int, *, src_loc: int | SrcLoc = 0):
        """Insert a FIFO buffer after the current pipeline stage.

        Sugar around :meth:`connector` that adds a FIFO buffer with the given depth.

        Parameters
        ----------
        depth : int
            The number of elements the FIFO can buffer.
        src_loc : int | SrcLoc
            Source location for debugging. Default: ``0``.

        Returns
        -------
        None

        Raises
        ------
        RuntimeError
            If a custom connector is added twice for the same stage.
        """
        if self._frozen:
            raise RuntimeError("Called `fifo` on frozen pipeline")

        src_loc = SourceLocation.get(src_loc)
        self.connector(lambda layout: BasicFifo(layout, depth, src_loc=src_loc))

    def add_external_clear(self, method: Method) -> None:
        """Add an external clear method that can be called to clear the pipeline state.

        When pipeline interacts with external modules, for clear to actually work, all
        those need to be cleared as well. This method allows you to add external clear
        methods to the pipeline, so when `clear` is called on the pipeline, it also
        calls those methods.

        Parameters
        ----------
        method : Method
            The clear method to add. It cannot have input or output fields.

        Returns
        -------
        None

        Raises
        ------
        ValueError
            If the clear method has input or output fields.
        """
        if self._clear_frozen:
            raise RuntimeError("Called `add_external_clear` on frozen pipeline")

        if method.layout_in.members or method.layout_out.members:
            raise ValueError("Clear methods cannot have input or output fields")
        self._clear_methods.append(method)

    def get_live_signals(self) -> list[dict[str, ShapeLike]]:
        """Get the live signals at each point in the pipeline, with their types.

        This can be used to inspect the pipeline layout before finalization.

        Returns
        -------
        list[dict[str, ShapeLike]]
            A list of live variable dicts, one per node.  Each dict maps field names to their types.
        """
        self._finalize()
        return [push.layout_in.members for push in self._stage_push]

    def _finalize(self) -> TModule:
        if self._frozen:
            assert self._m is not None
            return self._m
        self._frozen = True
        self._m = m = TModule()

        if not self._stages:
            return self._m

        stage_push = []
        stage_pull = []

        # stage 1 -> find required signal names
        live_layout = data.StructLayout({})
        for stage_info in reversed(self._stages):
            push = Method(i=live_layout)
            pull = stage_info.stage_gen(m, push)
            assert pull.layout_in.members == {}
            stage_push.append(push)
            stage_pull.append(pull)
            live_layout = pull.layout_out

        self._stage_push = list(reversed(stage_push))
        self._stage_pull = list(reversed(stage_pull))

        if live_layout.members:
            raise RuntimeError(f"Pipeline could not satisfy following inputs: {live_layout.members}")

        live_set_per_stage = [push.layout_in.members for push in self._stage_push]

        # check if there are any moments in the pipeline where there are no live variables
        # (besides the end)
        #
        # This could be useful to allow only 'done' signals to some later part of the pipeline
        if not self.allow_empty and not all(live_set_per_stage[:-1]):
            raise RuntimeError(
                "There are points in the pipeline where there are no live variables. "
                "If this is intentional, set allow_empty=True."
            )

        assert not live_set_per_stage[-1], "There should be no live variables after the end of the pipeline"
        assert len(live_set_per_stage) == len(self._stages), "There should be one live variable dict per node"

        return self._m

    def elaborate(self, platform) -> TModule:
        m = self._finalize()

        self._clear_frozen = True
        clear_methods = self._clear_methods.copy()

        if self._stages:

            @def_method(m, self._stage_pull[0])
            def _():
                pass

            @def_method(m, self._stage_push[-1])
            def _():
                pass

        for i in range(1, len(self._stages)):
            stage = self._stages[i]
            prev_push = self._stage_push[i - 1]
            curr_read = self._stage_pull[i]

            m.submodules[f"{i}_connector"] = connector = stage.connector(prev_push.layout_in)
            prev_push.provide(connector.write)
            curr_read.provide(connector.read)

            clear_methods.append(connector.clear)

        @def_method(m, self.clear, nonexclusive=True)
        def _():
            for clear_method in clear_methods:
                clear_method(m)

        return m

    def _add_node(
        self,
        node: _PipelineNodeProtocol,
        ready: ValueLike,
        no_dependency: bool,
        transpose: Sequence[str],
        src_loc: SourceLocation,
    ) -> None:
        if transpose:
            node = _TransposedNode(node, transpose)

        gen = node.get_generated_fields()
        req = node.get_required_fields()

        if no_dependency and req:
            raise ValueError("No-dependency nodes cannot have required signals")

        for k, v in req.items():
            if k not in self._live_signal_shapes:
                raise ValueError(f"Input signal {k} from {src_loc} is required but not provided")

            if self._live_signal_shapes[k] != v:
                raise ValueError(
                    f"Input signal {k} from {src_loc} has incompatible shape: "
                    f"expected {v!r}, got {self._live_signal_shapes[k]!r}"
                )

        live_here = dict(self._live_signal_shapes)

        def stage_gen(m: TModule, push: Method):
            pull_items = req.keys() | (push.layout_in.members.keys() - gen.keys())
            pull = Method(o=[(k, live_here[k]) for k in pull_items])

            in_layout = data.StructLayout(gen)
            out_layout = data.StructLayout(req)
            stage_method = Method(i=in_layout, o=out_layout)

            @def_method(m, stage_method, ready=ready)
            def _(arg):
                prev_signals = pull(m)
                next_signals = {k: arg[k] if k in gen else prev_signals[k] for k in push.layout_in.members}
                push(m, next_signals)
                return {k: prev_signals[k] for k in req}

            if no_dependency:
                nodep = Pipe(stage_method.layout_in)
                node.finalize(m, nodep.write)
                m.submodules += [nodep, ConnectTrans.create(nodep.read, stage_method)]
                self.add_external_clear(nodep.clear)
            else:
                node.finalize(m, stage_method)

            return pull

        self._add_custom_stage(self._live_signal_shapes | gen, stage_gen, src_loc)

    def _add_custom_stage(
        self,
        new_live_set: Mapping[str, ShapeLike],
        stage_gen: Callable[[TModule, Method], Method],
        src_loc: SourceLocation,
    ) -> None:
        if self._frozen:
            raise RuntimeError(f"Tried to add a stage {src_loc} after PipelineBuilder finalization")

        self._live_signal_shapes = dict(new_live_set)

        connector = self._next_connector or self._default_connector
        self._next_connector = None

        self._stages.append(
            self._StageInfo(
                src_loc=src_loc,
                stage_gen=stage_gen,
                connector=connector,
            )
        )
