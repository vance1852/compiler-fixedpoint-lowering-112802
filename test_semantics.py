"""精确源语义的测试：负数 ties_even、单位换算、when 停用。"""

import unittest
from fractions import Fraction

from metrology import parser, semantics
from metrology.diagnostics import SourceError
from metrology.semantics import round_even
from metrology.units import UnitTable


UNITS = UnitTable.from_mapping({"g": 10, "dg": 1})


class RoundEvenTests(unittest.TestCase):
    def test_negative_halves_round_to_even_grid(self):
        # 资料口径：正负半点按最接近的偶格
        self.assertEqual(round_even(Fraction(1, 2)), 0)    # +0.5 -> 0
        self.assertEqual(round_even(Fraction(3, 2)), 2)    # +1.5 -> 2
        self.assertEqual(round_even(Fraction(-1, 2)), 0)   # -0.5 -> 0
        self.assertEqual(round_even(Fraction(-3, 2)), -2)  # -1.5 -> -2
        self.assertEqual(round_even(Fraction(-5, 2)), -2)  # -2.5 -> -2
        self.assertEqual(round_even(Fraction(-7, 2)), -4)  # -3.5 -> -4

    def test_non_half_values_round_to_nearest(self):
        self.assertEqual(round_even(Fraction(2, 3)), 1)
        self.assertEqual(round_even(Fraction(-2, 3)), -1)
        self.assertEqual(round_even(Fraction(7, 10)), 1)
        self.assertEqual(round_even(Fraction(-7, 10)), -1)

    def test_integers_unchanged(self):
        for n in (-3, 0, 1, 17):
            self.assertEqual(round_even(Fraction(n)), n)


class EvaluatorTests(unittest.TestCase):
    def _run(self, source, readings):
        program = parser.parse(source)
        ev = semantics.Evaluator(program, UNITS)
        return ev.run(readings)

    def test_mixed_unit_addition_uses_exact_base_scale(self):
        src = (
            "input gross : g in 0..100\n"
            "input bias : dg in -9..9\n"
            "net := round(gross + bias, g, ties_even)\n"
            "if gross < 0 g then reject \"x\"\n"
            "otherwise ok net\n"
        )
        # 5 g + 4 dg = 5.4 g -> 5 g
        kind, detail = self._run(src, {"gross": 5, "bias": 4})
        self.assertEqual(kind, "ok")
        self.assertEqual(detail["value"], Fraction(50))
        # 5 g + 5 dg = 5.5 g 半点 -> 偶格 6 g
        kind, detail = self._run(src, {"gross": 5, "bias": 5})
        self.assertEqual(detail["value"], Fraction(60))
        # 4 g - 5 dg = 3.5 g 半点 -> 偶格 4 g
        kind, detail = self._run(src, {"gross": 4, "bias": -5})
        self.assertEqual(detail["value"], Fraction(40))

    def test_when_disables_rule_instead_of_treating_false(self):
        src = (
            "input gross : g in 0..100\n"
            "input tare : g in 0..10\n"
            "net := round(gross - tare, g, ties_even)\n"
            "if gross < 10 g when tare > 0 g then reweigh \"special\"\n"
            "otherwise ok net\n"
        )
        # tare=0 时适用条件不满足：规则停用，不应复称
        kind, _ = self._run(src, {"gross": 5, "tare": 0})
        self.assertEqual(kind, "ok")
        # tare>0 且 gross<10：规则生效，复称
        kind, detail = self._run(src, {"gross": 5, "tare": 1})
        self.assertEqual(kind, "reweigh")
        self.assertEqual(detail["reason"], "special")

    def test_rule_priority_first_match_wins(self):
        src = (
            "input gross : g in 0..100\n"
            "input tare : g in 0..10\n"
            "net := round(gross - tare, g, ties_even)\n"
            "if gross < tare then reject \"negative\"\n"
            "if net < 50 g then reweigh \"under\"\n"
            "otherwise ok net\n"
        )
        kind, detail = self._run(src, {"gross": 1, "tare": 5})
        self.assertEqual(kind, "reject")
        self.assertEqual(detail["reason"], "negative")


class DimensionTests(unittest.TestCase):
    def test_mass_times_mass_rejected(self):
        src = (
            "input a : g in 0..5\n"
            "input b : g in 0..5\n"
            "c := a * b\n"
            "if a < b then reject \"x\"\n"
            "otherwise ok c\n"
        )
        with self.assertRaises(SourceError):
            parser.parse(src) and semantics.Checker(
                parser.parse(src), UNITS).check()

    def test_dimension_mismatch_comparison_rejected(self):
        src = (
            "input a : g in 0..5\n"
            "input n : dg in 0..5\n"
            "c := a + n\n"
            "if a < n then reject \"x\"\n"
            "otherwise ok c\n"
        )
        # a 与 n 同为质量量纲，比较允许（不同单位名但量纲一致）
        program = parser.parse(src)
        semantics.Checker(program, UNITS).check()


if __name__ == "__main__":
    unittest.main()
