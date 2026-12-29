from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence, Collection, Mapping
import re
import textwrap
from dataclasses import dataclass
from functools import cached_property
from os import environ
from amaranth import *
from itertools import chain, combinations, filterfalse, product
import networkx

from transactron.utils import *
from transactron.utils.transactron_helpers import _graph_ccs
from transactron.graph import OwnershipGraph, Direction

from .transaction_base import Priority, Relation, RelationBase
from .body import Body, TBody, MBody
from .transaction import Transaction
from .keys import DefinedMethodsKey, ProvidedMethodsKey, TransactionsKey
from .method import Method
from .tmodule import CtrlPath, TModule
from .schedulers import eager_deterministic_cc_scheduler

__all__ = ["TransactionManager"]

type TransactionGraph = Graph[TBody]
type TransactionGraphCC = GraphCC[TBody]
type PriorityOrder = dict[TBody, int]
# a simultaneity constraint between elements run by two transactions
type SimultaneityEdgeEnds = tuple[tuple[TBody, Body], tuple[TBody, Body]]
type TransactionScheduler = Callable[[TransactionGraph, TransactionGraphCC, PriorityOrder], Module]


def call_paths_exclusive(path1: tuple[CtrlPath, ...], path2: tuple[CtrlPath, ...]):
    common_prefix_len = len(longest_common_prefix(path1, path2))

    if common_prefix_len == len(path1) or common_prefix_len == len(path2):
        return False
    return path1[common_prefix_len].exclusive_with(path2[common_prefix_len])


@dataclass(frozen=True)
class CallInfo:
    ancestors: tuple[MBody, ...]
    call_path: tuple[CtrlPath, ...]
    arg: MethodStruct
    enable_signals: tuple[Value, ...]
    conditional: bool

    @cached_property
    def enable(self) -> Value:
        return Cat(self.enable_signals).all()


