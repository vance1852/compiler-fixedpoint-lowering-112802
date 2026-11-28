"""编译/核对阶段的诊断信息。

诊断不直接抛异常打断整个编译：可达但无法在目标上表达的源算式要明确指出
（含源码位置与涉及的输入范围），而目标实际上走不到的路径可以继续编译。
只有源码本身不成立时才抛 :class:`SourceError`。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Location:
    """源码位置：1 起始行号与列号。"""

    line: int
    column: int

    def __str__(self) -> str:
        return f"第{self.line}行第{self.column}列"


class SourceError(Exception):
    """源码级错误：词法、语法、单位/维度不合法等，无法形成有效编译目标。"""


@dataclass(frozen=True)
class Diagnostic:
    """一条可报告的编译诊断。

    kind:
        - ``inexpressible`` 路径可达，但目标整数指令无法忠实表达该源算式
        - ``unreachable``    源规则在声明输入域内永远走不到（仅提示，不阻断）
        - ``escalated``      某输入区间被改送办公室，及触发原因
    """

    kind: str
    message: str
    location: Location | None = None
    input_ranges: dict | None = None

    def format(self) -> str:
        head = {
            "inexpressible": "无法表达",
            "unreachable": "不可达路径",
            "escalated": "改送办公室",
        }[self.kind]
        where = f"（{self.location}）" if self.location else ""
        ranges = f" 输入范围={self.input_ranges}" if self.input_ranges else ""
        return f"[{head}]{where} {self.message}{ranges}"
