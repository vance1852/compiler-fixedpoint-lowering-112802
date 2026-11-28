"""整数与分数的底口径小工具（向零截断、地板/天花板除法）。"""

from fractions import Fraction


def trunc_div(a: int, b: int) -> int:
    """向零截断。"""
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def trunc_rem(a: int, b: int) -> int:
    return a - trunc_div(a, b) * b


def floor_div(a: int, b: int) -> int:
    """数学地板除法，b > 0。"""
    assert b > 0
    q, r = divmod(a, b)
    return q if r == 0 or a >= 0 else q - 1


def ceil_div(a: int, b: int) -> int:
    assert b > 0
    return -floor_div(-a, b)


def round_even_fraction(value: Fraction) -> int:
    """ties-to-even 精确整数舍入（与 semantics.round_even 同口径，便于复用）。"""
    q, r = divmod(value.numerator, value.denominator)
    if 2 * r > value.denominator or (2 * r == value.denominator and q % 2 != 0):
        q += 1
    return q
