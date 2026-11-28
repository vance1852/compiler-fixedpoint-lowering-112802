"""计量 DSL 的词法与语法分析。

源码按行组织（一条声明/判定占一行），表达式可自由使用空白；支持 # 注释。
语法（EBNF 摘要）::

    program   = { input_decl | assign | rule | otherwise }
    input_decl= "input" NAME ":" NAME "in" INT ".." INT
    assign    = NAME ":=" expr
    rule      = "if" comparison ["when" comparison]
                ("reject" | "reweigh") STRING
    otherwise = "otherwise" "ok" expr
    expr      比较仅出现在判定位置；算术按优先级 */ 高于 +-
"""

from . import ast
from .diagnostics import Location, SourceError

_KEYWORDS = {"input", "in", "round", "ties_even", "if", "then", "when",
             "reject", "reweigh", "otherwise", "ok"}
_TWO_CHAR_OPS = {"..", ":=", "<=", ">=", "==", "!="}
_ONE_CHAR_OPS = set("+-*/():<>,.")


class _Tokenizer:
    def __init__(self, source: str):
        self.source = source
        self.tokens: list[tuple[str, object, Location]] = []
        self._scan()

    def _scan(self) -> None:
        text = self.source
        i, line, col = 0, 1, 1
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "#":  # 行注释
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch in " \t\r":
                i, col = i + 1, col + 1
                continue
            if ch == "\n":
                self.tokens.append(("NEWLINE", None, Location(line, col)))
                i, line, col = i + 1, line + 1, 1
                continue
            loc = Location(line, col)
            if ch.isdigit() or (ch == "-" and i + 1 < n and text[i + 1].isdigit()):
                j = i + 1 if ch == "-" else i
                while j < n and text[j].isdigit():
                    j += 1
                self.tokens.append(("INT", int(text[i:j]), loc))
                col += j - i
                i = j
                continue
            if ch.isalpha() or ch == "_":
                j = i
                while j < n and (text[j].isalnum() or text[j] == "_"):
                    j += 1
                word = text[i:j]
                kind = word if word in _KEYWORDS else "NAME"
                self.tokens.append((kind, word, loc))
                col += j - i
                i = j
                continue
            if ch == '"':
                j = i + 1
                while j < n and text[j] != '"':
                    if text[j] == "\n":
                        raise SourceError(f"{loc} 字符串字面量未闭合")
                    j += 1
                if j >= n:
                    raise SourceError(f"{loc} 字符串字面量未闭合")
                self.tokens.append(("STRING", text[i + 1:j], loc))
                col += (j + 1) - i
                i = j + 1
                continue
            two = text[i:i + 2]
            if two in _TWO_CHAR_OPS:
                self.tokens.append((two, two, loc))
                i, col = i + 2, col + 2
                continue
            if ch in _ONE_CHAR_OPS:
                self.tokens.append((ch, ch, loc))
                i, col = i + 1, col + 1
                continue
            raise SourceError(f"{loc} 无法识别的字符 {ch!r}")
        self.tokens.append(("EOF", None, Location(line, col)))


