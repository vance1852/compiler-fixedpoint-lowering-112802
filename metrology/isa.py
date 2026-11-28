"""仓库约定的整数指令接口与秤旁目标能力。

指令为纯 JSON 可序列化的整数指令，所有寄存器均为有符号定宽整数：

``load rd, name``          读入已登记刻度上的整数到 rd
``const rd, n``            装入整数常数 n（必须在目标位宽内）
``add/sub/mul rd, ra, rb`` rd = (ra OP rb) 按低位回卷
``trunc_div rd, ra, rb``   rd = trunc(ra / rb)，向零截断；rb 为 0 时停机
``rem rd, ra, rb``         与 trunc_div 同一商余约定：ra = q*rb + r
``branch op, ra, rb, L``   比较成立则跳转到标号 L（op 同 DSL 比较符）
``jump L``                 无条件跳转
``return verdict, ...``    结束本袋，给出结论

指令接口不设浮点、不设移位：除法只能用 trunc_div，因此 ties_even 必须由
编译器合成，不能依赖机器的隐式舍入。
"""

import json
from dataclasses import dataclass, field

from .diagnostics import SourceError

VERDICTS = ("ok", "reject", "reweigh", "office", "out_of_range")


@dataclass(frozen=True)
class Target:
    """一种秤旁指令能力。"""

    name: str
    bits: int
    registers: int
    ops: frozenset[str]
    wrap: bool

    @classmethod
    def from_mapping(cls, name: str, data: dict) -> "Target":
        return cls(name=name, bits=int(data["bits"]),
                   registers=int(data["registers"]),
                   ops=frozenset(data["ops"]),
                   wrap=bool(data.get("wrap", False)))

    @property
    def int_min(self) -> int:
        return -(1 << (self.bits - 1))

    @property
    def int_max(self) -> int:
        return (1 << (self.bits - 1)) - 1

    def check_op(self, op: str) -> None:
        if op not in self.ops:
            raise SourceError(f"目标 {self.name} 不支持指令 {op}（可用：{sorted(self.ops)}）")

    def wrap_value(self, value: int) -> int:
        """按目标位宽做有符号低位回卷。"""
        if not self.wrap:
            return value
        modulus = 1 << self.bits
        value %= modulus
        if value >= 1 << (self.bits - 1):
            value -= modulus
        return value

    def in_range(self, value: int) -> bool:
        return self.int_min <= value <= self.int_max


# ---------------------------------------------------------------------------
# 指令对象（编译产物中的 elements）
# ---------------------------------------------------------------------------
@dataclass
class Instruction:
    op: str
    args: list
    label: str | None = None       # 该指令位置可绑定的标号
    source_line: int | None = None  # 溯源：对应 DSL 行号

    def to_json(self) -> dict:
        data = {"op": self.op, "args": list(self.args)}
        if self.source_line is not None:
            data["source_line"] = self.source_line
        return data


@dataclass
class Program:
    """编译出的整数程序（不含目标外的解释逻辑）。"""

    target: str
    version: str
    scale_unit: str                       # 寄存器内整数所用质量单位
    input_units: dict[str, str]
    instructions: list[Instruction] = field(default_factory=list)
    labels: dict[str, int] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "target": self.target,
            "version": self.version,
            "scale_unit": self.scale_unit,
            "input_units": dict(self.input_units),
            "instructions": [ins.to_json() for ins in self.instructions],
            "labels": dict(self.labels),
        }

    def to_text(self) -> str:
        """人读汇编形式，标号独占一行，与 JSON 指令一一对应。"""
        label_at = {pc: name for name, pc in self.labels.items()}
        lines = [f"# target={self.target} version={self.version} scale={self.scale_unit}"]
        for pc, ins in enumerate(self.instructions):
            if pc in label_at:
                lines.append(f"{label_at[pc]}:")
            lines.append(f"  {ins.op} " + ", ".join(str(a) for a in ins.args)
                         + (f"        # line {ins.source_line}" if ins.source_line else ""))
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 整数机模拟器：与秤旁程序同口径执行
# ---------------------------------------------------------------------------
class MachineError(Exception):
    """设备执行异常（除零、越界常数、未知标号等）。"""


