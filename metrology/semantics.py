"""源口径的精确语义。

所有质量值都换算到单位表的最小刻度，用 :class:`Fraction` 精确表示；
无量纲值同样用 Fraction。源算式中的乘除中间值因此永远不丢精度，
只有显式 ``round(..., unit, ties_even)`` 才发生量化。

负数半点按最接近的偶格：``round_even(-0.5) == 0``、``round_even(-1.5) == -2``。
"""

from dataclasses import dataclass
from fractions import Fraction

from . import ast
from .diagnostics import SourceError
from .units import UnitTable


# ---------------------------------------------------------------------------
# 精确舍入
# ---------------------------------------------------------------------------
def round_even(value: Fraction) -> int:
    """ties-to-even 的精确整数舍入，正负半点对称处理。"""
    q, r = divmod(value.numerator, value.denominator)  # r >= 0
    twice_r = 2 * r
    if twice_r > value.denominator or (twice_r == value.denominator and q % 2 != 0):
        q += 1
    return q


# ---------------------------------------------------------------------------
# 维度检查与参考求值
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VarSpec:
    unit: str
    low: int
    high: int


class Checker:
    """类型/维度检查，同时建立变量表。"""

    def __init__(self, program: ast.Program, units: UnitTable):
        self.program = program
        self.units = units
        self.specs: dict[str, VarSpec] = {}
        for decl in program.inputs:
            if decl.name in self.specs:
                raise SourceError(f"{decl.loc} 输入 {decl.name} 重复声明")
            self.units.weight(decl.unit)  # 单位必须已登记
            self.specs[decl.name] = VarSpec(decl.unit, decl.low, decl.high)
        self._assigned: set[str] = set()

    def dim(self, node: ast.Node) -> str | None:
        """返回表达式的量纲标记：质量表达式返回其单位名，无量纲返回 None。

        加减法只要求量纲一致（质量+质量），单位名可以不同；求值时统一换算
        到最小刻度，单位兼容性由单位表保证。
        """
        if isinstance(node, ast.IntLit):
            if node.unit is not None:
                self.units.weight(node.unit)
            return node.unit
        if isinstance(node, ast.Var):
            if node.name in self.specs:
                return self.specs[node.name].unit
            if node.name in self._assigned:
                return self._assign_unit[node.name]
            raise SourceError(f"{node.loc} 未声明的变量 {node.name}")
        if isinstance(node, ast.BinOp):
            ld, rd = self.dim(node.left), self.dim(node.right)
            if node.op in ("+", "-"):
                if (ld is None) != (rd is None):
                    raise SourceError(
                        f"{node.loc} 加减法要求量纲一致：质量与质量、无量纲与无量纲，"
                        f"收到 {ld} 与 {rd}")
                return ld if ld is not None else None
            if node.op == "*":
                if ld is not None and rd is not None:
                    raise SourceError(f"{node.loc} 质量乘质量没有物理意义")
                return ld or rd
            # 除法
            if ld is not None and rd is not None:
                return None  # 质量 / 质量 -> 无量纲比
            if ld is None and rd is not None:
                raise SourceError(f"{node.loc} 不能用质量去除无量纲值")
            return None
        if isinstance(node, ast.Round):
            self.units.weight(node.unit)
            if self.dim(node.inner) is None:
                raise SourceError(f"{node.loc} round 只能作用于质量表达式")
            return node.unit
        if isinstance(node, ast.Comparison):
            ld, rd = self.dim(node.left), self.dim(node.right)
            if (ld is None) != (rd is None):
                raise SourceError(f"{node.loc} 比较两侧量纲不一致：{ld} 与 {rd}")
            return None
        raise SourceError(f"{node.loc} 未知表达式节点 {type(node).__name__}")

    def check(self) -> dict[str, str | None]:
        self._assign_unit: dict[str, str | None] = {}
        for assign in self.program.assigns:
            if assign.name in self.specs:
                raise SourceError(f"{assign.loc} 赋值名 {assign.name} 与输入重名")
            if assign.name in self._assigned:
                raise SourceError(f"{assign.loc} 变量 {assign.name} 重复赋值")
            self._assign_unit[assign.name] = self.dim(assign.expr)
            self._assigned.add(assign.name)
        for rule in self.program.rules:
            self.dim(rule.condition)
            if rule.when is not None:
                self.dim(rule.when)
        self.dim(self.program.otherwise.expr)
        return dict(self._assign_unit)


def _to_base(value: Fraction, unit: str | None, units: UnitTable) -> Fraction:
    if unit is None:
        return value
    return value * units.weight(unit)


class Evaluator:
    """按源口径精确求值。读数按已登记刻度给出（整数）。"""

    def __init__(self, program: ast.Program, units: UnitTable):
        self.program = program
        self.units = units
        self.checker = Checker(program, units)
        self.checker.check()
        self.env: dict[str, Fraction] = {}

    def set_inputs(self, readings: dict[str, int]) -> None:
        env: dict[str, Fraction] = {}
        for name, spec in self.checker.specs.items():
            if name not in readings:
                raise SourceError(f"缺少输入 {name}")
            value = readings[name]
            if not isinstance(value, int):
                raise SourceError(f"输入 {name} 必须是刻度整数")
            env[name] = _to_base(Fraction(value), spec.unit, self.units)
        self.env = env

    def eval(self, node: ast.Node) -> Fraction:
        u = self.units
        if isinstance(node, ast.IntLit):
            return _to_base(Fraction(node.value), node.unit, u)
        if isinstance(node, ast.Var):
            if node.name not in self.env:
                raise SourceError(f"{node.loc} 变量 {node.name} 尚未赋值")
            return self.env[node.name]
        if isinstance(node, ast.BinOp):
            a, b = self.eval(node.left), self.eval(node.right)
            if node.op == "+":
                return a + b
            if node.op == "-":
                return a - b
            if node.op == "*":
                return a * b
            return a / b
        if isinstance(node, ast.Round):
            raw = self.eval(node.inner)
            grid = u.weight(node.unit)  # 量化单位的底刻度格宽
            return Fraction(round_even(raw / grid)) * grid
        if isinstance(node, ast.Comparison):
            a, b = self.eval(node.left), self.eval(node.right)
            return _COMPARE[node.op](a, b)
        raise SourceError(f"{node.loc} 无法求值 {type(node).__name__}")

    def run(self, readings: dict[str, int]):
        """返回 (结论, 详情)。结论为 ok/reject/reweigh，详情含原因与各变量值。"""
        self.set_inputs(readings)
        values: dict[str, Fraction] = {}
        for assign in self.program.assigns:
            value = self.eval(assign.expr)
            self.env[assign.name] = value
            values[assign.name] = value
        for rule in self.program.rules:
            if rule.when is not None and not bool(self.eval(rule.when)):
                continue  # 适用条件不满足：本规则停用
            if bool(self.eval(rule.condition)):
                return rule.kind, {"reason": rule.reason, "values": values,
                                   "rule_loc": rule.loc}
        ok_value = self.eval(self.program.otherwise.expr)
        return "ok", {"value": ok_value, "values": values,
                      "rule_loc": self.program.otherwise.loc}


_COMPARE = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}
