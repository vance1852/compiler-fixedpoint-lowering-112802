"""端到端业务纪律：读数身份、袋间隔离、when 停用、版本钉住复算。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from metrology import parser, semantics
from metrology.batch import BatchEngine, program_from_json
from metrology.compiler import compile_program
from metrology.isa import VM
from metrology.program import ProgramStore, Release, make_version
from metrology.targets import load_targets
from metrology.units import UnitTable


SPEC = json.loads(Path("fixtures/inputs.json").read_text(encoding="utf-8"))
SOURCE = Path("fixtures/program.txt").read_text(encoding="utf-8")


def _publish(store, target_name, source=SOURCE):
    units = UnitTable.from_mapping(SPEC["units"])
    targets = load_targets(SPEC["targets"])
    ver = make_version(source, target_name)
    result = compile_program(parser.parse(source), units,
                             targets[target_name], ver)
    store.publish(Release(
        version=ver, target=target_name, source=source,
        source_sha256="snap", units=dict(SPEC["units"]),
        target_snapshot={}, program=result.program,
        diagnostics=result.diagnostics))
    return ver, result


class ReadingIdentityTests(unittest.TestCase):
    def test_same_variable_in_two_places_is_one_reading(self):
        # 表达式里同一输入出现两次，机器两次 load 必须读到同一值
        src = (
            "input gross : g in 0..100\n"
            "input tare : g in 0..10\n"
            "net := round(gross + gross - tare, g, ties_even)\n"
            "if gross < tare then reject \"x\"\n"
            "otherwise ok net\n"
        )
        units = UnitTable.from_mapping(SPEC["units"])
        target = load_targets(SPEC["targets"])["large"]
        result = compile_program(parser.parse(src), units, target, "ident")
        vm = VM(target, result.program)
        ref = semantics.Evaluator(parser.parse(src), units)
        for gross in (10, 37, 100):
            readings = {"gross": gross, "tare": 2}
            out = vm.run(readings)
            kind, detail = ref.run(readings)
            self.assertEqual(out["net"], int(detail["value"] / 10))


class BatchIsolationTests(unittest.TestCase):
    def test_two_bags_keep_independent_range_precision_and_reason(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver, _ = _publish(store, "large")
            spec = json.loads(json.dumps(SPEC))
            # 两袋：一个量程外，一个正常复称，状态必须各归其自身
            spec["samples"] = [
                {"bag": "A", "gross": 99999, "tare": 1, "bias": 0},
                {"bag": "B", "gross": 400, "tare": 5, "bias": 0},
            ]
            spec["device_returns"] = []
            engine = BatchEngine(spec, store)
            rows = {r.bag: r for r in engine.run_batch("large", ver)}
            self.assertFalse(rows["A"].in_declared_range)
            self.assertEqual(rows["A"].verdict, "out_of_range")
            self.assertTrue(rows["B"].in_declared_range)
            self.assertEqual(rows["B"].verdict, "reweigh")
            self.assertEqual(rows["B"].reason, "under")
            # 精度回执互不串用
            self.assertIn("gross", rows["A"].precision_receipt)
            self.assertFalse(
                rows["A"].precision_receipt["gross"]["within_range"])
            self.assertTrue(
                rows["B"].precision_receipt["gross"]["within_range"])

    def test_one_bad_return_does_not_block_other_records(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver, _ = _publish(store, "large")
            spec = json.loads(json.dumps(SPEC))
            spec["device_returns"] = [
                {"bag": "P1", "program": "unknown/ghost",
                 "result": "ok", "net": 1},
                {"bag": "P5", "program": ver, "result": "ok", "net": 495},
            ]
            engine = BatchEngine(spec, store)
            rows = {r.bag: r for r in engine.run_batch("large", ver)}
            engine.reconcile(list(rows.values()))
            self.assertTrue(rows["P1"].pending_review)
            self.assertFalse(rows["P5"].pending_review)


class WhenDisableDeviceTests(unittest.TestCase):
    def test_when_false_rule_disabled_on_machine(self):
        src = (
            "input gross : g in 0..100\n"
            "input tare : g in 0..10\n"
            "net := round(gross - tare, g, ties_even)\n"
            "if gross < 10 g when tare > 0 g then reweigh \"special\"\n"
            "otherwise ok net\n"
        )
        units = UnitTable.from_mapping(SPEC["units"])
        target = load_targets(SPEC["targets"])["large"]
        result = compile_program(parser.parse(src), units, target, "when")
        vm = VM(target, result.program)
        # tare=0：适用条件不满足，规则停用 -> ok，而不是按条件假值处理
        self.assertEqual(vm.run({"gross": 5, "tare": 0})["verdict"], "ok")
        # tare>0 且 gross<10：规则生效 -> reweigh
        out = vm.run({"gross": 5, "tare": 1})
        self.assertEqual(out["verdict"], "reweigh")
        self.assertEqual(out["reason"], "special")


class PinnedVersionTests(unittest.TestCase):
    def test_recompute_uses_archived_program_not_new_formula(self):
        with TemporaryDirectory() as tmp:
            store = ProgramStore(tmp)
            ver_old, _ = _publish(store, "large", SOURCE)
            old_program = program_from_json(store.load(ver_old))
            # 新规则：把复称阈值从 495 改成 500，发布为另一份源码
            new_source = SOURCE.replace("net < 495 g", "net < 500 g")
            ver_new, _ = _publish(store, "large", new_source)
            self.assertNotEqual(ver_old, ver_new)
            # 旧袋 P5(net=495) 按旧版本核算：495 不 < 495 -> ok
            spec = json.loads(json.dumps(SPEC))
            spec["device_returns"] = []
            engine = BatchEngine(spec, store)
            row_old = engine.run_bag(
                "P5", {"gross": 505, "tare": 10, "bias": 4}, "large", ver_old)
            self.assertEqual(row_old.verdict, "ok")
            # 同一读值按新版本核算：495 < 500 -> reweigh
            row_new = engine.run_bag(
                "P5", {"gross": 505, "tare": 10, "bias": 4}, "large", ver_new)
            self.assertEqual(row_new.verdict, "reweigh")
            # 归档的旧程序指令未被新版本改写
            self.assertEqual(
                len(program_from_json(store.load(ver_old)).instructions),
                len(old_program.instructions))


if __name__ == "__main__":
    unittest.main()
