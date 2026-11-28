"""质量单位与量化单位。

交接资料 ``units`` 给出每个单位相对最小刻度（fixture 中是 dg，权重 1）的
整数权重。所有读值都是已登记刻度上的整数；单位换算因此永远是整数乘除，
不引入浮点。
"""

from dataclasses import dataclass
from fractions import Fraction

from .diagnostics import SourceError


@dataclass(frozen=True)
class UnitTable:
    """单位名 -> 相对最小刻度的整数权重。"""

    weights: dict[str, int]

    @classmethod
    def from_mapping(cls, mapping: dict[str, int]) -> "UnitTable":
        if not mapping:
            raise SourceError("units 不能为空")
        for name, weight in mapping.items():
            if not isinstance(weight, int) or weight <= 0:
                raise SourceError(f"单位 {name} 的权重必须是正整数，收到 {weight!r}")
        return cls(dict(mapping))

    def weight(self, unit: str) -> int:
        try:
            return self.weights[unit]
        except KeyError:
            raise SourceError(f"未声明的单位 {unit!r}，已知单位：{sorted(self.weights)}")

    def convert(self, value: int, src: str, dst: str) -> Fraction:
        """把 ``src`` 单位上的整数读值换算为 ``dst`` 单位的精确数。"""
        return Fraction(value * self.weight(src), self.weight(dst))

    def scale_between(self, finer: str, coarser: str) -> Fraction:
        """1 个 ``finer`` 单位等于多少 ``coarser`` 单位（精确分数）。"""
        return Fraction(self.weight(finer), self.weight(coarser))
