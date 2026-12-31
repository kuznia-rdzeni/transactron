# Documentation for Transactron

## Introduction

Transactron is an [Amaranth](https://amaranth-lang.org/) library for managing connections between modules in complex projects.
It is inspired by the [Bluespec](http://bluespec.com/) programming language (see: [Bluespec wiki](http://wiki.bluespec.com/), [Bluespec compiler](https://github.com/B-Lang-org/bsc)).

The basic idea is to interface hardware modules using _transactions_ and _methods_.
A transaction is a state-changing operation performed by the hardware in a single clock cycle.
Transactions are atomic: in a given clock cycle, a transaction either executes in its entriety, or not at all.
A transaction is executed only if it is ready for execution and it does not _conflict_ with another transaction scheduled for execution in the same clock cycle.

A transaction defined in a given hardware module can depend on other hardware modules via the use of methods.
A method can be _called_ by a transaction or by other methods.
Execution of methods is directly linked to the execution of transactions: a method only executes if some transaction which calls the method (directly or indirectly, via other methods) is executed.
If multiple transactions try to call the same method in the same clock cycle, the transactions conflict, and only one of them is executed.
In this way, access to methods is coordinated via the transaction system to avoid conflicts.

Methods can communicate with their callers in both directions: from caller to method and back.
The communication is structured using Amaranth structures.

A [short video introduction](https://video.infosec.exchange/w/kLKCRGDVQTegfdCqjiGQaK) to the Transactron library and its concepts presented at [ORConf 2025](https://fossi-foundation.org/orconf/2025), is available too.

## Basic usage

### Implementing transactions

The standard way to implement a transaction as a part of an Amaranth `Elaboratable` (a Transactron component) is by using a `with` block:

```python
class MyThing(Elaboratable):
    ...

    def elaborate(self, platform):
        m = TModule()

        ...

        with Transaction().body(m):
            # Operations conditioned on the transaction executing.
            # Including Amaranth assignments, like:

            m.d.comb += sig1.eq(expr1)
            m.d.sync += sig2.eq(expr2)

            # Method calls can also be used, like:

            result = self.method(m, arg_expr)

        ...

        return m
```

The transaction body `with` block works analogously to Amaranth's `with m.If():` blocks: the Amaranth assignments and method calls only "work" in clock cycles when the transaction is executed.
This is implemented in hardware via multiplexers.
Please remember that this is not a Python `if` statement -- the *Python code* inside the `with` block is always executed once.

### Implementing methods

As methods are used as a way to communicate with other Transactron components, they are typically declared in the `Elaboratable`'s constructor, and then defined in the `elaborate` method:

```python
class MyOtherThing(Elaboratable):
    def __init__(self):
        ...

        # Declaration of the method.
        # The i/o parameters pass the format of method argument/result as Amaranth layouts.
        # Both parameters are optional.

        self.my_method = Method(i=input_layout, o=output_layout)

        ...

    def elaborate(self, platform):
        # A TModule needs to be used instead of an Amaranth module

        m = TModule()

        ...

        @def_method(m, self.my_method)
        def _(arg):
            # Operations conditioned on the method executing.
            # Including Amaranth assignments, like:

            m.d.comb += sig1.eq(expr1)
            m.d.sync += sig2.eq(expr2)

            # Method calls can also be used, like:

            result = self.other_method(m, arg_expr)

            # Method result should be returned:

            return ret_expr

        ...

        return m
```

The `def_method` technique presented above is a convenience syntax, but it works just like other Amaranth `with` blocks.
In particular, the *Python code* inside the unnamed `def` function is always executed once.

If a given Transactron component depends on a method defined in another component, it should declare it in the constructor, but not define it.
The definition is then provided using `provide` outside both components.

```python
class MyThing(Elaboratable):
    def __init__(self):
        self.method = Method(i=input_layout, o=output_layout)

        ...

    ...


class LargerThing(Elaboratable):
    def elaborate(self, platform):
        m = TModule()

        m.submodules.thing = thing = MyThing()
        m.submodules.other_thing = other_thing = MyOtherThing()
        thing.method.provide(other_thing.my_method)

        return m
```

### Method or transaction?

Sometimes, there might be two alternative ways to implement some functionality:

* Using a transaction, which calls methods on other components.
* Using a method, which is called from other components.

Deciding on a best method is not always easy.
An important question to ask yourself is -- is this functionality something that runs independently from other things (not in lock-step)?
If so, maybe it should be a transaction.
Or is it something that is dependent on some external condition?
If so, maybe it should be a method.

If in doubt, methods are preferred.
This is because if a functionality is implemented as a method, and a transaction is needed, one can use a transaction which calls this method and does nothing else.
Such a transaction is included in the library -- it's named `AdapterTrans`.

### Method argument passing conventions

Even though method arguments are Amaranth structures, their use can be avoided in many cases, which results in cleaner code.
Suppose we have the following layout, which is an input layout for a method called `method`:

```python
layout = [("foo", 1), ("bar", 32)]
method = Method(i=layout)
```

The method can be called in multiple ways.
The cleanest and recommended way is to pass each field using a keyword argument:

```python
method(m, foo=foo_expr, bar=bar_expr)
```

Another way is to pass the arguments using a `dict`:

```python
method(m, {"foo": foo_expr, "bar": bar_expr})
```

Finally, one can directly pass an Amaranth structure:

```python
rec = Signal(layout)
m.d.comb += rec.foo.eq(foo_expr)
m.d.comb += rec.bar.eq(bar_expr)
method(m, rec)
```

The `dict` convention can be used recursively when layouts are nested.
Take the following definitions:

```python
layout2 = [("foobar", layout), ("baz", 42)]
method2 = Method(i=layout2)
```

One can then pass the arguments using `dict`s in following ways:

```python
# the preferred way
method2(m, foobar={"foo": foo_expr, "bar": bar_expr}, baz=baz_expr)

# the alternative way
method2(m, {"foobar": {"foo": foo_expr, "bar": bar_expr}, "baz": baz_expr})
```

### Method definition conventions

When defining methods, two conventions can be used.
The cleanest and recommended way is to create an argument for each field:

```python
@def_method(m, method)
def _(foo: Value, bar: Value): ...
```

The other is to receive the argument structure directly. The `arg` name is required:

```python
@def_method(m, method)
def _(arg: data.View): ...
```

### Method return value conventions

The `dict` syntax can be used for returning values from methods.
Take the following method declaration:

```python
method3 = Method(i=layout, o=layout2)
```

One can then define this method as follows:

```python
@def_method(m, method3)
def _(foo: Value, bar: Value):
    return {{'foo': foo, 'bar': foo + bar}, 'baz': foo - bar}
```

### Readiness signals

If a transaction is not always ready for execution (for example, because of the dependence on some resource), a `ready` parameter should be used.
An Amaranth single-bit expression should be passed.
When the `request` parameter is not passed, the transaction is always requesting execution.

```python
        with Transaction().body(m, ready=expr):
```

Methods have a similar mechanism, which uses the `ready` parameter on `def_method`:

```python
@def_method(m, self.my_method, ready=expr)
def _(arg): ...
```

The `ready` signal typically should only depend on the internal state of the component.
Other dependencies risk introducing combinational loops.
In certain occasions, it is possible to relax this requirement; see e.g. [Scheduling order](#scheduling-order).

## The library

The transaction framework is designed to facilitate code re-use.
It includes a library, which contains Transactron components providing useful methods and transactions.
The most useful ones are:

* `ConnectTrans`, for connecting two methods together with a transaction.
* Connector components: `BasicFifo`, `Pipe`, `Forwarder` and `Connect`, which allow for connecting components in different ways.
* `Adapter` and `AdapterTrans`, for communicating with transactions and methods from plain Amaranth code.
  These are very useful in testbenches.
* `MemoryBank`, which gives a method-oriented interface to synchronous memories, and `AsyncMemoryBank` for asynchronous ones.
* `PipelineBuilder`, which allows simple construction of pipelined components.

## Advanced concepts

### Special combinational domains

Transactron defines its own variant of Amaranth modules, called `TModule`.
Its role is to allow to improve circuit performance by omitting unneeded multiplexers in combinational circuits.
This is done by adding two additional, special combinatorial domains, `av_comb` and `top_comb`.

Statements added to the `av_comb` domain (the "avoiding" domain) are not executed when under a false `m.If`, but are executed when under a false `m.AvoidedIf`.
Transaction and method bodies are internally guarded by an `m.AvoidedIf` with the `run` signal of the transaction or method.
Therefore combinational assignments added to `av_comb` work even if the transaction or method definition containing the assignments are not running.
Because combinational signals usually don't induce state changes, this is often safe to do and improves performance.

Statements added to the `top_comb` domain are always executed, even if the statement is under false conditions (including `m.If`, `m.Switch` etc.).
This allows for cleaner code, as combinational assignments which logically belong to some case, but aren't actually required to be there, can be as performant as if they were manually moved to the top level.

An important caveat of the special domains is that, just like with normal domains, a signal assigned in one of them cannot be assigned in others.

### Scheduling order

When writing multiple methods and transactions in the same `Elaboratable`, sometimes some dependency between them needs to exist.
For example, in the `Forwarder` module in the library, forwarding can take place only if both `read` and `write` are executed simultaneously.
This requirement is handled by making the the `read` method's readiness depend on the execution of the `write` method.
If the `read` method was considered for execution before `write`, this would introduce a combinational loop into the circuit.
In order to avoid such issues, one can require a certain scheduling order between methods and transactions.

`Method` and `Transaction` objects include a `schedule_before` method.
Its only argument is another `Method` or `Transaction`, which will be scheduled after the first one:

```python
first_t_or_m.schedule_before(other_t_or_m)
```

Internally, scheduling orders exist only on transactions.
If a scheduling order is added to a `Method`, it is lifted to the transaction level.
For example, if `first_m` is scheduled before `other_t`, and is called by `t1` and `t2`, the added scheduling orderings will be the same as if the following calls were made:

```python
t1.schedule_before(other_t)
t2.schedule_before(other_t)
```

### Conflicts

In some situations it might be useful to make some methods or transactions mutually exclusive with others.
Two conflicting transactions or methods can't execute simultaneously: only one or the other runs in a given clock cycle.

Conflicts are defined similarly to scheduling orders:

```python
first_t_or_m.add_conflict(other_t_or_m)
```

Conflicts are lifted to the transaction level, just like scheduling orders.

The `add_conflict` method has an optional argument `priority`, which allows to define a scheduling order between conflicting transactions or methods.
Possible values are `Priority.LEFT`, `Priority.RIGHT` and `Priority.UNDEFINED` (the default).
For example, the following code adds a conflict with a scheduling order, where `first_m` is scheduled before `other_m`:

```python
first_m.add_conflict(other_m, priority=Priority.LEFT)
```

Scheduling conflicts come with a possible cost.
The conflicting transactions have a dependency in the transaction scheduler, which can increase the size and combinational delay of the scheduling circuit.
Therefore, use of this feature requires consideration.

### Transaction and method nesting

Transaction and method bodies can be nested. For example:

```python
with Transaction().body(m):
    # Transaction body.

    with Transaction().body(m):
        # Nested transaction body.
```

Nested transactions and methods can only run if the parent also runs.
The converse is not true: it is possible that only the parent runs, but the nested transaction or method doesn't (because of other limitations).
Nesting implies scheduling order: the nested transaction or method is considered for execution after the parent.

### Argument validation

There are some situations where the validity of the call depends not only on the state of the component, but also on the call arguments.
For example, a queue might be capable of receiving multiple elements in a single clock cycle.
When it is nearly full, it can still accept small writes, but not large ones.
For such use cases, Transactron has an argument validation mechanism.

To use argument validation, add a `validate_arguments` argument to `def_method`.
It should be a function which takes method arguments and returns an Amaranth expression interpreted as a Boolean value.

```python
@def_method(m, method, validate_arguments=lambda foo, bar: expr)
def _(foo, bar): ...
```

If multiple callers are trying to call the method in the same clock cycle, only the calls with valid arguments are taken into consideration -- argument validation influences the transaction scheduling.

When using this feature, you must be aware of its limitations.
Argument validation adds more combinational dependencies from the callers to the transaction scheduler, which may impact the maximum clock frequency in some cases.
Also, the validator circuit is instantiated for every caller, which may impact the circuit size.

### Nonexclusive methods

Some methods can be safely called multiple times in a single clock cycle.
This includes methods which do not change state, but also other idempotent operations, such as clearing.

A method can be marked as nonexclusive by adding `nonexclusive=True` to its definition:

```python
@def_method(m, method, nonexclusive=True)
def _(): ...
```

Multiple calls to a nonexclusive method do not conflict and all get the same return value.
A nonexclusive method cannot take arguments (unless it has a custom combiner).
Nonexclusive methods may call other methods, which do not need to be nonexclusive themselves.

### Custom combiners

Some methods are not idempotent by themselves, but their behavior for multiple simultaneous calls can still easily be combined so that the end result can be achieved by a single call for some argument.
For example, suppose that we have a method which computes an XOR of all of its call arguments since reset.
As XOR is associative and commutative, it can be computed for the arguments of every active caller, and then XORed to the state.

To achieve that, a method can be declared as nonexclusive with a custom combiner:

```python
@def_method(m, method, nonexclusive=True, combiner=lambda m, args, runs: ...)
def _(foo, bar): ...
```

The combiner takes three arguments: `m`, `args` and `runs`:

- The `m` argument is a `Module` (not `TModule`!), which can be used for helper signals.
- The `args` argument is a list of arguments, as Amaranth structures, of size equal to the number of callers.
- The `runs` argument is a bit vector of the same size as `args`, whose bits indicate which of the calls are active.

It should return the combined argument, using the same conventions as method returns (i.e. you can use both structures and dicts).

When using this feature, be mindful of the performance characteristics of the combiner function for the number of callers you expect in your application.

### Single-caller methods

In some use cases, it is useful when method arguments combinationally influence the method scheduling process in some way.
This happens e.g. when `condition` is used on method arguments.
This use has the unfortunate effect that the scheduler can no longer select callers correctly: the method argument comes from a mux which depends on the scheduler, while the scheduler depends on the argument -- a combinational cycle.
In such a situation, a method can be defined as single-caller, which improves error messages (but still does not allow multiple calls).

A single-caller method definition looks as follows:

```python
@def_method(m, method, single_caller=True)
def _(): ...
```