class MethodMap:
    def __init__(self, transactions: Iterable[Transaction], methods: Iterable[Method]):
        self.methods_by_transaction = dict[TBody, list[MBody]]()
        self.transactions_by_method = dict[MBody, list[TBody]]()
        self.info_by_call = defaultdict[tuple[TBody, MBody], list[CallInfo]](list)
        self.method_parents = defaultdict[MBody, list[Body]](list)

        def path_str(path: Sequence[MBody]) -> str:
            return " -> ".join(f"{method.name} {method.src_loc}" for method in path)

        def report_cycle(method: MBody, ancestors: tuple[MBody, ...]):
            msg = f"Method '{method.name}' {method.src_loc} calls itself through the following call path:"
            msg += f"\n{path_str(ancestors[ancestors.index(method) :])}"
            raise RuntimeError(msg)

        def report_double_call(
            root: Body,
            method: MBody,
            first_ancestors: tuple[MBody, ...],
            second_ancestors: tuple[MBody, ...],
        ):
            first_path = tuple(reversed(first_ancestors))
            second_path = tuple(reversed(second_ancestors))

            lcp_len = len(longest_common_prefix(first_path, second_path))
            lca_node = first_path[lcp_len - 1] if lcp_len > 0 else root

            msg = f"Method '{method.name}' {method.src_loc} called twice from '{lca_node.name}' {lca_node.src_loc}"
            msg += f"\nFirst call path: {path_str(first_path[lcp_len:])}"
            msg += f"\nSecond call path: {path_str(second_path[lcp_len:])}"
            raise RuntimeError(msg)

        def validate_root_call_tree(root: Body):
            call_sights = defaultdict[MBody, list[tuple[tuple[MBody, ...], tuple[CtrlPath, ...]]]](list)

            def rec_root(source: Body, ancestors: tuple[MBody, ...], call_path: tuple[CtrlPath, ...]):
                for method_obj, calls in source.method_calls.items():
                    method = MBody(method_obj._body)
                    for call_ctrl_path, _, _ in calls:
                        new_ancestors = (method, *ancestors)
                        new_call_path = (*call_path, call_ctrl_path)

                        if method in ancestors:
                            report_cycle(method, new_ancestors)

                        for old_ancestors, old_call_path in call_sights[method]:
                            if not method.nonexclusive and not call_paths_exclusive(old_call_path, new_call_path):
                                report_double_call(root, method, old_ancestors, new_ancestors)

                        call_sights[method].append((new_ancestors, new_call_path))
                        rec_root(method, new_ancestors, new_call_path)

            rec_root(root, (), ())

        def rec(
            transaction: TBody,
            source: Body,
            ancestors: tuple[MBody, ...],
            call_path: tuple[CtrlPath, ...],
            call_enable: tuple[Value, ...],
            conditional: bool,
        ):
            for method_obj, calls in source.method_calls.items():
                method = MBody(method_obj._body)
                for call_ctrl_path, arg_rec, enable_sig in calls:
                    new_ancestors = (method, *ancestors)
                    new_call_path = (*call_path, call_ctrl_path)
                    new_call_enable = (*call_enable, enable_sig)
                    new_conditional = conditional or source.is_conditional(call_ctrl_path)

                    self.info_by_call[(transaction, method)].append(
                        CallInfo(
                            ancestors=new_ancestors,
                            call_path=new_call_path,
                            arg=arg_rec,
                            enable_signals=new_call_enable,
                            conditional=new_conditional,
                        )
                    )

                    if method not in self.methods_by_transaction[transaction]:
                        self.methods_by_transaction[transaction].append(method)
                        self.transactions_by_method[method].append(transaction)
                    rec(transaction, method, new_ancestors, new_call_path, new_call_enable, new_conditional)

        for obj in chain(methods, transactions):
            validate_root_call_tree(obj._body)

        for method in methods:
            self.transactions_by_method[MBody(method._body)] = []

        for transaction in transactions:
            self.methods_by_transaction[TBody(transaction._body)] = []
            rec(TBody(transaction._body), transaction._body, (), (), (), False)

        for transaction_or_method in self.methods_and_transactions:
            for method in transaction_or_method.method_calls.keys():
                self.method_parents[MBody(method._body)].append(transaction_or_method)

    def transactions_for(self, elem: Body) -> Collection[TBody]:
        if elem in self.transactions_by_method:
            return self.transactions_by_method[MBody(elem)]
        else:
            assert elem in self.methods_by_transaction
            return [TBody(elem)]

    @property
    def methods(self) -> Collection[MBody]:
        return self.transactions_by_method.keys()

    @property
    def transactions(self) -> Collection[TBody]:
        return self.methods_by_transaction.keys()

    @property
    def methods_and_transactions(self) -> Iterable[Body]:
        return chain(self.methods, self.transactions)

    @property
    def called_methods(self) -> Collection[MBody]:
        return [method for method, transactions in self.transactions_by_method.items() if transactions]

    def ready_for_transaction(self, trans: TBody) -> Collection[Body]:
        # all bodies that need to be ready for transaction to run
        return [trans] + self.methods_by_transaction[trans]


