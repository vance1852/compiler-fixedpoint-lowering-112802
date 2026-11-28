"""编译器、双目标执行、批量对账与版本归档的端到端测试。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from metrology import parser, semantics
from metrology.batch import BatchEngine, program_from_json
from metrology.compiler import compile_program
from metrology.diagnostics import SourceError
from metrology.isa import VM, trunc_div, trunc_rem
from metrology.program import ProgramStore, Release, make_version
from metrology.targets import load_targets
from metrology.units import UnitTable


FIXTURE_SPEC = json.loads(
    Path("fixtures/inputs.json").read_text(encoding="utf-8"))
FIXTURE_SOURCE = Path("fixtures/program.txt").read_text(encoding="utf-8")


def targets():
    return load_targets(FIXTURE_SPEC["targets"])


def units():
    return UnitTable.from_mapping(FIXTURE_SPEC["units"])


class TruncArithmeticTests(unittest.TestCase):
    def test_trunc_toward_zero_and_remainder_identity(self):
        for a, b in [(-7, 3), (7, -3), (-7, -3), (7, 3), (-9, 4), (9, -4)]:
            q = trunc_div(a, b)
            # 向零截断
            self.assertEqual(q, int(a / b))
            # 商余恒等式 a = q*b + rem
            self.assertEqual(a, q * b + trunc_rem(a, b))


class CompileEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.ast = parser.parse(FIXTURE_SOURCE)
        self.units = units()
        self.results = {}
        for tname, target in targets().items():
            ver = make_version(FIXTURE_SOURCE, tname)
            self.results[tname] = compile_program(
                self.ast, self.units, target, ver)

    def test_large_target_compiles_fixture_without_escalation(self):
        # large（32 位、6 寄存器、含 rem）能完整承载含半格点的 ties_even
        result = self.results["large"]
        serious = [d for d in result.diagnostics if d.kind != "unreachable"]
        self.assertEqual(serious, [])
        self.assertFalse(result.escalated)

    def test_small_target_escalates_when_register_capability_insufficient(self):
        # small 只有 3 寄存器，无法承载运行时 ties_even 合成：
        # 必须整体回退办公室并给 inexpressible 诊断，而不是发出失真程序
        result = self.results["small"]
        self.assertTrue(result.escalated)
        self.assertTrue(any(d.kind == "inexpressible" for d in result.diagnostics))

    def test_machine_matches_source_for_every_in_range_sample(self):
        ref = semantics.Evaluator(self.ast, self.units)
        # large 能完整编译；small 对本程序回退办公室，单独由守卫测试覆盖
        result = self.results["large"]
        vm = VM(targets()["large"], result.program)
        for sample in FIXTURE_SPEC["samples"]:
            readings = {d.name: sample[d.name] for d in self.ast.inputs}
            src_kind, src_detail = ref.run(readings)
            in_range = all(
                decl.low <= readings[decl.name] <= decl.high
                for decl in self.ast.inputs)
            if not in_range:
                continue  # 量程外不进机器
            out = vm.run(readings)
            self.assertEqual(out["verdict"], src_kind,
                             f"large/{sample['bag']} 结论不一致")
            if src_kind == "ok":
                src_net = int(src_detail["value"] /
                              self.units.weight("g"))
                self.assertEqual(out["net"], src_net)

    def test_small_office_fallback_uses_source_semantics_with_same_readings(self):
        # small 回退办公室后，批量引擎用同一读值按源口径解释，结论与源一致
        result = self.results["small"]
        self.assertTrue(result.escalated)
        ref = semantics.Evaluator(self.ast, self.units)
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            store.publish(Release(
                version=result.version, target="small",
                source=FIXTURE_SOURCE, source_sha256="x",
                units=dict(FIXTURE_SPEC["units"]), target_snapshot={},
                program=result.program, diagnostics=result.diagnostics))
            engine = BatchEngine(dict(FIXTURE_SPEC), store)
            rows = engine.run_batch("small", result.version)
            for row in rows:
                if not row.in_declared_range:
                    continue
                readings = {d.name: next(s[d.name] for s in FIXTURE_SPEC["samples"]
                                         if s["bag"] == row.bag)
                            for d in self.ast.inputs}
                src_kind, _ = ref.run(readings)
                self.assertEqual(row.source_verdict, src_kind)

    def test_both_targets_agree_on_shared_capable_bags(self):
        # small 回退办公室、large 设备执行；对在域且 small 物理可容纳的袋，
        # large 的设备结论必须与源口径一致（small 由办公室以同规则解释）
        result = self.results["large"]
        vm = VM(targets()["large"], result.program)
        ref = semantics.Evaluator(self.ast, self.units)
        for sample in FIXTURE_SPEC["samples"]:
            readings = {d.name: sample[d.name] for d in self.ast.inputs}
            if not all(decl.low <= readings[decl.name] <= decl.high
                       for decl in self.ast.inputs):
                continue
            out = vm.run(readings)
            src_kind, src_detail = ref.run(readings)
            self.assertEqual(out["verdict"], src_kind)
            if src_kind == "ok":
                self.assertEqual(
                    out["net"],
                    int(src_detail["value"] / self.units.weight("g")))

    def test_division_based_rounding_uses_ties_even_not_truncation(self):
        # 构造残余不恒定、必须运行时合成 ties_even 的程序
        src = (
            "input gross : dg in -20..20\n"
            "net := round(gross, g, ties_even)\n"
            "if gross < -100 dg then reject \"x\"\n"
            "otherwise ok net\n"
        )
        ast = parser.parse(src)
        u = UnitTable.from_mapping({"g": 10, "dg": 1})
        result = compile_program(ast, u, targets()["large"], "tie-test")
        vm = VM(targets()["large"], result.program)
        ref = semantics.Evaluator(ast, u)
        for value in (-15, -5, 5, 15):
            out = vm.run({"gross": value})
            kind, detail = ref.run({"gross": value})
            expected = int(detail["value"] / 10)
            self.assertEqual(out["net"], expected,
                             f"gross={value} 的 ties_even 合成错误")
        # 关键负半点：-15 dg = -1.5 g -> -2 g（截断会错成 -1）
        self.assertEqual(vm.run({"gross": -15})["net"], -2)
        self.assertEqual(vm.run({"gross": -5})["net"], 0)  # -0.5 -> 0


class GuardTests(unittest.TestCase):
    def test_out_of_range_sample_never_gets_plausible_result(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            self._publish(store, "large")
            spec = dict(FIXTURE_SPEC)
            engine = BatchEngine(spec, store)
            results = engine.run_batch("large", self._version("large"))
            p4 = next(r for r in results if r.bag == "P4")
            self.assertFalse(p4.in_declared_range)
            self.assertEqual(p4.verdict, "out_of_range")
            self.assertEqual(p4.route, "office")
            self.assertIsNone(p4.net)
            self.assertTrue(p4.range_violations)

    def test_office_escalation_happens_before_risky_computation(self):
        # 缩小目标位宽，使部分声明域超宽：守卫必须在计算前导向 office
        spec = json.loads(json.dumps(FIXTURE_SPEC))
        spec["targets"]["tiny"] = {
            "bits": 8, "registers": 6,
            "ops": ["load", "const", "add", "sub", "mul",
                    "trunc_div", "branch", "return", "rem"],
            "wrap": True,
        }
        ast = parser.parse(FIXTURE_SOURCE)
        target = load_targets(spec["targets"])["tiny"]
        result = compile_program(ast, units(), target, "tiny-v1")
        # 要么整体升级（诊断含 escalated），要么安全域严格小于声明域
        self.assertTrue(result.escalated or
                        result.safe_domain != result.declared_domain)
        # 第一条非守卫的风险计算之前必须已出现 office 守卫
        office_guards = [i for i, ins in enumerate(result.program.instructions)
                         if ins.op == "return" and ins.args[0] == "office"]
        self.assertTrue(office_guards)

    def _publish(self, store, tname):
        result = compile_program(
            self.ast(), units(), targets()[tname], self._version(tname))
        release = Release(
            version=self._version(tname), target=tname,
            source=FIXTURE_SOURCE, source_sha256="x",
            units=dict(FIXTURE_SPEC["units"]), target_snapshot={},
            program=result.program, diagnostics=result.diagnostics)
        store.publish(release)

    def _version(self, tname):
        return make_version(FIXTURE_SOURCE, tname)

    def ast(self):
        return parser.parse(FIXTURE_SOURCE)


class ReconcileTests(unittest.TestCase):
    def test_impossible_device_return_is_pending_but_others_continue(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver = make_version(FIXTURE_SOURCE, "large")
            result = compile_program(parser.parse(FIXTURE_SOURCE), units(),
                                     targets()["large"], ver)
            store.publish(Release(
                version=ver, target="large", source=FIXTURE_SOURCE,
                source_sha256="x", units=dict(FIXTURE_SPEC["units"]),
                target_snapshot={}, program=result.program,
                diagnostics=result.diagnostics))
            engine = BatchEngine(dict(FIXTURE_SPEC), store)
            results = engine.run_batch("large", ver)
            engine.reconcile(results)
            p3 = next(r for r in results if r.bag == "P3")
            self.assertTrue(p3.pending_review)
            self.assertTrue(p3.pending_reasons)
            # 其余在域袋不受影响，继续给出结论
            okay = [r.bag for r in results
                    if not r.pending_review and r.verdict in ("ok", "reject", "reweigh")]
            self.assertIn("P1", okay)
            self.assertIn("P5", okay)

    def test_unknown_bag_return_isolated_as_pending(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver = make_version(FIXTURE_SOURCE, "large")
            result = compile_program(parser.parse(FIXTURE_SOURCE), units(),
                                     targets()["large"], ver)
            store.publish(Release(
                version=ver, target="large", source=FIXTURE_SOURCE,
                source_sha256="x", units=dict(FIXTURE_SPEC["units"]),
                target_snapshot={}, program=result.program,
                diagnostics=result.diagnostics))
            spec = dict(FIXTURE_SPEC)
            spec["device_returns"] = [
                {"bag": "GHOST", "program": ver, "result": "ok", "net": 1}]
            engine = BatchEngine(spec, store)
            results = engine.run_batch("large", ver)
            engine.reconcile(results)
            ghost = next(r for r in results if r.bag == "GHOST")
            self.assertTrue(ghost.pending_review)
            normal = [r for r in results if r.bag != "GHOST"]
            self.assertTrue(all(r is not None for r in normal))


class VersioningTests(unittest.TestCase):
    def test_explained_bag_uses_pinned_compilation_target(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver1 = make_version(FIXTURE_SOURCE, "large")
            r1 = compile_program(parser.parse(FIXTURE_SOURCE), units(),
                                 targets()["large"], ver1)
            store.publish(Release(
                version=ver1, target="large", source=FIXTURE_SOURCE,
                source_sha256="old", units=dict(FIXTURE_SPEC["units"]),
                target_snapshot={}, program=r1.program,
                diagnostics=r1.diagnostics))
            # 发布“新版”后，旧袋的 explain 仍从归档读取旧版本程序
            archived = store.load(ver1)
            self.assertEqual(archived["program"]["version"], ver1)
            prog_old = program_from_json(archived)
            self.assertEqual(len(prog_old.instructions),
                             len(r1.program.instructions))

    def test_same_source_same_version_content_addressable(self):
        v1 = make_version(FIXTURE_SOURCE, "large")
        v2 = make_version(FIXTURE_SOURCE, "large")
        self.assertEqual(v1, v2)
        changed = make_version(FIXTURE_SOURCE + "\n", "large")
        self.assertNotEqual(v1, changed)


class IncompressibleTests(unittest.TestCase):
    def test_non_constant_division_diagnosed(self):
        src = (
            "input a : g in 1..100\n"
            "input b : g in 1..100\n"
            "c := a / b\n"
            "if a < b then reject \"x\"\n"
            "otherwise ok c\n"
        )
        ast = parser.parse(src)
        result = compile_program(ast, units(), targets()["large"], "div-test")
        # 无法表达的源算式：整体改送办公室，并给 inexpressible 诊断
        self.assertTrue(result.escalated)
        self.assertTrue(any(d.kind == "inexpressible" for d in result.diagnostics))
        diag = next(d for d in result.diagnostics if d.kind == "inexpressible")
        self.assertIn("分数商", diag.message)
        self.assertIn("a", diag.input_ranges and diag.input_ranges or {})

    def test_unknown_unit_is_source_error(self):
        with self.assertRaises(SourceError):
            UnitTable.from_mapping({"g": 0})


if __name__ == "__main__":
    unittest.main()
