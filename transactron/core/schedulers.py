from amaranth import *
from typing import TYPE_CHECKING
from transactron.utils import *

if TYPE_CHECKING:
    from .manager import TransactionGraph, TransactionGraphCC, PriorityOrder

__all__ = ["eager_deterministic_cc_scheduler", "trivial_roundrobin_cc_scheduler"]


def eager_deterministic_cc_scheduler(
    gr: "TransactionGraph", cc: "TransactionGraphCC", porder: "PriorityOrder"
) -> Module:
    """eager_deterministic_cc_scheduler

    This function generates an eager scheduler for the transaction
    subsystem. It isn't fair, because it starts transactions using
    transaction index in `cc` as a priority. Transaction with the lowest
    index has the highest priority.

    If there are two different transactions which have no conflicts then
    they will be started concurrently.

    Parameters
    ----------
    gr : TransactionGraph
        Graph of conflicts between transactions, where vertices are transactions and edges are conflicts.
    cc : TransactionGraphCC
        Connected components of the graph `gr` for which scheduler
        should be generated.
    porder : PriorityOrder
        Linear ordering of transactions which is consistent with priority constraints.
    """
    m = Module()
    ccl = sorted(cc, key=lambda transaction: porder[transaction])

    requests = {transaction: Signal(name=f"{transaction.name}_request") for transaction in ccl}
    m.d.comb += [request.eq(transaction.ready & transaction.runnable) for transaction, request in requests.items()]

    blockers = {transaction: [t for t in ccl[:k] if t in gr[transaction]] for k, transaction in enumerate(ccl)}

    for transaction in ccl:
        conflicts = list[Value]()
        for blocker in blockers[transaction]:
            remaining = [t for t in blockers[blocker] if t not in gr[transaction]]
            if len(remaining) == len(blockers[blocker]):
                conflicts.append(blocker.run)
            else:
                conflicts.append(requests[blocker] & ~Cat(t.run for t in remaining).any())
        m.d.comb += transaction.run.eq(requests[transaction] & ~Cat(conflicts).any())
    return m


def trivial_roundrobin_cc_scheduler(
    gr: "TransactionGraph", cc: "TransactionGraphCC", porder: "PriorityOrder"
) -> Module:
    """trivial_roundrobin_cc_scheduler

    This function generates a simple round-robin scheduler for the transaction
    subsystem. In a one cycle there will be at most one transaction granted
    (in a given connected component of the conflict graph), even if there is
    another ready, non-conflicting, transaction. It is mainly for testing
    purposes.

    Parameters
    ----------
    gr : TransactionGraph
        Graph of conflicts between transactions, where vertices are transactions and edges are conflicts.
    cc : TransactionGraphCC
        Connected components of the graph `gr` for which scheduler
        should be generated.
    porder : PriorityOrder
        Linear ordering of transactions which is consistent with priority constraints.
    """
    m = Module()
    rr = OneHotRoundRobin(len(cc))
    m.submodules.rr = rr
    for k, transaction in enumerate(cc):
        m.d.comb += rr.requests[k].eq(transaction.ready & transaction.runnable)
        m.d.comb += transaction.run.eq(rr.grant[k] & rr.valid)
    return m
