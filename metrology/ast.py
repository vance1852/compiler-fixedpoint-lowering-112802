"""计量 DSL 的抽象语法树。

表达式节点只描述源算式，不绑定任何机器表示。``unit`` 为 None 表示无量纲。
"""

from dataclasses import dataclass, field

from .diagnostics import Location


@dataclass(frozen=True, kw_only=True)
class Node:
    loc: Location | None = field(default=None, compare=False)


@dataclass(frozen=True)
class InputDecl:
    name: str
    unit: str
    low: int
    high: int
    loc: Location | None = field(default=None, compare=False)


@dataclass(frozen=True)
class IntLit(Node):
    value: int
    unit: str | None = None  # None => 无量纲整数


@dataclass(frozen=True)
class Var(Node):
    name: str


@dataclass(frozen=True)
class BinOp(Node):
    op: str  # + - * /
    left: Node
    right: Node


@dataclass(frozen=True)
class Round(Node):
    """round(inner, unit, ties_even)：量化到 unit 的整格。"""

    inner: Node
    unit: str


@dataclass(frozen=True)
class Comparison(Node):
    op: str  # < <= > >= == !=
    left: Node
    right: Node


@dataclass(frozen=True)
class Assign:
    """name := expr"""

    name: str
    expr: Node
    loc: Location | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Rule:
    """一条判定。

    when 为可适用条件：该输入不满足条件时本规则停用（既不拒收也不复称），
    而不是把条件读成假值。
    """

    kind: str  # "reject" | "reweigh"
    reason: str
    condition: Node
    when: Node | None
    loc: Location | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Otherwise:
    """otherwise ok <expr>"""

    expr: Node
    loc: Location | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Program:
    inputs: list[InputDecl]
    assigns: list[Assign]
    rules: list[Rule]
    otherwise: Otherwise | None
