"""声明输入域上的区间与仿射分析。

每个输入变量记为最小刻度上的整数，取值域为闭整数区间。表达式先尝试推导为
仿射形式 ``sum(coef_i * x_i) + const``（coef/const 均为整数底刻度），
非线性时退化为纯区间。分支用线性不等式对输入域求交，实现取值收窄；
同一变量名在任意位置始终指向同一次读数，分析与求值都不复制变量身份。
"""

from dataclasses import dataclass
from fractions import Fraction

from . import ast
from .diagnostics import SourceError
from .semantics import round_even
from .units import UnitTable


@dataclass(frozen=True)
class Interval:
    """闭整数区间（底刻度）。"""

    low: int
    high: int

    def __post_init__(self):
        if self.low > self.high:
            raise ValueError("空区间")

    @property
    def empty(self) -> bool:
        return False

    def __contains__(self, value: int) -> bool:
        return self.low <= value <= self.high


def empty_interval() -> Interval | None:
    return None


def intersect(a: Interval | None, b: Interval | None) -> Interval | None:
    if a is None or b is None:
        return None
    low, high = max(a.low, b.low), min(a.high, b.high)
    return Interval(low, high) if low <= high else None


@dataclass(frozen=True)
class Affine:
    """仿射表达式：coefs 为各输入变量的整数系数，const 为整数常数（底刻度）。

    coefs 为空表示纯常数。非线性表达式用 ``linear=False`` 的纯区间表示。
    """

    coefs: dict[str, int]
    const: int
    linear: bool = True

    @classmethod
    def constant(cls, value: int) -> "Affine":
        return cls({}, value)

    @classmethod
    def variable(cls, name: str) -> "Affine":
        return cls({name: 1}, 0)

    def is_constant(self) -> bool:
        return self.linear and not self.coefs

    def bounds(self, domain: dict[str, Interval]) -> Interval:
        if not self.linear:
            raise ValueError("非线性仿射式没有线性界")
        low = high = self.const
        for name, coef in self.coefs.items():
            span = domain[name]
            if coef >= 0:
                low += coef * span.low
                high += coef * span.high
            else:
                low += coef * span.high
                high += coef * span.low
        return Interval(low, high)


def _binop_affine(op: str, a: Affine, b: Affine) -> Affine:
    if op == "+":
        coefs = dict(a.coefs)
        for name, c in b.coefs.items():
            coefs[name] = coefs.get(name, 0) + c
        return Affine({k: v for k, v in coefs.items() if v}, a.const + b.const)
    if op == "-":
        coefs = dict(a.coefs)
        for name, c in b.coefs.items():
            coefs[name] = coefs.get(name, 0) - c
        return Affine({k: v for k, v in coefs.items() if v}, a.const - b.const)
    if op == "*":
        if a.is_constant():
            k = a.const
            return Affine({n: k * c for n, c in b.coefs.items() if k * c}, k * b.const)
        if b.is_constant():
            k = b.const
            return Affine({n: k * c for n, c in a.coefs.items() if k * c}, k * a.const)
        return Affine({}, 0, linear=False)
    # 除法的线性化在编译层按常数除数单独处理
    return Affine({}, 0, linear=False)


