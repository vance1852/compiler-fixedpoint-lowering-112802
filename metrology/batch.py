"""设备执行、批量回传核对与单袋溯源。

关键纪律
========
- 量程以外的样本不进入整数机，不会拿到形式正确的整数结论冒充有效读数；
  它们被标记为 ``out_of_range`` 并附越界变量，由办公室解释。
- 设备只执行已发布版本的程序。回传若引用未知版本、未知袋号，或结果与按
  当时编译目标重放的整数执行不一致，该袋按 ``待核对`` 处理，其余记录继续。
- 两袋的量程状态、精度回执、复称理由各自独立，互不串用。
- 升级办公室后仍使用同一读值和同一套规则（源口径精确重放）。
"""

from dataclasses import dataclass, field
from fractions import Fraction

from . import ast as ast_module
from . import parser, semantics
from .interval import Interval
from .isa import Program, VM, MachineError
from .program import ProgramStore
from .targets import load_targets
from .units import UnitTable


# ---------------------------------------------------------------------------
# 归档程序反序列化
# ---------------------------------------------------------------------------
def program_from_json(data: dict) -> Program:
    from .isa import Instruction
    p = data["program"] if "program" in data else data
    instructions = [
        Instruction(ins["op"], ins["args"],
                    source_line=ins.get("source_line"))
        for ins in p["instructions"]]
    return Program(
        target=p["target"], version=p["version"],
        scale_unit=p["scale_unit"], input_units=dict(p["input_units"]),
        instructions=instructions, labels=dict(p["labels"]))


# ---------------------------------------------------------------------------
# 单袋记录
# ---------------------------------------------------------------------------
@dataclass
class BagResult:
    bag: str
    readings: dict
    in_declared_range: bool
    range_violations: list
    precision_receipt: dict          # 每个输入的刻度单位与是否在合法刻度上
    route: str                       # device | office
    device_version: str | None
    verdict: str                     # ok/reject/reweigh/out_of_range/office
    reason: str | None
    net: int | None
    source_verdict: str              # 源口径参考结论
    source_detail: dict
    trace: list = field(default_factory=list)
    matched_return: dict | None = None
    pending_review: bool = False
    pending_reasons: list = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "bag": self.bag,
            "readings": dict(self.readings),
            "in_declared_range": self.in_declared_range,
            "range_violations": list(self.range_violations),
            "precision_receipt": dict(self.precision_receipt),
            "route": self.route,
            "device_version": self.device_version,
            "verdict": self.verdict,
            "reason": self.reason,
            "net": self.net,
            "source_verdict": self.source_verdict,
            "trace": list(self.trace),
            "matched_return": self.matched_return,
            "pending_review": self.pending_review,
            "pending_reasons": list(self.pending_reasons),
        }


