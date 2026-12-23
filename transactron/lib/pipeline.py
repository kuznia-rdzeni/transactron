from collections.abc import Callable, Mapping, Sequence, Generator
from dataclasses import dataclass
from inspect import Parameter, signature
from typing import NotRequired, Protocol, TypedDict, Unpack, final, cast, Any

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
    def get_required_fields(self) -> Mapping[str, ShapeLike | None]: ...

    def get_generated_fields(self) -> Mapping[str, ShapeLike]: ...

    def resolve(self, in_shapes: dict[str, ShapeLike]):
        pass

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


@final
class _StageNode(_PipelineNodeProtocol):
    """Descriptor for a node where the pipeline creates a method."""

    def __init__(
        self,
        in_shapes: dict[str, ShapeLike | None],
        out_shapes: dict[str, ShapeLike],
        name: str,
        src_loc: SrcLoc,
        m: TModule,
        method_body: Callable,
    ):
        self.in_shapes = in_shapes
        self.out_shapes = out_shapes
        self.method_body = method_body
        self.name = name
        self.src_loc = src_loc
        self.m = m
        self.method = None

    def get_required_fields(self):
        return self.in_shapes

    def get_generated_fields(self):
        return self.out_shapes

    def resolve(self, in_shapes: dict[str, ShapeLike]):
        if self.method is not None:
            return

        i = data.StructLayout({k: in_shapes[k] for k in self.in_shapes.keys()})
        o = data.StructLayout(self.out_shapes)
        self.method = Method(i=i, o=o, name=self.name, src_loc=self.src_loc)
        def_method(self.m, self.method)(self.method_body)

    def finalize(self, m: TModule, method: Method) -> None:
        assert self.method is not None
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
        gen = node.get_generated_fields()
        req = node.get_required_fields()

        # transpose node must have all inputs/outputs known beforehand
        if any(s is None for s in gen.values()):
            raise ValueError("Transpose nodes must have inputs' shapes known before finalization")

        present = gen.keys() | req.keys()
        if missing := set(fields) - present:
            raise ValueError(f"Fields {missing} to transpose are not in the method layout")

        self.req = cast(dict[str, ShapeLike], dict(req))
        self.gen = dict(gen)

    def get_required_fields(self):
        return _columns_layout(self.req, self.fields)

    def get_generated_fields(self):
        return _columns_layout(self.gen, self.fields)

    def resolve(self, in_shapes):
        self.node.resolve(_columns_layout(in_shapes, self.fields))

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

