from enum import Enum, auto
from dataclasses import KW_ONLY, dataclass
from typing import (
    Protocol,
    runtime_checkable,
)

from transactron.graph import Owned
from transactron.utils.transactron_helpers import SourceLocation


__all__ = ["Priority", "TransactionBase"]


class Priority(Enum):
    #: Conflicting transactions/methods don't have a scheduling order.
    UNDEFINED = auto()
    #: Left transaction/method is scheduled before the right one.
    LEFT = auto()
    #: Right transaction/method is scheduled before the left one.
    RIGHT = auto()


@dataclass
class RelationBase[T: TransactionBase]:
    _: KW_ONLY
    end: T
    priority: Priority = Priority.UNDEFINED
    conflict: bool = False
    ready_dependent: bool = False
    silence_warning: bool = False


@dataclass
class Relation[T: TransactionBase](RelationBase[T]):
    _: KW_ONLY
    start: T


@runtime_checkable
class TransactionBase[T: TransactionBase](Owned, Protocol):
    src_loc: SourceLocation
    relations: list[RelationBase[T]]
    simultaneous_list: list[T]
    independent_list: list[T]

    def __init__(self, *, src_loc: SourceLocation):
        self.src_loc = src_loc
        self.relations = []
        self.simultaneous_list = []
        self.independent_list = []

    def add_conflict(self, end: T, priority: Priority = Priority.UNDEFINED) -> None:
        r"""Registers a conflict.

        Record that the given `Transaction` or `Method` cannot execute
        simultaneously with this `Method` or `Transaction`. Typical reason
        is using a common resource (register write or memory port).

        Parameters
        ----------
        end: Transaction or Method
            The conflicting `Transaction` or `Method`
        priority: Priority, optional
            Scheduling order between the conflicting `Transaction`\s or
            `Method`\s. The left one is this `Transaction` or `Method`,
            the right one is `end`. Defaults to no scheduling order.
        """
        self.relations.append(
            RelationBase(end=end, priority=priority, conflict=True, silence_warning=self.owner != end.owner)
        )

    def schedule_before(self, end: T, *, ready_dependent: bool = False) -> None:
        """Adds a priority relation.

        Record that this `Transaction` or `Method` needs to be
        scheduled before the given `Method` or `Transaction`, without adding
        a conflict. Typical reason is data forwarding.

        Parameters
        ----------
        end: Transaction or Method
            The other `Transaction` or `Method`
        ready_dependent: bool
            If true, the manager additionally requires the relation source
            to be ready when scheduling the destination transaction.
        """
        self.relations.append(
            RelationBase(
                end=end,
                priority=Priority.LEFT,
                conflict=False,
                ready_dependent=ready_dependent,
                silence_warning=self.owner != end.owner,
            )
        )

    def simultaneous(self, *others: T) -> None:
        r"""Adds simultaneity relations.

        The given `Transaction`\s or `Method``\s will execute simultaneously
        (in the same clock cycle) with this `Transaction` or `Method`.

        Parameters
        ----------
        *others: Transaction or Method
            The `Transaction`\s or `Method`\s to be executed simultaneously.
        """
        self.simultaneous_list += others
        for other in others:
            other.simultaneous_list.append(self)  # type: ignore

    def simultaneous_alternatives(self, *others: T) -> None:
        r"""Adds exclusive simultaneity relations.

        Each of the given `Transaction`\s or `Method``\s will execute
        simultaneously (in the same clock cycle) with this `Transaction` or
        `Method`. However, each of the given `Transaction`\s or `Method`\s
        will be separately considered for execution.

        Parameters
        ----------
        *others: Transaction or Method
            The `Transaction`\s or `Method`\s to be executed simultaneously,
            but mutually exclusive, with this `Transaction` or `Method`.
        """
        self.simultaneous(*others)
        others[0]._independent(*others[1:])

    def _independent(self, *others: T) -> None:
        r"""Adds independence relations.

        This `Transaction` or `Method`, together with all the given
        `Transaction`\s or `Method`\s, will never be considered (pairwise)
        for simultaneous execution.

        Warning: this function is an implementation detail, do not use in
        user code.

        Parameters
        ----------
        *others: Transaction or Method
            The `Transaction`\s or `Method`\s which, together with this
            `Transaction` or `Method`, need to be independently considered
            for execution.
        """
        self.independent_list += others
