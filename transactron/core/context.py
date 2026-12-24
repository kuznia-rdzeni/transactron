from collections.abc import Callable
from typing import cast, overload
from warnings import deprecated

from amaranth import *
from amaranth.lib.wiring import Component, connect, flipped

from amaranth_types import AbstractComponent, HasElaborate

from .manager import TransactionManager
from .keys import TransactionManagerKey

from transactron.utils import DependencyContext, DependencyManager, silence_mustuse


__all__ = ["TransactronContextComponent", "TransactronContextElaboratable"]


class TransactronContextElaboratable[T: HasElaborate](Elaboratable):
    r"""Top-level Elaboratable for Transactron projects.

    `TransactronContextElaboratable` is used as wrapper on `Elaboratable`
    classes, which adds support for transactions. It creates a
    `TransactionManager` which will handle transaction scheduling
    and can be used in definition of `Method`\s and `Transaction`\s.
    The `TransactionManager` is stored in a `DependencyManager`.

    The wrapped `Elaboratable` should be passed as a function which constructs
    it. This way, the `DependencyContext` is active both in its constructor
    and during elaboration.

    Examples
    --------
    .. highlight:: python
    .. code-block:: python

        top = TransactronContextElaboratable(lambda: MyCircuit(width=8))
    """

    @overload
    def __init__(
        self,
        elaboratable: Callable[[], T],
        dependency_manager: DependencyManager | None = None,
        transaction_manager: TransactionManager | None = None,
    ): ...

    @overload
    def __init__(
        self,
        elaboratable: T,
        dependency_manager: DependencyManager,
        transaction_manager: TransactionManager | None = None,
    ): ...

    @overload
    @deprecated("Pass a function or a dependency manager")
    def __init__(
        self,
        elaboratable: T,
        dependency_manager: None = None,
        transaction_manager: TransactionManager | None = None,
    ): ...

    def __init__(
        self,
        elaboratable: T | Callable[[], T],
        dependency_manager: DependencyManager | None = None,
        transaction_manager: TransactionManager | None = None,
    ):
        """
        Parameters
        ----------
        elaboratable: HasElaborate | Callable[[], HasElaborate]
            The `Elaboratable` which should be wrapped to add support for
            transactions and methods, or a function which constructs it.
        dependency_manager: DependencyManager, optional
            The `DependencyManager` to use inside the transaction module.
            If omitted, a new one is created. Omitting it when passing an
            already constructed object is deprecated.
        transaction_manager: TransactionManager, optional
            The `TransactionManager` to use inside the transaction module.
            If omitted, a new one is created.
        """
        if transaction_manager is None:
            transaction_manager = TransactionManager()
        if dependency_manager is None:
            dependency_manager = DependencyManager()
        self.manager = dependency_manager
        self.manager.add_dependency(TransactionManagerKey(), transaction_manager)
        # Classes have an `elaborate` attribute too, but they need to be called.
        if hasattr(elaboratable, "elaborate") and not isinstance(elaboratable, type):
            self.elaboratable = cast(T, elaboratable)
        else:
            with silence_mustuse(transaction_manager), self.context():
                self.elaboratable = cast(Callable[[], T], elaboratable)()

    def context(self) -> DependencyContext:
        return DependencyContext(self.manager)

    def elaborate(self, platform):
        with silence_mustuse(self.manager.get_dependency(TransactionManagerKey())):
            with self.context():
                elaboratable = Fragment.get(self.elaboratable, platform)
                self.transaction_manager = self.manager.get_dependency(TransactionManagerKey())
                elab_transaction_manager = Fragment.get(self.transaction_manager, platform)

        m = Module()

        m.submodules.main_module = elaboratable
        m.submodules.transactionManager = elab_transaction_manager

        return m


class TransactronContextComponent[T: AbstractComponent](TransactronContextElaboratable[T], Component):
    """Top-level component for Transactron projects.

    The `TransactronContextComponent` is a wrapper on `Component` classes,
    which adds Transactron support for the wrapped class. The use
    case is to wrap a top-level module of the project, and pass the
    wrapped module for simulation, HDL generation or synthesis.
    The ports of the wrapped component are forwarded to the wrapper.

    It extends the functionality of `TransactronContextComponent`.
    """

    @overload
    def __init__(
        self,
        component: Callable[[], T],
        dependency_manager: DependencyManager | None = None,
        transaction_manager: TransactionManager | None = None,
    ): ...

    @overload
    def __init__(
        self,
        component: T,
        dependency_manager: DependencyManager,
        transaction_manager: TransactionManager | None = None,
    ): ...

    @overload
    @deprecated("Pass a function or a dependency manager")
    def __init__(
        self,
        component: T,
        dependency_manager: None = None,
        transaction_manager: TransactionManager | None = None,
    ): ...

    def __init__(
        self,
        component: T | Callable[[], T],
        dependency_manager: DependencyManager | None = None,
        transaction_manager: TransactionManager | None = None,
    ):
        """
        Parameters
        ----------
        component: Component | Callable[[], Component]
            The `Component` which should be wrapped to add support for
            transactions and methods, or a function which constructs it.
        dependency_manager: DependencyManager, optional
            The `DependencyManager` to use inside the transaction component.
            If omitted, a new one is created. Omitting it when passing an
            already constructed object is deprecated.
        transaction_manager: TransactionManager, optional
            The `TransactionManager` to use inside the transaction component.
            If omitted, a new one is created.
        """
        TransactronContextElaboratable.__init__(self, component, dependency_manager, transaction_manager)
        Component.__init__(self, self.elaboratable.signature)

    def elaborate(self, platform):
        m = super().elaborate(platform)

        assert isinstance(self.elaboratable, Component)  # for typing
        connect(m, flipped(self), self.elaboratable)

        return m