def trunc_div(a: int, b: int) -> int:
    """向零截断的整数除法，与 C 的 / 约定一致。"""
    if b == 0:
        raise MachineError("trunc_div 除数为 0")
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def trunc_rem(a: int, b: int) -> int:
    """与 trunc_div 同一商余约定：a = trunc_div(a,b)*b + rem(a,b)。"""
    if b == 0:
        raise MachineError("rem 除数为 0")
    return a - trunc_div(a, b) * b


class VM:
    """按目标能力执行 :class:`Program`。

    输入必须已经是程序声明刻度上的整数；量程/精度把关在 batch 层做，
    VM 只忠实执行整数指令并回传设备视角的结果。
    """

    def __init__(self, target: Target, program: Program):
        self.target = target
        self.program = program

    def run(self, readings: dict[str, int]) -> dict:
        t, p = self.target, self.program
        regs = [0] * t.registers
        # 标号在编译期已解析为指令下标；这里兼容文本/JSON 两种载入方式
        labels = p.labels

        def check_reg(r: int) -> None:
            if not (0 <= r < t.registers):
                raise MachineError(f"寄存器 r{r} 超出目标 {t.name} 的 {t.registers} 个寄存器")

        pc = 0
        steps = 0
        max_steps = max(1000, 4 * len(p.instructions) + 100)
        trace: list[dict] = []

        def record_of(ins: Instruction) -> dict:
            entry = {"pc": pc, "op": ins.op, "args": list(ins.args)}
            if ins.source_line is not None:
                entry["source_line"] = ins.source_line
            return entry

        while pc < len(p.instructions):
            steps += 1
            if steps > max_steps:
                raise MachineError("指令步数超限，疑似分支死循环")
            ins = p.instructions[pc]
            record = record_of(ins)
            if ins.op == "load":
                rd, name = ins.args
                check_reg(rd)
                if name not in readings:
                    raise MachineError(f"缺少读数 {name}")
                value = int(readings[name])
                if not t.in_range(value):
                    raise MachineError(f"读数 {name}={value} 超出 {t.bits} 位有符号范围")
                regs[rd] = value
            elif ins.op == "const":
                rd, n = ins.args
                check_reg(rd)
                if not t.in_range(n):
                    raise MachineError(f"常数 {n} 超出 {t.bits} 位有符号范围")
                regs[rd] = n
            elif ins.op in ("add", "sub", "mul"):
                rd, ra, rb = ins.args
                check_reg(rd); check_reg(ra); check_reg(rb)
                a, b = regs[ra], regs[rb]
                raw = {"add": a + b, "sub": a - b, "mul": a * b}[ins.op]
                regs[rd] = t.wrap_value(raw)
                record["wrapped"] = (raw != regs[rd])
            elif ins.op == "trunc_div":
                rd, ra, rb = ins.args
                check_reg(rd); check_reg(ra); check_reg(rb)
                regs[rd] = trunc_div(regs[ra], regs[rb])
            elif ins.op == "rem":
                rd, ra, rb = ins.args
                check_reg(rd); check_reg(ra); check_reg(rb)
                regs[rd] = trunc_rem(regs[ra], regs[rb])
            elif ins.op == "branch":
                op, ra, rb, label = ins.args
                check_reg(ra); check_reg(rb)
                if label not in labels:
                    raise MachineError(f"未知标号 {label}")
                record["taken"] = _compare(op, regs[ra], regs[rb])
                trace.append(record)
                if record["taken"]:
                    pc = labels[label]
                    continue
            elif ins.op == "jump":
                label = ins.args[0]
                if label not in labels:
                    raise MachineError(f"未知标号 {label}")
                record["taken"] = True
                trace.append(record)
                pc = labels[label]
                continue
            elif ins.op == "return":
                verdict = ins.args[0]
                if verdict not in VERDICTS:
                    raise MachineError(f"未知结论 {verdict}")
                payload = {"verdict": verdict}
                if verdict in ("ok",):
                    payload["net"] = regs[ins.args[1]]
                else:
                    payload["reason"] = ins.args[1]
                payload["trace"] = trace + [{"pc": pc, "op": "return", "args": list(ins.args)}]
                return payload
            else:
                raise MachineError(f"未知指令 {ins.op}")
            trace.append(record)
            pc += 1
        raise MachineError("程序未执行 return 即结束")


def _compare(op: str, a: int, b: int) -> bool:
    return {
        "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
        "==": a == b, "!=": a != b,
    }[op]


def dump_json(program: Program) -> str:
    return json.dumps(program.to_json(), ensure_ascii=False, indent=2)