type _StageGenerator = Callable[
    [set[str]],
    Generator[
        set[str] | Mapping[str, ShapeLike], Mapping[str, ShapeLike] | tuple[TModule, Method, Method], list[Method]
    ],
]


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
        stage_gen: _StageGenerator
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
        src_loc : int | SrcLoc, optional
            How many stack frames deep the source location is taken from.
            Alternatively, the source location to use instead of the default.
        """
        self.allow_unused: bool = allow_unused
        self.allow_empty: bool = allow_empty
        self.src_loc: SourceLocation = SourceLocation.get(src_loc)

        self._frozen = False
        self._clear_frozen = False
        self._stage_shapes = []
        self._stage_gens = []

        self._stages: list[PipelineBuilder._StageInfo] = []
        self._any_custom: bool = False
        self._live_signal_shapes: dict[str, ShapeLike] = {}

        self._next_connector = None
        self._default_connector = default_connector

        self._clear_methods = []
        self.clear = Method()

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
        transpose: Sequence[str] = (),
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
        **kwargs
            Additional keyword arguments are passed to :meth:`call_method` when the stage is registered.

        Returns
        -------
        Callable
            A decorator that wraps the stage function and registers it with the pipeline.
            The decorator can be further modified by :meth:`fifo` before registration.
        """
        src_loc = SourceLocation.get(src_loc)

        def decorator(func: Callable[..., AssignArg | None]) -> None:
            params = signature(func).parameters
            i_layout_from_pipeline: dict[str, ShapeLike | None] = {}
            va_args_type = None
            for p in params.values():
                if p.name == "arg":
                    va_args_type = "named 'arg'"
                    break
                elif p.kind == Parameter.VAR_KEYWORD:
                    va_args_type = "**kwargs"
                    break

                if p.name not in self._live_signal_shapes:
                    if not self._any_custom:
                        raise TypeError(
                            f"Pipeline stage function has parameter {p.name} that is not a live signal in the pipeline"
                        )

                    i_layout_from_pipeline[p.name] = None
                else:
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

            i_layout = from_method_layout(i).members if i is not None else i_layout_from_pipeline
            o_layout = from_method_layout(o).members

            node = _StageNode(
                in_shapes=cast(dict[str, ShapeLike | None], i_layout),
                out_shapes=o_layout,
                name=name or f"pipeline_stage_{len(self._stages)}",
                src_loc=src_loc,
                m=m,
                method_body=func,
            )
            self._add_node(node, ready, no_dependency=no_dependency, transpose=transpose, src_loc=src_loc)

        return decorator

    def custom_stage(self, src_loc: int | SrcLoc = 0):
        """Add a custom stage to the pipeline.

        NOTE: This is power-user functionality that allows you to customize
        the functionality of the pipeline. Only use this is any other function
        doesn't provide your needs.

        The expected function interface of the wrapped function is:
        .. highlight:: python
        .. code-block:: python

            @p.custom_stage
            def _(next_stage_requires):
                # next_stage_requires is the set of the names of signals required
                # by the rest of the pipeline

                # we need to specify the input signal names that this stage requires,
                # in return we get the shapes of the inputs we requested (map name->shape)
                this_stage_input_shapes = yield this_stage_requires

                # this is the last stage where we can do any modifications to current `Module`

                # we must return the shapes of the outputs we produce, in return we get
                # methods for getting the previous stage's inputs and pushing the outputs
                m, pull, push = yield this_stage_output_shapes

                # at this point we are expected to create transaction/-s that will use those methods

                # optionally additional clear methods can be returned
                # return [clear1, clear2]

        Please note that due to this mechanism not knowing the generated fields from this stage
        at the time of calling, the shape and variable availability checks are not performed for all
        later stages until the elaboration time. This can cause degradation in debugging experience.

        Please also note that the final part of the body will probably be called after current's module
        elaboration, as such use of caller's ``TModule`` should be avoided.

        If this function is ever called, :meth:``finalize`` must be called too.

        Returns
        -------
        Callable
            decorator around the stage descriptor
        """
        src_loc = get_src_loc(src_loc)

        def decorator(func: _StageGenerator):
            self._add_custom_stage(func, src_loc)

            # after this stage we don't know live signals
            self._live_signal_shapes = {}
            self._any_custom = True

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
        self.finalize()
        return self._stage_shapes

    def finalize(self):
        """Check the shapes of the inputs. Only needed when using :meth:``custom_stage``."""
        if self._frozen:
            return
        self._frozen = True

        stage_gens: list[Generator[Any, Any, list[Method]]] = []

        # stage 1 -> find required signal names
        live_set = set()
        live_set_per_stage: list[set[str]] = []
        for stage_info in reversed(self._stages):
            live_set_per_stage.append(live_set.copy())
            stage_gen = stage_info.stage_gen(live_set)
            live_set = next(stage_gen)
            stage_gens.append(stage_gen)

            if not isinstance(live_set, set) or any(not isinstance(e, str) for e in live_set):
                raise RuntimeError(f"Stage ({stage_info.src_loc}) didn't return set[str]")

        stage_gens.reverse()
        live_set_per_stage.reverse()

        if live_set:
            raise RuntimeError(f"Pipeline could not satisfy following inputs: {live_set}")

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

        # stage 2 -> find signal shapes
        stage_shapes = []
        live_shapes = {}
        for i, stage in enumerate(stage_gens):
            live_shapes = stage.send(live_shapes)
            stage_shapes.append(live_shapes.copy())

            # check contract
            if not isinstance(live_shapes, dict):
                raise RuntimeError(f"Stage {i} ({self._stages[i].src_loc}) didn't return a dict of shapes")

            if live_shapes.keys() != live_set_per_stage[i]:
                raise RuntimeError(
                    f"Stage {i} ({self._stages[i].src_loc}) didn't return the same set of signals the second time"
                )

        self._stage_shapes = stage_shapes
        self._stage_gens = stage_gens

    def elaborate(self, platform) -> TModule:
        if self._any_custom and not self._frozen:
            raise RuntimeError(f"Pipeline ({self.src_loc}) has custom stages, but finalize was not called")

        self.finalize()
        self._clear_frozen = True

        m = TModule()

        clear_methods = self._clear_methods.copy()

        live_types = self.get_live_signals()

        read_methods: list[Method | None] = [None] * len(self._stages)
        write_methods: list[Method | None] = [None] * len(self._stages)

        for i in range(len(self._stages) - 1):
            read_methods[i + 1] = Method(name=f"{i}_pipeline_read", o=live_types[i].items())
            write_methods[i] = Method(name=f"{i}_pipeline_write", i=live_types[i].items())

        pipeline_start = Method()

        @def_method(m, pipeline_start)
        def _():
            pass

        pipeline_end = Method()

        @def_method(m, pipeline_end)
        def _():
            pass

        read_methods[0] = pipeline_start
        write_methods[-1] = pipeline_end

        for i, stage_info in enumerate(self._stages):
            stage_gen = self._stage_gens[i]
            read = read_methods[i]
            write = write_methods[i]

            try:
                stage_gen.send((m, read, write))
                raise RuntimeError(f"Stage ({stage_info.src_loc}) should end after getting pull and push methods")
            except StopIteration as e:
                clear_methods += e.value

        for i in range(1, len(self._stages)):
            stage = self._stages[i]
            prev_write = write_methods[i - 1]
            curr_read = read_methods[i]
            assert curr_read is not None
            assert prev_write is not None

            m.submodules[f"{i}_connector"] = connector = stage.connector(prev_write.layout_in)
            prev_write.provide(connector.write)
            curr_read.provide(connector.read)

            clear_methods.append(connector.clear)

        @def_method(m, self.clear, nonexclusive=True)
        def _():
            for clear_method in clear_methods:
                _ = clear_method(m)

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

        def check_against(signal_shapes, strict):
            for k, v in req.items():
                if strict and k not in signal_shapes:
                    raise ValueError(f"Input signal {k} from {src_loc} is required but not provided")

                if v is not None and signal_shapes[k] != v:
                    raise ValueError(
                        f"Input signal {k} from {src_loc} has incompatible shape: "
                        f"expected {v!r}, got {signal_shapes[k]!r}"
                    )

        # check for early errors
        check_against(self._live_signal_shapes, strict=not self._any_custom)
        self._live_signal_shapes.update(gen)

        if not self._any_custom:
            node.resolve(self._live_signal_shapes)

        def stage_gen(next_required_fields: set[str]):
            this_required_fields = next_required_fields - gen.keys() | req.keys()

            if not self.allow_unused:
                # check if we are generating a field that is never used
                unused = gen.keys() - next_required_fields
                if unused:
                    raise ValueError(
                        f"Pipeline node from {src_loc} generates fields {unused} which are not used by any later node"
                    )

            input_shapes = yield this_required_fields
            assert input_shapes.keys() == this_required_fields
            check_against(input_shapes, strict=True)

            full_req = {k: input_shapes[k] for k in req}
            node.resolve(full_req)

            in_layout = data.StructLayout(gen)
            out_layout = data.StructLayout(full_req)
            stage_method = Method(i=in_layout, o=out_layout)

            output_shapes = {k: gen[k] if k in gen else input_shapes[k] for k in next_required_fields}

            m, pull, push = yield output_shapes

            @def_method(m, stage_method, ready=ready)
            def _(arg):
                prev_signals = pull(m)
                next_signals = {k: arg[k] if k in gen else prev_signals[k] for k in push.layout_in.members}
                push(m, next_signals)
                return {k: prev_signals[k] for k in full_req}

            clears = []
            if no_dependency:
                nodep = Pipe(stage_method.layout_in)
                node.finalize(m, nodep.write)
                m.submodules += [nodep, ConnectTrans.create(nodep.read, stage_method)]
                clears += [nodep.clear]
            else:
                node.finalize(m, stage_method)

            return clears

        self._add_custom_stage(stage_gen, src_loc)

    def _add_custom_stage(
        self,
        stage_gen: _StageGenerator,
        src_loc: SrcLoc,
    ) -> None:
        if self._frozen:
            raise RuntimeError(f"Tried to add a stage {src_loc} after PipelineBuilder finalization")

        connector = self._next_connector or self._default_connector
        self._next_connector = None

        self._stages.append(
            self._StageInfo(
                src_loc=src_loc,
                stage_gen=stage_gen,
                connector=connector,
            )
        )
