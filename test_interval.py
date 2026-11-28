"""区间/仿射分析与分支收窄测试。"""

import unittest

from metrology import parser
from metrology.interval import Analyzer, Interval, intersect, _var_bounds
from metrology.units import UnitTable


UNITS = UnitTable.from_mapping({"g": 10, "dg": 1})


def make(source: str):
    program = parser.parse(source)
    return program, Analyzer(program, UNITS)


class NarrowTests(unittest.TestCase):
    def setUp(self):
        src = (
            "input gross : g in 0..32000\n"
            "input tare : g in 0..1800\n"
            "input bias : dg in -5..5\n"
            "net := round(gross - tare + bias, g, ties_even)\n"
            "if gross < tare then reject \"negative\"\n"
            "if net < 495 g then reweigh \"under\"\n"
            "otherwise ok net\n"
        )
        self.program, self.analyzer = make(src)
        self.domain = dict(self.analyzer.declared)

    def test_satisfiable_comparison_is_not_narrowed_to_empty(self):
        # gross < tare 在声明域内可取（如 gross=4,tare=5），绝不能判不可达
        comp = self.program.rules[0].condition
        narrowed = self.analyzer.narrow(comp, self.domain)
        self.assertIsNotNone(narrowed)
        self.assertIn("gross", narrowed)

    def test_impossible_comparison_returns_none(self):
        # gross < 0 与下界 0 矛盾
        src = (
            "input gross : g in 0..100\n"
            "net := round(gross, g, ties_even)\n"
            "if gross < 0 g then reject \"x\"\n"
            "otherwise ok net\n"
        )
        program, an = make(src)
        comp = program.rules[0].condition
        self.assertIsNone(an.narrow(comp, dict(an.declared)))

    def test_narrow_clips_variable_bounds(self):
        # gross < 10 g：收窄后 gross 上界应为 9（底刻度 90）
        src = (
            "input gross : g in 0..100\n"
            "net := round(gross, g, ties_even)\n"
            "if gross < 10 g then reject \"x\"\n"
            "otherwise ok net\n"
        )
        program, an = make(src)
        comp = program.rules[0].condition
        narrowed = an.narrow(comp, dict(an.declared))
        # gross 权重 10，比较常数 10g=100 底刻度，gross < 100 => gross*10 < 100
        self.assertLessEqual(narrowed["gross"].high, 9)


class VarBoundTests(unittest.TestCase):
    def test_less_than_uses_rest_low_for_high_bound(self):
        # x + rest < 0, rest∈[-5,5]：最易满足取 rest_low=-5 => x <= 4
        box = _var_bounds(1, True, -5, 5, "<")
        self.assertEqual(box.high, 4)

    def test_greater_than_uses_rest_high_for_low_bound(self):
        # x + rest > 0, rest∈[-5,5]：最易满足取 rest_high=5 => x >= -4
        box = _var_bounds(1, True, -5, 5, ">")
        self.assertEqual(box.low, -4)

    def test_negative_coefficient_flips_operator(self):
        # -x + rest < 0 等价 x - rest > 0
        box = _var_bounds(1, False, -5, 5, "<")
        # 归一化后 x + (-rest) > 0，-rest∈[-5,5]，low bound = -4
        self.assertEqual(box.low, -4)


class RoundDecompositionTests(unittest.TestCase):
    def test_residual_keeps_only_fine_scale_variable(self):
        src = (
            "input gross : g in 0..100\n"
            "input tare : g in 0..10\n"
            "input bias : dg in -5..5\n"
            "net := round(gross - tare + bias, g, ties_even)\n"
            "if gross < tare then reject \"x\"\n"
            "otherwise ok net\n"
        )
        program, an = make(src)
        round_node = program.assigns[0].expr
        inner = an.affine(round_node.inner, dict(an.declared))
        k_part, residual = Analyzer.round_decomposition(inner, 10)
        # 粗刻度变量整体进 K，残余只剩 bias
        self.assertNotIn("bias", k_part.coefs)
        self.assertIn("bias", residual.coefs)
        self.assertNotIn("gross", residual.coefs)
        # 残余区间 [-5,5] 含 ±5 半格点，进位依赖 K 的奇偶，不能折叠为常数
        box = residual.bounds(dict(an.declared))
        self.assertIsNone(Analyzer._round_residual(box, 10))

    def test_residual_without_half_grid_folds_to_constant(self):
        # 残余只在 [-4,4] 时不含半格点，普通就近舍入恒为 0，可折叠
        box = Interval(-4, 4)
        self.assertEqual(Analyzer._round_residual(box, 10), 0)
        # 含半格点 5 时不可折叠
        self.assertIsNone(Analyzer._round_residual(Interval(-5, 4), 10))


class IntervalHelperTests(unittest.TestCase):
    def test_intersect(self):
        self.assertEqual(intersect(Interval(1, 5), Interval(3, 9)), Interval(3, 5))
        self.assertIsNone(intersect(Interval(1, 2), Interval(3, 9)))


if __name__ == "__main__":
    unittest.main()
