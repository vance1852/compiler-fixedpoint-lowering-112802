"""源表达式 -> 整数指令的编译核心。

设计要点
========
1. 寄存器为有符号定宽整数，add/sub/mul 低位回卷。每条运算指令发射前用区间
   分析验证结果必在位宽内，否则该输入段改送办公室（在有风险的计算开始前
   就区分，绝不发出会静默回卷的指令）。
2. 源算式的显式 ``round`` 用区间/仿射信息分解为机器可表达的整数部分；
   无法在目标上忠实表达时产生 ``inexpressible`` 诊断并升级办公室，
   目标实际走不到的路径只产生 ``unreachable`` 提示，继续编译。
3. 判定按源码顺序发射，提前拒收不计算不再需要的表达式。
"""

from dataclasses import dataclass, field

from .interval import Affine
from .isa import Instruction, Program, Target


@dataclass
class Emitter:
    target: Target
    scale_unit: str
    input_units: dict[str, str]
    version: str
    instructions: list[Instruction] = field(default_factory=list)
    labels: dict[str, int] = field(default_factory=dict)
    free_regs: list[int] = field(default_factory=list)
    input_reg: dict[str, int] = field(default_factory=dict)
    _label_seq: int = 0

    def __post_init__(self):
        self.free_regs = list(range(self.target.registers))

    def new_label(self, hint: str) -> str:
        self._label_seq += 1
        return f"L{self._label_seq}_{hint}"

    def place(self, label: str) -> None:
        self.labels[label] = len(self.instructions)

    def emit(self, op: str, args: list, source_line: int | None = None) -> None:
        self.target.check_op(op)
        self.instructions.append(
            Instruction(op, list(args), source_line=source_line))

    def alloc(self) -> int:
        if not self.free_regs:
            raise RegisterPressure("寄存器不足，无法完成该计算序列")
        reg = self.free_regs.pop(0)
        if __import__("os").environ.get("METROLOGY_DEBUG_REGS"):
            self._live = getattr(self, "_live", set())
            if reg in self._live:
                raise AssertionError(f"寄存器 r{reg} 已占用却被再次分配")
            self._live.add(reg)
        return reg

    def release(self, reg: int) -> None:
        if __import__("os").environ.get("METROLOGY_DEBUG_REGS"):
            self._live = getattr(self, "_live", set())
            if reg not in self._live:
                raise AssertionError(f"寄存器 r{reg} 被双重释放或从未分配")
            self._live.discard(reg)
        if reg not in self.free_regs:
            self.free_regs.insert(0, reg)

    def load_input(self, name: str, line: int | None = None,
                   pinned: bool = True) -> int:
        """把指定输入读入一个新分配的寄存器。

        不做跨表达式缓存：缓存复用会让一个仍被引用的输入寄存器被重新分配，
        造成自乘等别名错误。单袋执行中输入不变，重读得到同一读数，
        “同一变量指向同一次读数”的语义由变量名与输入通道保证。
        ``pinned`` 参数仅为兼容旧调用，行为一致。
        """
        reg = self.alloc()
        self.emit("load", [reg, name], line)
        return reg

    def release_input(self, name: str) -> None:
        """无缓存模型下输入寄存器由 :meth:`release` 直接归还，此方法为空操作。"""
        return

    def const(self, value: int, line: int | None = None) -> int:
        if not self.target.in_range(value):
            raise Inexpressible(f"常数 {value} 超出 {self.target.bits} 位有符号范围")
        reg = self.alloc()
        self.emit("const", [reg, value], line)
        return reg

    def finish(self) -> Program:
        return Program(self.target.name, self.version, self.scale_unit,
                       dict(self.input_units), self.instructions, dict(self.labels))


class CompileAbort(Exception):
    """内部信号：当前目标无法继续忠实编译。"""


class RegisterPressure(CompileAbort):
    pass


class Inexpressible(CompileAbort):
    pass


# ---------------------------------------------------------------------------
# 表达式编译结果：寄存器编号 + 该寄存器的单位（质量单位或 None 表无量纲）
# ---------------------------------------------------------------------------
@dataclass
class RegExpr:
    reg: int
    unit: str | None
    affine: Affine          # 底刻度仿射式，用于区间校验
    line: int | None = None