class TransactionManager(Elaboratable):
    r"""Transaction manager

    This module is responsible for granting `Transaction`\s and running
    `Method`\s. It takes care that two conflicting `Transaction`\s
    are never granted in the same clock cycle.
    """

    def __init__(self, cc_scheduler: TransactionScheduler = eager_deterministic_cc_scheduler):
        self.cc_scheduler = cc_scheduler

    @staticmethod
    def _relations(method_map: MethodMap) -> Sequence[Relation]:
        return [
            Relation(start=elem, **dataclass_asdict(relation))
            for elem in method_map.methods_and_transactions
            for relation in elem.relations
            if relation.end in method_map.methods_and_transactions  # prune relations with uncalled methods
        ]

    @staticmethod
    def _transaction_and_called_methods(method_map: MethodMap, trans: TBody):
        return [trans] + method_map.methods_by_transaction[trans]

    @staticmethod
    def _transactions_exclusive(method_map: MethodMap, trans1: TBody, trans2: TBody):
        tms1 = method_map.ready_for_transaction(trans1)
        tms2 = method_map.ready_for_transaction(trans2)

        # if first transaction is exclusive with the second transaction, or this is true for
        # any called methods, the transactions will never run at the same time
        for tm1, tm2 in product(tms1, tms2):
            if tm1.ctrl_path.exclusive_with(tm2.ctrl_path):
                return True

        return False

    @staticmethod
    def _conflict_graph(method_map: MethodMap) -> tuple[TransactionGraph, PriorityOrder]:
        """_conflict_graph

        This function generates the graph of transaction conflicts. Conflicts
        between transactions can be explicit or implicit. Two transactions
        conflict explicitly, if a conflict was added between the transactions
        or the methods used by them via `add_conflict`. Two transactions
        conflict implicitly if they are both using the same method.

        Created graph is undirected. Transactions are nodes in that graph
        and conflict between two transactions is marked as an edge. In such
        representation connected components are sets of transactions which can
        potentially conflict so there is a need to arbitrate between them.
        On the other hand when two transactions are in different connected
        components, then they can be scheduled independently, because they
        will have no conflicts.

        This function also computes a linear ordering of transactions
        which is consistent with conflict priorities of methods and
        transactions. When priority constraints cannot be satisfied,
        an exception is thrown.

        Returns
        -------
        cgr : TransactionGraph
            Graph of conflicts between transactions, where vertices are transactions and edges are conflicts.
        porder : PriorityOrder
            Linear ordering of transactions which is consistent with priority constraints.
        """

        def calls_nonexclusive(trans1: TBody, trans2: TBody, method: MBody):
            return all(
                common_ancestors[-1].nonexclusive or call_paths_exclusive(call1.call_path, call2.call_path)
                for call1 in method_map.info_by_call[(trans1, method)]
                for call2 in method_map.info_by_call[(trans2, method)]
                if (common_ancestors := longest_common_prefix(call1.ancestors, call2.ancestors))
            )

        cgr: TransactionGraph = {}  # Conflict graph
        pgr: TransactionGraph = {}  # Priority graph

        def add_edge(begin: TBody, end: TBody, priority: Priority, conflict: bool):
            if conflict:
                cgr[begin].add(end)
                cgr[end].add(begin)
            match priority:
                case Priority.LEFT:
                    pgr[end].add(begin)
                case Priority.RIGHT:
                    pgr[begin].add(end)

        for transaction in method_map.transactions:
            cgr[transaction] = set()
            pgr[transaction] = set()

        for method in method_map.methods:
            for transaction1 in method_map.transactions_for(method):
                for transaction2 in method_map.transactions_for(method):
                    if transaction1 is not transaction2 and not calls_nonexclusive(transaction1, transaction2, method):
                        add_edge(transaction1, transaction2, Priority.UNDEFINED, True)

        relations = TransactionManager._relations(method_map)

        for relation in relations:
            start = relation.start
            end = relation.end
            if not relation.conflict:  # relation added with schedule_before
                if end.def_order < start.def_order and not relation.silence_warning:
                    raise RuntimeError(
                        f"{start.name!r} {start.src_loc} scheduled before {end.name!r} {end.src_loc} "
                        "but defined afterwards"
                    )

            for trans_start in method_map.transactions_for(start):
                for trans_end in method_map.transactions_for(end):
                    conflict = relation.conflict and not TransactionManager._transactions_exclusive(
                        method_map, trans_start, trans_end
                    )
                    add_edge(trans_start, trans_end, relation.priority, conflict)

        porder: PriorityOrder = {}

        psorted: list[TBody] = list(
            networkx.lexicographical_topological_sort(networkx.DiGraph(pgr).reverse(), key=lambda t: len(cgr[t]))
        )

        for k, transaction in enumerate(psorted):
            porder[transaction] = k

        return cgr, porder

    @staticmethod
    def _ready_dependencies(method_map: MethodMap) -> Graph[Body]:
        ready_dependencies = defaultdict[Body, set[Body]](set)

        for body in method_map.methods_and_transactions:
            for relation in body.relations:
                if not relation.ready_dependent:
                    continue

                ready_dependencies[relation.end].add(body)

        return ready_dependencies

    @staticmethod
    def _method_calls(
        m: Module, method_map: MethodMap
    ) -> tuple[Mapping[MBody, Sequence[MethodStruct]], Mapping[MBody, Sequence[Value]]]:
        args = defaultdict[MBody, list[MethodStruct]](list)
        runs = defaultdict[MBody, list[Value]](list)

        for source in method_map.methods_and_transactions:
            for method, calls in source.method_calls.items():
                for _, arg, enable in calls:
                    args[method._body].append(arg)
                    runs[method._body].append(source.run & enable)

        return (args, runs)

    @staticmethod
    def _side_condition(method_map: MethodMap, bdds: BddManager, transaction: TBody, elem: Body) -> Bdd:
        """Condition under which `elem` runs when `transaction` runs."""
        if elem is transaction:
            return bdds.true
        calls = method_map.info_by_call[(transaction, MBody(elem))]
        assert calls
        if any(not call.conditional for call in calls):
            return bdds.true
        condition = bdds.false
        for call in calls:
            call_condition = bdds.true
            for enable in call.enable_signals:
                call_condition &= bdds.var(enable)
            condition |= call_condition
        return condition

    @staticmethod
    def _enable_care_set(bdds: BddManager, calls: Iterable[CallInfo]) -> Bdd:
        """Relations between enable signals of the calls which hold because of the control structure."""
        enables = dict[Bdd, CtrlPath]()
        for call in calls:
            for enable, ctrl_path in zip(call.enable_signals, call.call_path):
                enables[bdds.var(enable)] = ctrl_path

        # A call's enable signal is set exactly when the conditions on the call's control path hold,
        # except the `AvoidedIf` conditions guarding transaction and method bodies (see `av_comb` in `TModule`).
        # As `AvoidedIf` has no alternatives, the enables of calls on exclusive control paths (in different
        # branches of an `If`/`Elif`/`Else` chain, different `Case`s of a `Switch` or different `State`s of
        # an `FSM`) are never set together. Also, an enable implies the enables of calls whose control paths
        # are prefixes of the call's control path.
        care = bdds.true
        for (var1, path1), (var2, path2) in combinations(enables.items(), 2):
            if path1.exclusive_with(path2):
                care &= ~(var1 & var2)
            if path1.is_prefix(path2):
                care &= var2.implies(var1)
            if path2.is_prefix(path1):
                care &= var1.implies(var2)
        return care

    @staticmethod
    def _group_enables(
        care: Bdd,
        group: Collection[TBody],
        edges: Iterable[tuple[TBody, Bdd, TBody, Bdd]],
    ) -> dict[TBody, Bdd]:
        """Computes when the transactions in a merged group are enabled.

        For every simultaneity edge between transactions `tr1` and `tr2`,
        whose ends run under conditions `cond1` and `cond2`, the enables
        must satisfy `(e1 & cond1) == (e2 & cond2)`. The greatest solution
        is computed. It is simplified using the care set `care`, which holds
        for all values the conditions can take, so it is exact only where
        `care` holds.
        """
        constraints = defaultdict[TBody, list[tuple[Bdd, TBody, Bdd]]](list)
        for tr1, cond1, tr2, cond2 in edges:
            if tr1 in group and tr2 in group:
                constraints[tr1].append((cond1, tr2, cond2))
                constraints[tr2].append((cond2, tr1, cond1))

        # fixpoint iteration, starting from all transactions enabled
        enables = dict.fromkeys(group, care.manager.true)
        while True:
            new_enables = dict[TBody, Bdd]()
            for transaction, enable in enables.items():
                for cond, other, other_cond in constraints[transaction]:
                    enable &= cond.implies(enables[other] & other_cond)
                new_enables[transaction] = enable
            if new_enables == enables:
                break
            enables = new_enables

        for transaction, enable in enables.items():
            # restricting with variables outside of the support can add them to the result
            support = set(enable.support)
            local_care = care.exists(*(var for var in care.support if var not in support))
            restricted = enable.restrict(local_care)
            if restricted.size < enable.size:
                enables[transaction] = restricted

        return enables

    @staticmethod
    def _merged_enables(
        method_map: MethodMap,
        bdds: BddManager,
        edge_ends: Iterable[SimultaneityEdgeEnds],
        groups: Iterable[Collection[TBody]],
    ) -> dict[TBody, Bdd]:
        """Computes the enables of transactions in merged groups, see `_group_enables`."""
        edge_ends = list(edge_ends)
        side_conditions = {
            end: TransactionManager._side_condition(method_map, bdds, *end) for ends in edge_ends for end in ends
        }
        care = TransactionManager._enable_care_set(
            bdds,
            chain.from_iterable(
                method_map.info_by_call[(tr, MBody(elem))]
                for (tr, elem), cond in side_conditions.items()
                if not cond.is_true
            ),
        )
        edges = [
            (end1[0], side_conditions[end1], end2[0], side_conditions[end2]) for end1, end2 in edge_ends if end1 != end2
        ]
        enables = dict[TBody, Bdd]()
        for group in groups:
            enables |= TransactionManager._group_enables(care, group, edges)
        return enables

    @staticmethod
    def _merged_enable_circuit(
        m: TModule,
        method_map: MethodMap,
        edge_ends: Iterable[SimultaneityEdgeEnds],
        groups: Iterable[Collection[TBody]],
    ) -> dict[TBody, Value]:
        """Generates a circuit computing the enables of transactions in merged groups.

        Transactions which are always enabled are omitted.
        """
        bdds = BddManager(dynamic_reordering=True)
        enables = {
            transaction: enable
            for transaction, enable in TransactionManager._merged_enables(method_map, bdds, edge_ends, groups).items()
            if not enable.is_true
        }
        if not enables:
            return {}
        # BDDs used in the computation are gone, so only the size of the enables is reduced
        bdds.reorder()
        ordered = sorted(enables, key=lambda transaction: transaction.name)
        # transaction names need not be valid attribute names
        names = [re.sub(r"\W", "_", f"enable{i}_{transaction.name}") for i, transaction in enumerate(ordered)]
        network = BddNetwork(**{name: enables[transaction] for name, transaction in zip(names, ordered)})
        m.submodules.enables = network
        return {transaction: getattr(network, name) for name, transaction in zip(names, ordered)}

    def _simultaneous(self):
        method_map = MethodMap(self.transactions, self.methods)

        # remove orderings between simultaneous methods/transactions
        # TODO: can it be done after transitivity, possibly catching more cases?
        for elem in method_map.methods_and_transactions:
            all_sims = frozenset(elem.simultaneous_list)
            elem.relations = list(
                filterfalse(
                    lambda relation: (
                        not relation.conflict and relation.priority != Priority.UNDEFINED and relation.end in all_sims
                    ),
                    elem.relations,
                )
            )

        # step 1: simultaneous and independent sets generation
        independents = defaultdict[TBody, set[TBody]](set)

        for elem in method_map.methods_and_transactions:
            indeps = frozenset[TBody]().union(
                *(frozenset(method_map.transactions_for(ind)) for ind in chain([elem], elem.independent_list))
            )
            for transaction1, transaction2 in product(indeps, indeps):
                independents[transaction1].add(transaction2)

        simultaneous = set[frozenset[TBody]]()
        edge_ends = dict[frozenset[tuple[TBody, Body]], SimultaneityEdgeEnds]()

        all_simultaneous = set[TBody]()
        for elem in method_map.methods_and_transactions:
            for sim_elem in elem.simultaneous_list:
                all_simultaneous.update(method_map.transactions_for(sim_elem))

        for elem in method_map.methods_and_transactions:
            for sim_elem in elem.simultaneous_list:
                for tr1, tr2 in product(method_map.transactions_for(elem), method_map.transactions_for(sim_elem)):
                    if tr1 in independents[tr2]:
                        raise RuntimeError(
                            textwrap.dedent(
                                f"Unsatisfiable simultaneity constraints for '{elem.name}' {elem.src_loc} "
                                f"and '{sim_elem.name}' {sim_elem.src_loc}"
                            )
                        )
                    simultaneous.add(frozenset({tr1, tr2}))
                    edge_ends.setdefault(frozenset({(tr1, elem), (tr2, sim_elem)}), ((tr1, elem), (tr2, sim_elem)))

        # step 2: transitivity computation
        tr_simultaneous = set[frozenset[TBody]]()

        def conflicting(group: frozenset[TBody]):
            return any(tr1 != tr2 and tr1 in independents[tr2] for tr1 in group for tr2 in group)

        q = deque[frozenset[TBody]](simultaneous)

        while q:
            new_group = q.popleft()
            if new_group in tr_simultaneous or conflicting(new_group):
                continue
            q.extend(new_group | other_group for other_group in simultaneous if new_group & other_group)
            tr_simultaneous.add(new_group)

        # step 3: maximal group selection
        def maximal(group: frozenset[TBody]):
            return not any(group.issubset(group2) and group != group2 for group2 in tr_simultaneous)

        # iteration order of sets of bodies differs between runs, definition order doesn't
        final_simultaneous = sorted(
            (tuple(sorted(group, key=lambda tr: tr.def_order)) for group in filter(maximal, tr_simultaneous)),
            key=lambda group: [tr.def_order for tr in group],
        )

        # step 4: convert transactions to methods
        joined_transactions = sorted(set[TBody]().union(*final_simultaneous), key=lambda tr: tr.def_order)

        self.transactions = list(filter(lambda tr: tr._body not in all_simultaneous, self.transactions))

        methods = dict[TBody, Method]()

        m = TModule()
        m._MustUse__silence = True  # type: ignore

        for transaction in joined_transactions:
            method = Method(name=transaction.name, src_loc=transaction.src_loc)
            method._set_impl(transaction)
            DependencyContext.get().add_dependency(ProvidedMethodsKey(), method)
            methods[transaction] = method
            self.methods.append(method)

        # step 5: compute enables of transactions in groups
        enables = self._merged_enable_circuit(m, method_map, edge_ends.values(), final_simultaneous)

        # step 6: construct merged transactions
        with DependencyContext(DependencyManager()):
            for group in final_simultaneous:
                name = "_".join([t.name for t in group])
                with Transaction(name=name).body(m):
                    for transaction in group:
                        methods[transaction](m, enable_call=enables.get(transaction, C(1)))
            self.transactions += DependencyContext.get().get_dependency(TransactionsKey())

        return m

    def elaborate(self, platform):
        self.transactions = DependencyContext.get().get_dependency(TransactionsKey())
        self.methods = DependencyContext.get().get_dependency(DefinedMethodsKey())

        for elem in chain(self.transactions, self.methods):
            for relation in elem.relations:
                elem._body.relations.append(RelationBase(**{**dataclass_asdict(relation), "end": relation.end._body}))
            for elem2 in elem.simultaneous_list:
                elem._body.simultaneous_list.append(elem2._body)
            for elem2 in elem.independent_list:
                elem._body.independent_list.append(elem2._body)
            elem.relations = []
            elem.simultaneous_list = []
            elem.independent_list = []

        # In the following, various problems in the transaction set-up are detected.
        # The exception triggers an unused Elaboratable warning.
        with silence_mustuse(self):
            merge_manager = self._simultaneous()

            method_map = MethodMap(self.transactions, self.methods)
            cgr, porder = TransactionManager._conflict_graph(method_map)

        ready_dependencies = self._ready_dependencies(method_map)

        for transaction in method_map.transactions:
            for dep in ready_dependencies[transaction]:
                if dep in cgr[transaction]:
                    raise RuntimeError(
                        textwrap.dedent(
                            f"""
                        Transaction '{transaction.name}' {transaction.src_loc} is ready
                        dependent on transaction '{dep.name}' {dep.src_loc}, but they are
                        in conflict. This will lead to a deadlock.
                        """
                        )
                    )

        m = Module()
        m._MustUse__silence = True  # type: ignore
        m.submodules.merge_manager = merge_manager

        # Signals assigned here because `method.provide` sometimes needs to be used without a TModule.
        # Unfortunately, assignments across modules seem to cause a performance hit in pysim.
        provided_methods = DependencyContext.get().get_dependency(ProvidedMethodsKey())
        for method in chain(provided_methods):
            m.d.comb += method.ready.eq(method._body.ready)
            m.d.comb += method.run.eq(method._body.run)
            m.d.comb += method.data_in.eq(method._body.data_in)
            m.d.comb += method.data_out.eq(method._body.data_out)

        for transaction in method_map.transactions:

            def validate_args_for_method(method: MBody):
                calls = method_map.info_by_call[(transaction, method)]
                if method.nonexclusive:
                    return Cat(method._validate_arguments(call.enable, call.arg) for call in calls).all()

                combined = OneHotMux.create(m, [(call.enable, call.arg) for call in calls])
                return method._validate_arguments(Cat(call.enable for call in calls).any(), combined)

            runnable_terms = [
                body.ready & Cat(dep.run for dep in ready_dependencies[body]).all()
                for body in method_map.ready_for_transaction(transaction)
            ]
            runnable_terms.extend(
                validate_args_for_method(method)
                for method in method_map.methods_by_transaction[transaction]
                if method.validate_arguments is not None
            )
            m.d.comb += transaction.runnable.eq(Cat(runnable_terms).all())

        for method, transactions in method_map.transactions_by_method.items():
            granted = Cat(
                transaction.run & Cat(call.enable for call in method_map.info_by_call[(transaction, method)]).any()
                for transaction in transactions
            )
            m.d.comb += method.run.eq(granted.any())

        ccs = _graph_ccs(cgr)
        (method_args, method_runs) = self._method_calls(m, method_map)

        for method in method_map.called_methods:
            if method.single_caller and len(method_args[method]) > 1:
                raise RuntimeError(f"Single-caller method '{method.name}' {method.src_loc} called more than once")
            runs = Cat(method_runs[method])
            try:
                m.d.comb += assign(method.data_in, method.combiner(m, method_args[method], runs), fields=AssignType.ALL)
            except Exception as e:
                e.add_note(f"In combiner of method '{method.name}' {method.src_loc} defined at {method.def_src_loc}")
                raise

        m.submodules._transactron_schedulers = ModuleConnector(*[self.cc_scheduler(cgr, cc, porder) for cc in ccs])

        if "TRANSACTRON_VERBOSE" in environ:
            self.print_info(cgr, porder, ccs, method_map)

        return m

    def print_info(
        self, cgr: TransactionGraph, porder: PriorityOrder, ccs: list[GraphCC["TBody"]], method_map: MethodMap
    ):
        print("Transactron statistics")
        print(f"\tMethods: {len(method_map.methods)}")
        print(f"\tTransactions: {len(method_map.transactions)}")
        print(f"\tIndependent subgraphs: {len(ccs)}")
        print(f"\tAvg callers per method: {average_dict_of_lists(method_map.transactions_by_method):.2f}")
        print(f"\tAvg conflicts per transaction: {average_dict_of_lists(cgr):.2f}")
        print("")
        print("Transaction subgraphs")
        for cc in ccs:
            ccl = list(cc)
            ccl.sort(key=lambda t: porder[t])
            for t in ccl:
                print(f"\t{t.name}")
            print("")
        print("Calling transactions per method")
        for m, ts in method_map.transactions_by_method.items():
            print(f"\t{m.owned_name}: {m.src_loc}")
            for t in ts:
                print(f"\t\t{t.name}: {t.src_loc}")
            print("")
        print("Called methods per transaction")
        for t, ms in method_map.methods_by_transaction.items():
            print(f"\t{t.name}: {t.src_loc}")
            for m in ms:
                print(f"\t\t{m.owned_name}: {m.src_loc}")
            print("")

    def visual_graph(self, fragment):
        graph = OwnershipGraph(fragment)
        method_map = MethodMap(self.transactions, self.methods)
        for method, transactions in method_map.transactions_by_method.items():
            if len(method.data_in.as_value()) > len(method.data_out.as_value()):
                direction = Direction.IN
            elif method.data_in.shape().size < method.data_out.shape().size:
                direction = Direction.OUT
            else:
                direction = Direction.INOUT
            graph.insert_node(method)
            for transaction in transactions:
                graph.insert_node(transaction)
                graph.insert_edge(transaction, method, direction)

        return graph

    def debug_signals(self) -> DebugBundle:
        method_map = MethodMap(self.transactions, self.methods)
        cgr, _ = TransactionManager._conflict_graph(method_map)

        def transaction_debug(t: TBody):
            return (
                [t.ready, t.run] + [m.ready for m in method_map.methods_by_transaction[t]] + [t2.run for t2 in cgr[t]]
            )

        def method_debug(m: MBody):
            return [m.ready, m.run, {t.name: transaction_debug(t) for t in method_map.transactions_by_method[m]}]

        return {
            "transactions": {t.name: transaction_debug(t) for t in method_map.transactions},
            "methods": {m.owned_name: method_debug(m) for m in method_map.methods},
        }