class Analyzer:
    """把 AST 表达式推导为底刻度仿射式/区间，并维护分支收窄后的输入域。"""

    def __init__(self, program: ast.Program, units: UnitTable):
        self.program = program
        self.units = units
        self.declared: dict[str, Interval] = {}
        self.var_unit: dict[str, str | None] = {}
        for decl in program.inputs:
            self.declared[decl.name] = Interval(decl.low, decl.high)
            self.var_unit[decl.name] = decl.unit
        self._assigned: dict[str, ast.Node] = {}
        for assign in program.assigns:
            self._assigned[assign.name] = assign.expr

    # -- 仿射推导（结果均为底刻度整数仿射式） --------------------------------
    def affine(self, node: ast.Node, domain: dict[str, Interval]) -> Affine:
        u = self.units
        if isinstance(node, ast.IntLit):
            value = node.value * (u.weight(node.unit) if node.unit else 1)
            return Affine.constant(value)
        if isinstance(node, ast.Var):
            if node.name in self.declared:
                # 输入读数按其声明单位的整数刻度给出，底刻度 = 读数 * 单位权重
                weight = u.weight(self.var_unit[node.name])
                if weight == 1:
                    return Affine.variable(node.name)
                return Affine({node.name: weight}, 0)
            return self.affine(self._assigned[node.name], domain)
        if isinstance(node, ast.BinOp):
            a = self.affine(node.left, domain)
            b = self.affine(node.right, domain)
            if not a.linear or not b.linear:
                return Affine({}, 0, linear=False)
            return _binop_affine(node.op, a, b)
        if isinstance(node, ast.Round):
            return self._round_affine(node, domain)
        raise SourceError(f"{node.loc} 该表达式无法做区间分析")

    def _round_affine(self, node: ast.Round, domain: dict[str, Interval]) -> Affine:
        grid = self.units.weight(node.unit)
        inner = self.affine(node.inner, domain)
        if not inner.linear:
            return Affine({}, 0, linear=False)
        if inner.is_constant():
            return Affine.constant(round_even(Fraction(inner.const, grid)) * grid)
        # 线性舍入分解：inner = grid*K + R。
        # 系数能被 grid 整除的变量整体进 K（它们本就落在量化格上），
        # 其余细刻度变量与常数构成残余 R；R 的区间若恒为同一舍入结果即可静态折叠。
        k_coefs = {n: c for n, c in inner.coefs.items() if c % grid == 0}
        rem_coefs = {n: c for n, c in inner.coefs.items() if c % grid != 0}
        k_const, rem_const = divmod(inner.const, grid)
        residual = Affine(rem_coefs, rem_const)
        rem_bounds = residual.bounds(domain)
        rounded_rem = self._round_residual(rem_bounds, grid)
        k_part = Affine(dict(k_coefs), grid * k_const)
        if rounded_rem is None:
            # 残余在输入域上舍入结果不唯一：K 仍线性，整体标记非线性交编译层合成
            return Affine({}, 0, linear=False)
        return _binop_affine("+", k_part, Affine.constant(rounded_rem))

    @staticmethod
    def round_decomposition(inner: Affine, grid: int):
        """供编译器使用的显式分解，返回 (K 仿射式, R 仿射式)，inner = grid*K + R。"""
        k_coefs = {n: c // grid for n, c in inner.coefs.items() if c % grid == 0}
        rem_coefs = {n: c for n, c in inner.coefs.items() if c % grid != 0}
        k_const, rem_const = divmod(inner.const, grid)
        k_part = Affine({n: grid * k for n, k in k_coefs.items() if k}, grid * k_const)
        residual = Affine(rem_coefs, rem_const)
        return k_part, residual

    @staticmethod
    def _round_residual(bounds: Interval, grid: int) -> int | None:
        """残余整数闭区间上的舍入增量是否与 K 的奇偶无关而恒定。

        ``round_even(K + R/grid)`` 在残余恰为半格（2|R| 是 grid 的奇数倍）
        时，进位方向取决于 K+q0 的奇偶；因此残余区间只要含任何半格点就不能
        折叠为常数，必须运行时合成。无半格点时普通就近舍入对所有整数一致，
        返回该增量（底刻度）。
        """
        for value in range(bounds.low, bounds.high + 1):
            if (2 * abs(value)) % grid == 0 and ((2 * abs(value)) // grid) % 2 == 1:
                return None  # 半格点：进位依赖 K 的奇偶
        first = round_even(Fraction(bounds.low, grid))
        for value in range(bounds.low, bounds.high + 1):
            if round_even(Fraction(value, grid)) != first:
                return None
        return first * grid

    # -- 区间（含非线性退化） ------------------------------------------------
    def interval(self, node: ast.Node, domain: dict[str, Interval]) -> Interval:
        if isinstance(node, ast.Comparison):
            raise SourceError("比较式没有数值区间")
        aff = self.affine(node, domain)
        if aff.linear:
            return aff.bounds(domain)
        return self._nonlinear_interval(node, domain)

    def _nonlinear_interval(self, node: ast.Node, domain: dict[str, Interval]) -> Interval:
        if isinstance(node, ast.IntLit):
            return self.affine(node, domain).bounds(domain)
        if isinstance(node, ast.Var):
            name = node.name
            if name in self.declared:
                return domain[name]
            return self._nonlinear_interval(self._assigned[name], domain)
        if isinstance(node, ast.BinOp):
            a, b = (self._nonlinear_interval(node.left, domain),
                    self._nonlinear_interval(node.right, domain))
            if node.op == "+":
                return Interval(a.low + b.low, a.high + b.high)
            if node.op == "-":
                return Interval(a.low - b.high, a.high - b.low)
            if node.op == "*":
                corners = [a.low * b.low, a.low * b.high, a.high * b.low, a.high * b.high]
                return Interval(min(corners), max(corners))
            if node.op == "/":
                if b.low <= 0 <= b.high:
                    raise SourceError(f"{node.loc} 除数区间跨越 0，无法静态求值")
                corners = [Fraction(a.low, b.low), Fraction(a.low, b.high),
                           Fraction(a.high, b.low), Fraction(a.high, b.high)]
                lo, hi = min(corners), max(corners)
                return Interval(lo.numerator // lo.denominator, -((-hi.numerator) // hi.denominator))
        if isinstance(node, ast.Round):
            grid = self.units.weight(node.unit)
            inner = self._nonlinear_interval(node.inner, domain)
            lo = round_even(Fraction(inner.low, grid))
            hi = round_even(Fraction(inner.high, grid))
            return Interval(lo * grid, hi * grid)
        raise SourceError(f"{node.loc} 无法推导区间")

    # -- 分支收窄 ------------------------------------------------------------
    def narrow(self, comparison: ast.Comparison,
               domain: dict[str, Interval]) -> dict[str, Interval] | None:
        """返回使比较成立的收窄域；不可能成立时返回 None。

        约束为仿射式 ``diff = sum(coef*x)+const`` 满足 ``diff op 0``。
        逐变量把其余变量投影到区间极值，得到该变量的整数可行界后求交。
        """
        left = self.affine(comparison.left, domain)
        right = self.affine(comparison.right, domain)
        if not left.linear or not right.linear:
            # 非线性比较无法可靠收窄：保守地不收窄（不影响正确性，仅损失优化）
            return dict(domain)
        diff = _binop_affine("-", left, right)
        if not diff.coefs:
            return dict(domain) if _feasible(comparison.op, diff.const, diff.const) else None
        result = dict(domain)
        for name, coef in diff.coefs.items():
            rest_low, rest_high = diff.const, diff.const
            for other, other_coef in diff.coefs.items():
                if other == name:
                    continue
                span = result[other]
                if other_coef >= 0:
                    rest_low += other_coef * span.low
                    rest_high += other_coef * span.high
                else:
                    rest_low += other_coef * span.high
                    rest_high += other_coef * span.low
            bounds = _var_bounds(abs(coef), coef > 0, rest_low, rest_high, comparison.op)
            if bounds is None:
                return None
            clipped = intersect(result[name], bounds)
            if clipped is None:
                return None
            result[name] = clipped
        return result


def _feasible(op: str, low: int, high: int) -> bool:
    """区间 [low, high] 内是否存在整数满足 x op 0。"""
    return {
        "<": lambda: low < 0,
        "<=": lambda: low <= 0,
        ">": lambda: high > 0,
        ">=": lambda: high >= 0,
        "==": lambda: low <= 0 <= high,
        "!=": lambda: not (low == high == 0),
    }[op]()


def _flip_op(op: str) -> str:
    return {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}[op]


def _var_bounds(coef_abs: int, positive: bool, rest_low: int, rest_high: int,
                op: str) -> Interval | None:
    """约束 ``sign*coef_abs*x + rest``、rest∈[rest_low,rest_high] 满足 op 0 时，
    求 x 的整数可行闭界。无解返回 None。
    """
    # 先统一成正系数：系数为负时整体取负，op 翻转
    if not positive:
        return _var_bounds(coef_abs, True, -rest_high, -rest_low, _flip_op(op))
    # 存在性界：选最易满足的 rest 极值。
    # 上界类（<, <=）取最小的 rest_low；下界类（>, >=）取最大的 rest_high。
    if op == "<":  # 存在 rest: c*x+rest < 0，最易取 rest_low
        return Interval(-10**18, _floor_div(-rest_low - 1, coef_abs))
    if op == "<=":
        return Interval(-10**18, _floor_div(-rest_low, coef_abs))
    if op == ">":  # 存在 rest: c*x+rest > 0，最易取 rest_high
        return Interval(_ceil_div(-rest_high + 1, coef_abs), 10**18)
    if op == ">=":
        return Interval(_ceil_div(-rest_high, coef_abs), 10**18)
    if op == "==":  # 存在 rest 使 c*x+rest=0 ⟺ c*x ∈ [-rest_high, -rest_low]
        low = _ceil_div(-rest_high, coef_abs)
        high = _floor_div(-rest_low, coef_abs)
        return Interval(low, high) if low <= high else None
    # !=：排除 coef*x+rest 只能为 0 的单点情形
    if rest_low == rest_high and rest_low % coef_abs == 0:
        forbidden = -rest_low // coef_abs
        # 可行域为除 forbidden 外的全域，区间分析保留全域（语义层仍精确判定）
        return Interval(-10**18, 10**18)
    return Interval(-10**18, 10**18)


def _floor_div(a: int, b: int) -> int:
    q, r = divmod(a, b)
    return q if r == 0 or a >= 0 else q - 1


def _ceil_div(a: int, b: int) -> int:
    return -_floor_div(-a, b)