class _Parser:
    def __init__(self, source: str):
        self.tokens = _Tokenizer(source).tokens
        self.pos = 0

    # -- 基础工具 --------------------------------------------------------
    @property
    def cur(self):
        return self.tokens[self.pos]

    def advance(self):
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def expect(self, kind: str):
        if self.cur[0] != kind:
            raise SourceError(f"{self.cur[2]} 期望 {kind}，实际为 {self.cur[0]}")
        return self.advance()

    def accept(self, kind: str):
        if self.cur[0] == kind:
            return self.advance()
        return None

    def skip_newlines(self):
        while self.cur[0] == "NEWLINE":
            self.advance()

    # -- 顶层 ------------------------------------------------------------
    def parse_program(self) -> ast.Program:
        inputs: list[ast.InputDecl] = []
        assigns: list[ast.Assign] = []
        rules: list[ast.Rule] = []
        otherwise = None
        self.skip_newlines()
        while self.cur[0] != "EOF":
            kind = self.cur[0]
            if kind == "input":
                inputs.append(self._parse_input())
            elif kind == "if":
                rules.append(self._parse_rule())
            elif kind == "otherwise":
                otherwise = self._parse_otherwise()
            elif kind == "NAME":
                assigns.append(self._parse_assign())
            else:
                raise SourceError(f"{self.cur[2]} 期望 input/if/otherwise/赋值语句开头")
            self.skip_newlines()
        if otherwise is None:
            raise SourceError("程序必须以 otherwise ok <表达式> 给出正常结论")
        return ast.Program(inputs, assigns, rules, otherwise)

    def _parse_input(self) -> ast.InputDecl:
        loc = self.expect("input")[2]
        name = self.expect("NAME")[1]
        self.expect(":")
        unit = self.expect("NAME")[1]
        self.expect("in")
        low = self.expect("INT")[1]
        self.expect("..")
        high = self.expect("INT")[1]
        if low > high:
            raise SourceError(f"{loc} 输入 {name} 的区间下界 {low} 大于上界 {high}")
        return ast.InputDecl(name, unit, low, high, loc)

    def _parse_assign(self) -> ast.Assign:
        name_tok = self.expect("NAME")
        self.expect(":=")
        expr = self._parse_expr()
        return ast.Assign(name_tok[1], expr, name_tok[2])

    def _parse_rule(self) -> ast.Rule:
        loc = self.expect("if")[2]
        condition = self._parse_comparison()
        when = None
        if self.accept("when"):
            when = self._parse_comparison()
        self.expect("then")
        if self.cur[0] not in ("reject", "reweigh"):
            raise SourceError(f"{self.cur[2]} 期望 reject 或 reweigh")
        kind = self.advance()[0]
        reason = self.expect("STRING")[1]
        return ast.Rule(kind, reason, condition, when, loc)

    def _parse_otherwise(self) -> ast.Otherwise:
        loc = self.expect("otherwise")[2]
        self.expect("ok")
        expr = self._parse_expr()
        return ast.Otherwise(expr, loc)

    # -- 表达式 ----------------------------------------------------------
    def _parse_comparison(self) -> ast.Comparison:
        left = self._parse_expr()
        if self.cur[0] not in ("<", "<=", ">", ">=", "==", "!="):
            raise SourceError(f"{self.cur[2]} 判定位置需要比较表达式")
        op = self.advance()
        right = self._parse_expr()
        return ast.Comparison(op[0], left, right, loc=op[2])

    def _parse_expr(self) -> ast.Node:
        node = self._parse_term()
        while self.cur[0] in ("+", "-"):
            op = self.advance()
            right = self._parse_term()
            node = ast.BinOp(op[0], node, right, loc=op[2])
        return node

    def _parse_term(self) -> ast.Node:
        node = self._parse_factor()
        while self.cur[0] in ("*", "/"):
            op = self.advance()
            right = self._parse_factor()
            node = ast.BinOp(op[0], node, right, loc=op[2])
        return node

    def _parse_factor(self) -> ast.Node:
        kind, value, loc = self.cur
        if kind == "INT":
            self.advance()
            unit = None
            if self.cur[0] == "NAME" and self.cur[1] not in _KEYWORDS:
                unit = self.advance()[1]
            return ast.IntLit(value, unit, loc=loc)
        if kind == "NAME":
            self.advance()
            return ast.Var(value, loc=loc)
        if kind == "round":
            return self._parse_round()
        if kind == "(":
            self.advance()
            node = self._parse_expr()
            self.expect(")")
            return node
        if kind == "-":  # 允许负的字面量/括号表达式
            self.advance()
            inner = self._parse_factor()
            return ast.BinOp("-", ast.IntLit(0, None, loc=loc), inner, loc=loc)
        raise SourceError(f"{loc} 无法解析的表达式因子 {kind}")

    def _parse_round(self) -> ast.Node:
        loc = self.expect("round")[2]
        self.expect("(")
        inner = self._parse_expr()
        self.expect(",")
        unit = self.expect("NAME")[1]
        self.expect(",")
        mode = self.expect("ties_even")[1]
        self.expect(")")
        return ast.Round(inner, unit, loc=loc)


def parse(source: str) -> ast.Program:
    """源码文本 -> AST；源码不合法时抛 :class:`SourceError`。"""
    return _Parser(source).parse_program()
