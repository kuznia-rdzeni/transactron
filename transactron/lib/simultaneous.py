from amaranth import *
from amaranth_types import ValueLike

from ..utils import SrcLoc, SourceLocation
from ..core import TModule, Transaction, Body
from contextlib import contextmanager

__all__ = [
    "condition",
]


@contextmanager
def condition(m: TModule, *, nonblocking: bool = False, priority: bool = False):
    """Conditions using simultaneous transactions.

    This context manager allows to easily define conditions utilizing
    nested transactions and the simultaneous transactions mechanism.
    It is similar to Amaranth's `If`, but allows to call different and
    possibly overlapping method sets in each branch. Each of the branches is
    defined using a separate nested transaction.

    Inside the condition body, branches can be added, which are guarded
    by Boolean conditions. A branch is considered for execution if its
    condition is true and the called methods can be run. A catch-all,
    default branch can be added, which can be executed only if none of
    the other branches execute. The condition of the default branch is
    the negated alternative of all the other conditions.

    Parameters
    ----------
    m : TModule
        A module where the condition is defined.
    nonblocking : bool
        States that the condition should not block the containing method
        or transaction from running, even when none of the branch
        conditions is true. In case of a blocking method call, the
        containing method or transaction is still blocked.
    priority : bool
        States that when conditions are not mutually exclusive and multiple
        branches could be executed, the first one will be selected. This
        influences the scheduling order of generated transactions.

    Examples
    --------
    .. highlight:: python
    .. code-block:: python

        with condition(m) as branch:
            with branch(cond1):
                ...
            with branch(cond2):
                ...
            with branch():  # default, optional
                ...
    """
    this = Body.get()
    transactions = list[Body]()
    last = False
    conds = list[Signal]()

    @contextmanager
    def add_transaction(mod: TModule, cond: ValueLike, src_loc: SrcLoc):
        ready = Signal()
        m.d.top_comb += ready.eq(Value.cast(cond).bool())
        conds.append(ready)
        name = f"{this.name}_cond{len(transactions)}"
        with Transaction(name=name, src_loc=src_loc).body(mod, ready=ready) as transaction:
            yield
        if transactions and priority:
            transactions[-1].schedule_before(transaction._body)
        transactions.append(transaction._body)

    @contextmanager
    def branch(cond: ValueLike | None = None, *, src_loc: int | SrcLoc = 1):
        nonlocal last
        if last:
            raise RuntimeError("Condition clause added after catch-all")
        with add_transaction(m, cond if cond is not None else ~Cat(*conds).any(), SourceLocation.get(src_loc)):
            yield
        if cond is None:
            last = True

    yield branch

    # The extra transaction runs when the condition is nonblocking and none
    # of the branch conditions is true, or when the condition is placed under
    # an inactive control structure (e.g. `m.If`), so that the containing body
    # is not blocked. In the latter case, it is defined in a separate module,
    # so that its readiness is not guarded by the control structure.
    under_ctrl = len(m.ctrl_path.path) > len(this.ctrl_path.path) + 1
    if nonblocking and not last or under_ctrl:
        active = Signal()
        m.d.av_comb += active.eq(1)
        extra_m = m
        if under_ctrl:
            m.submodules += (extra_m := TModule())
        with add_transaction(extra_m, ~active | nonblocking & ~Cat(*conds).any(), SourceLocation.get(1)):
            pass

    this.simultaneous_alternatives(*transactions)
