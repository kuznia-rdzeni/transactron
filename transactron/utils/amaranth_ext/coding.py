# This module was copied from Amaranth because it is deprecated there.
# Copyright (C) 2019-2024 Amaranth HDL contributors

from amaranth import *
from amaranth.lib.wiring import Component, In, Out
from transactron.utils.amaranth_ext.functions import count_trailing_zeros


__all__ = [
    "Decoder",
    "Encoder",
    "GrayDecoder",
    "GrayEncoder",
    "PriorityDecoder",
    "PriorityEncoder",
]


class Encoder(Component):
    """Encode one-hot to binary.

    If one bit in ``i`` is asserted, ``n`` is low and ``o`` indicates the asserted bit.
    Otherwise, ``n`` is high and ``o`` is ``0``.

    Parameters
    ----------
    width : int
        Bit width of the input

    Attributes
    ----------
    i : Signal(width), in
        One-hot input.
    o : Signal(range(width)), out
        Encoded natural binary.
    n : Signal, out
        Invalid: either none or multiple input bits are asserted.
    """

    i: Signal
    o: Signal
    n: Signal

    def __init__(self, width: int):
        self.width = width

        super().__init__({"i": In(width), "o": Out(range(width)), "n": Out(1)})

    def elaborate(self, platform):
        m = Module()
        with m.Switch(self.i):
            for j in range(self.width):
                with m.Case(1 << j):
                    m.d.comb += self.o.eq(j)
            with m.Default():
                m.d.comb += self.n.eq(1)
        return m


class PriorityEncoder(Component):
    """Priority encode requests to binary.

    If any bit in ``i`` is asserted, ``n`` is low and ``o`` indicates the least significant
    asserted bit.
    Otherwise, ``n`` is high and ``o`` is ``0``.

    Parameters
    ----------
    width : int
        Bit width of the input.

    Attributes
    ----------
    i : Signal(width), in
        Input requests.
    o : Signal(range(width)), out
        Encoded natural binary.
    n : Signal, out
        Invalid: no input bits are asserted.
    """

    i: Signal
    o: Signal
    n: Signal

    def __init__(self, width: int):
        self.width = width

        super().__init__({"i": In(width), "o": Out(range(width)), "n": Out(1)})

    def elaborate(self, platform):
        m = Module()
        m.d.comb += self.o.eq(count_trailing_zeros(self.i))
        m.d.comb += self.n.eq(self.i == 0)
        return m


class Decoder(Component):
    """Decode binary to one-hot.

    If ``n`` is low, only the ``i``-th bit in ``o`` is asserted.
    If ``n`` is high, ``o`` is ``0``.

    Parameters
    ----------
    width : int
        Bit width of the output.

    Attributes
    ----------
    i : Signal(range(width)), in
        Input binary.
    o : Signal(width), out
        Decoded one-hot.
    n : Signal, in
        Invalid, no output bits are to be asserted.
    """

    i: Signal
    n: Signal
    o: Signal

    def __init__(self, width: int):
        self.width = width

        super().__init__({"i": In(range(width)), "n": In(1), "o": Out(width)})

    def elaborate(self, platform):
        m = Module()
        with m.Switch(self.i):
            for j in range(len(self.o)):
                with m.Case(j):
                    m.d.comb += self.o.eq(1 << j)
        with m.If(self.n):
            m.d.comb += self.o.eq(0)
        return m


class PriorityDecoder(Decoder):
    """Decode binary to priority request.

    Identical to :class:`Decoder`.
    """


class GrayEncoder(Component):
    """Encode binary to Gray code.

    Parameters
    ----------
    width : int
        Bit width.

    Attributes
    ----------
    i : Signal(width), in
        Natural binary input.
    o : Signal(width), out
        Encoded Gray code.
    """

    i: Signal
    o: Signal

    def __init__(self, width: int):
        self.width = width

        super().__init__({"i": In(width), "o": Out(width)})

    def elaborate(self, platform):
        m = Module()
        m.d.comb += self.o.eq(self.i ^ self.i[1:])
        return m


class GrayDecoder(Component):
    """Decode Gray code to binary.

    Parameters
    ----------
    width : int
        Bit width.

    Attributes
    ----------
    i : Signal(width), in
        Gray code input.
    o : Signal(width), out
        Decoded natural binary.
    """

    i: Signal
    o: Signal

    def __init__(self, width: int):
        self.width = width

        super().__init__({"i": In(width), "o": Out(width)})

    def elaborate(self, platform):
        m = Module()
        rhs = Const(0)
        for i in reversed(range(self.width)):
            rhs = rhs ^ self.i[i]
            m.d.comb += self.o[i].eq(rhs)
        return m