class BatchEngine:
    """把交接资料、已发布程序与设备回传串起来的批量引擎。"""

    def __init__(self, spec: dict, store: ProgramStore):
        self.spec = spec
        self.units = UnitTable.from_mapping(spec["units"])
        self.targets = load_targets(spec["targets"])
        self.store = store
        self.ast = parser.parse(_source_from_spec(spec, store))
        self.declared = {d.name: Interval(d.low, d.high)
                         for d in self.ast.inputs}
        self._ast_cache: dict[str, ast_module.Program] = {}

    def ast_for_version(self, version: str):
        """按归档版本取当时的源码 AST（版本钉住复算的关键）。"""
        if version not in self._ast_cache:
            release = self.store.load(version)
            self._ast_cache[version] = parser.parse(release["source"])
        return self._ast_cache[version]

    # -- 前置校验 ------------------------------------------------------------
    def validate_reading(self, bag: str, readings: dict) -> tuple[bool, list, dict]:
        return self._validate_against(bag, readings, self.ast, self.declared)

    def _validate_against(self, bag, readings, program_ast, declared):
        violations, receipt = [], {}
        for decl in program_ast.inputs:
            name = decl.name
            if name not in readings:
                violations.append(f"{bag}: 缺少输入 {name}")
                receipt[name] = {"unit": decl.unit, "on_scale": False}
                continue
            value = readings[name]
            on_scale = isinstance(value, int)
            box = declared[name]
            if not on_scale:
                violations.append(f"{bag}: {name}={value!r} 不是刻度整数")
            elif not (box.low <= value <= box.high):
                violations.append(
                    f"{bag}: {name}={value} 超出合法刻度区间 [{box.low}, {box.high}] {decl.unit}")
            receipt[name] = {"unit": decl.unit, "on_scale": on_scale,
                             "within_range": on_scale and box.low <= value <= box.high}
        return (not violations), violations, receipt

    # -- 单袋执行 ------------------------------------------------------------
    def run_bag(self, bag: str, readings: dict,
                target_name: str, version: str) -> BagResult:
        # 版本钉住：本袋的量程、规则与参考求值都按当时发布的源码
        version_ast = self.ast_for_version(version)
        declared = {d.name: Interval(d.low, d.high)
                    for d in version_ast.inputs}
        ok, violations, receipt = self._validate_against(
            bag, readings, version_ast, declared)
        reference = semantics.Evaluator(version_ast, self.units)
        src_kind, src_detail = reference.run(readings)
        if not ok:
            # 量程/精度失效：不允许机器给形式正确的整数结论
            return BagResult(
                bag=bag, readings=dict(readings),
                in_declared_range=False, range_violations=violations,
                precision_receipt=receipt, route="office",
                device_version=None, verdict="out_of_range",
                reason="; ".join(violations), net=None,
                source_verdict=src_kind, source_detail=src_detail)
        release = self.store.load(version)
        program = program_from_json(release)
        target = self.targets[target_name]
        vm = VM(target, program)
        try:
            device_out = vm.run(readings)
        except MachineError as exc:
            # 设备执行异常：按约定在风险计算前升级办公室，用同一读值源口径解释
            return BagResult(
                bag=bag, readings=dict(readings),
                in_declared_range=True, range_violations=[],
                precision_receipt=receipt, route="office",
                device_version=version, verdict="office",
                reason=f"设备执行异常转办公室：{exc}", net=None,
                source_verdict=src_kind, source_detail=src_detail)
        verdict, reason, net = self._interpret(device_out)
        if verdict == "office":
            return BagResult(
                bag=bag, readings=dict(readings),
                in_declared_range=True, range_violations=[],
                precision_receipt=receipt, route="office",
                device_version=version, verdict="office",
                reason=reason, net=None,
                source_verdict=src_kind, source_detail=src_detail,
                trace=device_out.get("trace", []))
        return BagResult(
            bag=bag, readings=dict(readings),
            in_declared_range=True, range_violations=[],
            precision_receipt=receipt, route="device",
            device_version=version, verdict=verdict, reason=reason, net=net,
            source_verdict=src_kind, source_detail=src_detail,
            trace=device_out.get("trace", []))

    @staticmethod
    def _interpret(out: dict) -> tuple[str, str | None, int | None]:
        verdict = out["verdict"]
        if verdict == "ok":
            return "ok", None, out["net"]
        return verdict, out.get("reason"), None

    # -- 批量：资料里的 samples ----------------------------------------------
    def run_batch(self, target_name: str, version: str) -> list[BagResult]:
        results = []
        for sample in self.spec["samples"]:
            readings = {d.name: sample[d.name] for d in self.ast.inputs}
            results.append(self.run_bag(sample["bag"], readings,
                                        target_name, version))
        return results

    # -- 设备回传对账 --------------------------------------------------------
    def reconcile(self, results: list[BagResult]) -> list[BagResult]:
        by_bag = {r.bag: r for r in results}
        for record in self.spec.get("device_returns", []):
            bag = record.get("bag")
            result = by_bag.get(bag)
            if result is None:
                # 未知袋号：独立待核对项，不影响其他记录
                result = BagResult(
                    bag=bag, readings={}, in_declared_range=False,
                    range_violations=[f"回传引用了未知袋号 {bag}"],
                    precision_receipt={}, route="office",
                    device_version=record.get("program"),
                    verdict="out_of_range", reason="未知袋号", net=None,
                    source_verdict="unknown", source_detail={})
                by_bag[bag] = result
                results.append(result)
            self._check_return(record, result)
        return results

    def _check_return(self, record: dict, result: BagResult) -> None:
        result.matched_return = dict(record)
        reasons = result.pending_reasons
        # 1) 程序身份：回传程序必须是已发布版本，且与本袋下发版本一致
        prog_id = record.get("program")
        if prog_id != result.device_version:
            reasons.append(
                f"回传程序 {prog_id!r} 与本袋下发版本 {result.device_version!r} 不一致")
        else:
            try:
                self.store.load(prog_id)
            except KeyError:
                reasons.append(f"回传程序 {prog_id!r} 不在已发布归档中，无法证明其来源")
        # 2) 结果与按当时编译目标的整数重放必须一致
        if result.verdict == "out_of_range":
            # 量程外样本本不应有设备结论；任何形式正确的回传都不可信
            reasons.append("该袋量程/精度无效，设备不应产生有效结论")
        else:
            returned_verdict = record.get("result")
            if returned_verdict != result.verdict:
                reasons.append(
                    f"回传结论 {returned_verdict!r} 与重放结论 {result.verdict!r} 不符")
            elif returned_verdict == "ok" and record.get("net") != result.net:
                reasons.append(
                    f"回传净含量 {record.get('net')} 与重放净含量 {result.net} 不符")
            if record.get("reason") is not None and record.get("reason") != result.reason:
                reasons.append(
                    f"回传原因 {record.get('reason')!r} 与重放原因 {result.reason!r} 不符")
        result.pending_review = bool(reasons)

    # -- 溯源：为什么进了复称 ------------------------------------------------
    def explain(self, result: BagResult) -> dict:
        """把一袋的设备执行轨迹映射回 DSL 的舍入/判定语句。"""
        source_lines = _program_source_lines(self.spec, self.store)
        steps = []
        for event in result.trace:
            entry = {"pc": event["pc"], "op": event["op"], "args": event.get("args", [])}
            line = event.get("source_line")
            if line:
                entry["source_line"] = line
                entry["source_text"] = source_lines.get(line)
            if "taken" in event:
                entry["taken"] = event["taken"]
            steps.append(entry)
        deciding = self._deciding_rule(result, source_lines)
        return {
            "bag": result.bag,
            "verdict": result.verdict,
            "reason": result.reason,
            "route": result.route,
            "device_version": result.device_version,
            "deciding_statement": deciding,
            "source_values": _stringify_values(result.source_detail.get("values", {})),
            "steps": steps,
            "pending_review": result.pending_review,
            "pending_reasons": result.pending_reasons,
        }

    def _deciding_rule(self, result: BagResult,
                       source_lines: dict[int, str]) -> dict | None:
        loc = result.source_detail.get("rule_loc")
        if loc is None:
            return None
        return {"line": loc.line, "text": source_lines.get(loc.line)}

    # -- 辅助 ----------------------------------------------------------------
    def cache_instructions(self, version: str) -> None:
        """预载某版本指令，供离线检查使用（执行本身不依赖缓存）。"""
        release = self.store.load(version)
        self._instructions_cache = program_from_json(release).instructions


def _source_from_spec(spec: dict, store: ProgramStore) -> str:
    if "source" in spec:
        return spec["source"]
    # 归档里的首个发布版本携带源码；批量执行以发布内容为准
    versions = store.versions()
    if not versions:
        raise ValueError("没有已发布程序，无法执行批量核对")
    return store.load(versions[0])["source"]


def _program_source_lines(spec: dict, store: ProgramStore) -> dict[int, str]:
    source = _source_from_spec(spec, store)
    return {idx: line for idx, line in enumerate(source.splitlines(), start=1)}


def _stringify_values(values: dict) -> dict:
    out = {}
    for name, value in values.items():
        if isinstance(value, Fraction):
            out[name] = {"fraction": str(value),
                         "decimal": float(value)}
        else:
            out[name] = value
    return out
