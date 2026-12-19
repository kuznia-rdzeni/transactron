# Getting started: testing

This tutorial continues where [the previous one](getting-started.md) left off, explaining the fundamentals of testing circuits with Transactron.

## Introduction to testing circuits

As is the case with software, writing automated tests for hardware has a number of advantages, including:

- Catching regressions when modifying the code later.
  This gives the freedom to refactor and extend code without fear of breaking existing behaviors.
- Documenting behavior.
  Tests serve as working examples of how the code works, without ever getting out of date.
- Improving design.
  Code that is better modularized is easier to write tests for, so thinking about tests drives you to write better code.
- Faster turnaround.
  Testing individual modules is quicker than performing full integration testing.
  In hardware, this also includes the ability to test code behavior without time-consuming synthesis.

One specific variant is generative testing, which relies on semi-random input generation rather than explicitly written test scenarios.
For verifying stateful circuits, one implements a simple software model of the circuit in question, which is run parallel to the circuit simulation on the same generated input data.
Finding discrepancy between the behavior of the cirucit and its model means that a bug was uncovered.

## Testing the RPN stack

Let's now write a test for the RPN calculator stack from the previous tutorial.

Transactron includes a wrapper, called {py:class}`~transactron.testing.test_circuit.SimpleTestCircuit`, which simplifies interacting with Transactron methods within the Amaranth simulator.
The wrapper discovers every method declared by a component and creates a {py:class}`~transactron.testing.testbenchio.TestbenchIO` for each of them.
A `TestbenchIO` instance contains (Python) methods which allow querying the state of a (Transactron) method and performing various actions.
The most important of them is {py:meth}`~transactron.testing.testbenchio.TestbenchIO.call`, which performs a method call with the given arguments and returns the results of the call, returning control in the clock cycle immediately after the call.
This allows to work with Transactron methods fron the Amaranth simulator almost as if they were plain Python functions.

```{literalinclude} _code/test_rpnstack.py
```

