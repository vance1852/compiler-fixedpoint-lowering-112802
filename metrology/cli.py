"""计量组的命令行工具。

子命令
------
check      复核 DSL 与单位/目标资料的适用范围
compile    编译新换算到指定目标，发布整数程序到归档目录
programs   列出已发布版本
batch      按指定目标+版本批量执行资料中的样本
receive    对账设备批量回传，标出待核对袋并继续处理其余记录
explain    从实际执行轨迹追查某袋为何进入复称/拒收
trace      显示整数程序的人读汇编
"""

import argparse
import json
import sys
from pathlib import Path

from . import parser, semantics
from .batch import BatchEngine, program_from_json
from .compiler import compile_program
from .emitter import Inexpressible
from .isa import dump_json
from .program import ProgramStore, Release, make_version
from .targets import load_targets
from .units import UnitTable


def _load_spec(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def cmd_check(args) -> int:
    spec = _load_spec(Path(args.spec))
    source = _load_source(Path(args.source))
    units = UnitTable.from_mapping(spec["units"])
    program_ast = parser.parse(source)
    semantics.Checker(program_ast, units).check()
    targets = load_targets(spec["targets"])
    out = {
        "输入声明": [
            {"name": d.name, "unit": d.unit, "区间": [d.low, d.high]}
            for d in program_ast.inputs],
        "判定条数": len(program_ast.rules),
        "目标能力": {name: {"bits": t.bits, "寄存器": t.registers,
                            "指令": sorted(t.ops)}
                     for name, t in targets.items()},
        "结论": "源码与资料适用范围一致，可以编译",
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_compile(args) -> int:
    spec = _load_spec(Path(args.spec))
    source = _load_source(Path(args.source))
    units = UnitTable.from_mapping(spec["units"])
    targets = load_targets(spec["targets"])
    if args.target not in targets:
        print(f"未知目标 {args.target}，可选：{sorted(targets)}", file=sys.stderr)
        return 2
    program_ast = parser.parse(source)
    version = args.version or make_version(source, args.target)
    try:
        result = compile_program(program_ast, units, targets[args.target], version)
    except Inexpressible as exc:
        print(json.dumps({"编译失败": str(exc), "target": args.target},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    store = ProgramStore(args.store)
    release = Release(
        version=version, target=args.target, source=source,
        source_sha256=__import__("hashlib").sha256(source.encode("utf-8")).hexdigest(),
        units=dict(spec["units"]),
        target_snapshot={"bits": targets[args.target].bits,
                         "registers": targets[args.target].registers,
                         "ops": sorted(targets[args.target].ops),
                         "wrap": targets[args.target].wrap},
        program=result.program, diagnostics=result.diagnostics)
    path = store.publish(release)
    if args.emit:
        emit_path = Path(args.emit)
        emit_path.parent.mkdir(parents=True, exist_ok=True)
        if args.emit.endswith(".txt"):
            emit_path.write_text(result.program.to_text(), encoding="utf-8")
        else:
            emit_path.write_text(dump_json(result.program), encoding="utf-8")
    print(json.dumps({
        "version": version, "target": args.target,
        "归档": str(path), "指令条数": len(result.program.instructions),
        "诊断": [d.format() for d in result.diagnostics],
        "安全域": {k: [v.low, v.high] for k, v in result.safe_domain.items()},
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_programs(args) -> int:
    store = ProgramStore(args.store)
    print(json.dumps({"versions": store.versions()}, ensure_ascii=False, indent=2))
    return 0


def _engine(args) -> tuple[BatchEngine, dict]:
    spec = _load_spec(Path(args.spec))
    store = ProgramStore(args.store)
    if "source" not in spec:
        versions = store.versions()
        if not versions:
            raise SystemExit("归档中没有已发布程序，请先 compile")
        spec["source"] = store.load(versions[0])["source"]
    return BatchEngine(spec, store), spec


def cmd_batch(args) -> int:
    engine, _ = _engine(args)
    results = engine.run_batch(args.target, args.version)
    engine.reconcile(results)
    payload = [r.to_json() for r in results]
    if args.output:
        Path(args.output).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_receive(args) -> int:
    engine, _ = _engine(args)
    results = engine.run_batch(args.target, args.version)
    engine.reconcile(results)
    summary = {
        "处理袋数": len(results),
        "待核对": [r.bag for r in results if r.pending_review],
        "待核对原因": {r.bag: r.pending_reasons for r in results if r.pending_review},
        "正常设备结论": [r.bag for r in results
                        if not r.pending_review and r.route == "device"],
        "改送办公室": [r.bag for r in results if r.route == "office"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_explain(args) -> int:
    engine, _ = _engine(args)
    readings = None
    for sample in engine.spec["samples"]:
        if sample["bag"] == args.bag:
            readings = {d.name: sample[d.name] for d in engine.ast.inputs}
            break
    if readings is None:
        print(f"资料中找不到袋 {args.bag}", file=sys.stderr)
        return 2
    result = engine.run_bag(args.bag, readings, args.target, args.version)
    engine.reconcile([result])
    print(json.dumps(engine.explain(result), ensure_ascii=False, indent=2))
    return 0


def cmd_trace(args) -> int:
    store = ProgramStore(args.store)
    release = store.load(args.version)
    program = program_from_json(release)
    print(program.to_text())
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--spec", default="fixtures/inputs.json", help="交接资料 JSON")
    p.add_argument("--store", default="releases", help="程序归档目录")
    sub = p.add_subparsers(dest="action", required=True)

    sp = sub.add_parser("check", help="复核源码与资料适用范围")
    sp.add_argument("--source", default="fixtures/program.txt")
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser("compile", help="编译并发布整数程序")
    sp.add_argument("--source", default="fixtures/program.txt")
    sp.add_argument("--target", required=True)
    sp.add_argument("--version")
    sp.add_argument("--emit", help="额外写出 JSON 或 .txt 整数程序文件")
    sp.set_defaults(func=cmd_compile)

    sp = sub.add_parser("programs", help="列出已发布版本")
    sp.set_defaults(func=cmd_programs)

    sp = sub.add_parser("batch", help="批量执行样本")
    sp.add_argument("--target", required=True)
    sp.add_argument("--version", required=True)
    sp.add_argument("--output")
    sp.set_defaults(func=cmd_batch)

    sp = sub.add_parser("receive", help="对账设备回传")
    sp.add_argument("--target", required=True)
    sp.add_argument("--version", required=True)
    sp.set_defaults(func=cmd_receive)

    sp = sub.add_parser("explain", help="追查单袋的判定路径")
    sp.add_argument("--bag", required=True)
    sp.add_argument("--target", required=True)
    sp.add_argument("--version", required=True)
    sp.set_defaults(func=cmd_explain)

    sp = sub.add_parser("trace", help="显示版本的人读汇编")
    sp.add_argument("--version", required=True)
    sp.set_defaults(func=cmd_trace)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
