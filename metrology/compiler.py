"""AST -> 整数程序的编译器与诊断收集。

刻度模型（关键纪律）
====================
* 每个输入读数是其声明单位上的整数；质量表达式在某个具体单位的整数刻度上
  物化，寄存器里放的就是该单位的格数，永不出现浮点。
* 源算式的精确值以最小刻度 Fraction 参考；编译期用底刻度仿射式做区间证明，
  再把系数换算回物化单位的整数格。
* 只有显式 ``round(inner, U, ties_even)`` 改变刻度。它被分解为
  ``inner = G*K + R``（G=U 的底刻度格宽）：K 由本就落在 U 格上的项构成，
  在 U 刻度物化；R 是细刻度残余。残余在适用域上舍入结果恒定时折叠为常数，
  零运行时除法；否则才合成 ties_even 整数序列。
* 每条会回卷的机器指令发射前都用区间证明结果必在位宽内；证明不了的输入段
  在任何有风险计算之前由守卫导向 ``return office``。
* 目标实际走不到的路径只产生 ``unreachable`` 提示，继续编译。
"""

from dataclasses import dataclass, field

from . import ast
from .diagnostics import Diagnostic, SourceError
from .emitter import (CompileAbort, Emitter, Inexpressible, RegExpr,
                      RegisterPressure)
from .interval import Affine, Analyzer, Interval
from .isa import Target
from .semantics import Checker
from .units import UnitTable


@dataclass
class CompileResult:
    target: str
    version: str
    program: object
    diagnostics: list = field(default_factory=list)
    safe_domain: dict = field(default_factory=dict)
    declared_domain: dict = field(default_factory=dict)
    escalated: bool = False

    def report(self) -> str:
        lines = [f"编译目标 {self.target}（版本 {self.version}）"]
        if not self.diagnostics:
            lines.append("无诊断：声明输入域全部可在本机忠实执行")
        for diag in self.diagnostics:
            lines.append("  " + diag.format())
        return "\n".join(lines)


class Compiler:
    def __init__(self, program_ast: ast.Program, units: UnitTable,
                 target: Target, version: str):
        self.ast = program_ast
        self.units = units
        self.target = target
        self.version = version
        self.analyzer = Analyzer(program_ast, units)
        Checker(program_ast, units).check()
        self.declared = dict(self.analyzer.declared)
        self.diags: list[Diagnostic] = []
        self.emitter = Emitter(
            target, scale_unit=_finest_unit(units),
            input_units={d.name: d.unit for d in program_ast.inputs},
            version=version)
        # 当前机器代码所覆盖的输入域（输入原生刻度）
        self.domain: dict[str, Interval] = dict(self.declared)

    # ============================== 主入口 ==================================
    def compile(self) -> CompileResult:
        # 1) 声明量程守卫最先：量程/精度外样本在任何计算前就被区分
        self._emit_declared_guards()
        # 2) 位宽安全域：证明不了无回卷的输入段在风险计算前改送办公室
        safe = self._prove_safe_domain()
        office_label = self.emitter.new_label("office")
        domain_escalated = safe != self.declared
        if domain_escalated:
            self._emit_domain_guards(safe, office_label)
            self.domain = safe
            self.diags.append(Diagnostic(
                "escalated",
                f"目标 {self.target.name} 无法保证全声明域无回卷，"
                "超出安全域的袋在风险计算前改送办公室",
                input_ranges=_domain_ranges(safe)))
        # 3) 判定主体。安全域内仍无法表达（常数/寄存器/算式）时，
        #    整体回退为全量办公室，不发出任何会失真的整数指令。
        snapshot = (list(self.emitter.instructions),
                    dict(self.emitter.labels), self.emitter._label_seq)
        full_office = False
        try:
            self._compile_body()
        except CompileAbort as exc:
            # 恢复到主体编译前，只保留前置守卫，再无条件升级办公室
            self.emitter.instructions, self.emitter.labels, \
                self.emitter._label_seq = snapshot
            self.emitter.free_regs = list(range(self.target.registers))
            self.emitter.emit("jump", [office_label])
            self.diags.append(Diagnostic(
                "inexpressible",
                f"目标 {self.target.name} 无法忠实表达该程序（{exc}），"
                "全部袋改送办公室按源口径解释",
                input_ranges=_domain_ranges(self.declared)))
            safe = {}  # 空安全域：本机不承担任何袋的计算
            full_office = True
        self.emitter.place(office_label)
        self.emitter.emit("return", ["office", "manual-review"])
        return CompileResult(
            target=self.target.name, version=self.version,
            program=self.emitter.finish(), diagnostics=list(self.diags),
            safe_domain=dict(safe), declared_domain=dict(self.declared),
            escalated=domain_escalated or full_office)

    # ========================== 安全域（位宽证明） ===========================
    def _prove_safe_domain(self) -> dict[str, Interval]:
        """逐表达式在其物化单位刻度上验证区间，收紧出无回卷安全盒。"""
        domain = dict(self.declared)
        for assign in self.ast.assigns:
            domain = self._safe_for_expr(assign.expr, domain)
        for rule in self.ast.rules:
            domain = self._safe_for_comparison(rule.condition, domain)
            if rule.when is not None:
                domain = self._safe_for_comparison(rule.when, domain)
        domain = self._safe_for_expr(self.ast.otherwise.expr, domain)
        return domain

    def _safe_for_comparison(self, node: ast.Comparison, domain):
        domain = self._safe_for_expr(node.left, domain)
        return self._safe_for_expr(node.right, domain)

    def _safe_for_expr(self, node: ast.Node, domain) -> dict[str, Interval]:
        # 能确定机器区间且越界才收紧；无法静态确定（None）时不裁剪，
        # 交由代码生成阶段的逐运算证明与办公室回退兜底，避免误收窄。
        try:
            box = self._machine_bounds(node, domain)
        except SourceError:
            return domain
        if box is None or self._box_fits(box):
            return domain
        refined = dict(domain)
        for name in list(refined):
            refined[name] = self._shrink_var(node, name, refined)
        return refined

    def _shrink_var(self, node: ast.Node, name: str,
                    domain: dict[str, Interval]) -> Interval:
        span = domain[name]

        def safe(interval: Interval) -> bool:
            trial = dict(domain)
            trial[name] = interval
            box = self._machine_bounds(node, trial)
            return box is not None and self._box_fits(box)

        if safe(span):
            return span
        if not safe(Interval(span.low, span.low)):
            return span  # 连声明下界点都不安全，放弃裁剪，整体由外层升级
        lo, hi, best = span.low, span.high, span.low
        while lo <= hi:
            mid = (lo + hi) // 2
            if safe(Interval(span.low, mid)):
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        return Interval(span.low, best)

    def _box_fits(self, box: Interval) -> bool:
        return self.target.in_range(box.low) and self.target.in_range(box.high)

    def _machine_bounds(self, node: ast.Node,
                        domain: dict[str, Interval]) -> Interval | None:
        """表达式在其物化单位刻度上的整数闭区间；无法静态确定返回 None。"""
        if isinstance(node, ast.Comparison):
            return None
        unit = self._material_unit(node)
        aff = self.analyzer.affine(node, domain)
        if not aff.linear:
            return None
        if unit is None:
            return aff.bounds(domain)  # 无量纲：底刻度即数值
        grid = self.units.weight(unit)
        scaled = self._affine_to_unit(aff, grid)
        if scaled is None:
            return None
        unit_domain = self._domain_in_unit(unit, domain)
        return scaled.bounds(unit_domain)

    def _material_unit(self, node: ast.Node) -> str | None:
        """表达式物化时使用的单位（量纲名）。"""
        if isinstance(node, ast.IntLit):
            return node.unit
        if isinstance(node, ast.Var):
            if node.name in self.analyzer.declared:
                return self.analyzer.var_unit[node.name]
            assign = next(a for a in self.ast.assigns if a.name == node.name)
            return self._material_unit(assign.expr)
        if isinstance(node, ast.BinOp):
            if node.op in ("+", "-"):
                return self._material_unit(node.left)
            if node.op == "*":
                return self._material_unit(node.left) or self._material_unit(node.right)
            return None
        if isinstance(node, ast.Round):
            return node.unit
        return None

    @staticmethod
    def _affine_to_unit(aff: Affine, grid: int) -> Affine | None:
        """底刻度仿射式 -> unit 刻度仿射式；需要非整除系数时返回 None。"""
        if not aff.linear:
            return None
        if any(c % grid for c in aff.coefs.values()) or aff.const % grid:
            return None
        return Affine({n: c // grid for n, c in aff.coefs.items() if c // grid},
                      aff.const // grid)

    def _domain_in_unit(self, unit: str,
                        domain: dict[str, Interval]) -> dict[str, Interval]:
        grid = self.units.weight(unit)
        out = {}
        for name, box in domain.items():
            w = self.units.weight(self.analyzer.var_unit[name])
            if w % grid != 0:
                return domain  # 无法整数换算，保守回退
            factor = w // grid
            out[name] = Interval(box.low * factor, box.high * factor)
        return out

    # ============================== 守卫 ====================================
    def _emit_declared_guards(self) -> None:
        e = self.emitter
        for decl in self.ast.inputs:
            line = decl.loc.line if decl.loc else None
            reg = e.load_input(decl.name, line, pinned=False)
            if decl.low > self.target.int_min and self.target.in_range(decl.low):
                low = e.const(decl.low)
                ok = e.new_label(f"{decl.name}_lo_ok")
                e.emit("branch", [">=", reg, low, ok], line)
                e.emit("return", ["out_of_range", f"{decl.name}<{decl.low}"], line)
                e.place(ok)
                e.release(low)
            if decl.high < self.target.int_max and self.target.in_range(decl.high + 1):
                high = e.const(decl.high + 1)
                ok = e.new_label(f"{decl.name}_hi_ok")
                e.emit("branch", ["<", reg, high, ok], line)
                e.emit("return", ["out_of_range", f"{decl.name}>{decl.high}"], line)
                e.place(ok)
                e.release(high)
            e.release(reg)

    def _emit_domain_guards(self, safe: dict[str, Interval],
                            office_label: str) -> None:
        e = self.emitter
        reason = "计算超位宽，改送办公室"
        for name, box in safe.items():
            declared = self.declared[name]
            # 安全盒空或边界常数装不进目标：该输入在本机整体无法表达，
            # 直接在任何风险计算前升级办公室
            if not self._guard_constants_fit(box, declared):
                e.emit("jump", [office_label])
                self.diags.append(Diagnostic(
                    "inexpressible",
                    f"输入 {name} 的安全边界常数超出 {self.target.bits} 位范围，"
                    "该输入在本机无法表达，整段改送办公室",
                    input_ranges=_domain_ranges({name: declared})))
                continue
            reg = e.load_input(name, pinned=False)
            if box.low > declared.low:
                low = e.const(box.low)
                below = e.new_label(f"{name}_below")
                e.emit("branch", ["<", reg, low, below])
                e.emit("return", ["office", reason])
                e.place(below)
                e.release(low)
            if box.high < declared.high:
                high = e.const(box.high + 1)
                above = e.new_label(f"{name}_above")
                e.emit("branch", [">=", reg, high, above])
                e.emit("return", ["office", reason])
                e.place(above)
                e.release(high)
            e.release(reg)

    def _guard_constants_fit(self, box: Interval,
                             declared: Interval) -> bool:
        t = self.target
        if box.low > declared.low and not t.in_range(box.low):
            return False
        if box.high < declared.high and not t.in_range(box.high + 1):
            return False
        return True

    # ============================== 主体 ====================================
    def _compile_body(self) -> None:
        for rule in self.ast.rules:
            self._compile_rule(rule)
        result = self._compile_expr(self.ast.otherwise.expr)
        line = self.ast.otherwise.loc.line if self.ast.otherwise.loc else None
        self.emitter.emit("return", ["ok", result.reg], line)

    def _compile_rule(self, rule: ast.Rule) -> None:
        e = self.emitter
        line = rule.loc.line if rule.loc else None
        skip = e.new_label(f"rule_{rule.reason}")
        if rule.when is not None:
            self._emit_branch(rule.when, skip, expect=False, line=line)
            if self.analyzer.narrow(rule.when, self.domain) is None:
                self.diags.append(Diagnostic(
                    "unreachable",
                    f"规则 {rule.reason} 的适用条件在声明域内永不满足，规则停用",
                    rule.loc, _domain_ranges(self.domain)))
        if self.analyzer.narrow(rule.condition, self.domain) is None:
            self.diags.append(Diagnostic(
                "unreachable",
                f"规则 {rule.reason} 的拒收条件在适用域内永不成立",
                rule.loc, _domain_ranges(self.domain)))
        self._emit_branch(rule.condition, skip, expect=False, line=line)
        e.emit("return", [rule.kind, rule.reason], line)
        e.place(skip)

    # ============================== 比较 ====================================
    def _emit_branch(self, comp: ast.Comparison, label: str,
                     expect: bool, line: int | None) -> None:
        e = self.emitter
        left = self._compile_expr(comp.left)
        right = self._compile_expr(comp.right)
        a, b = self._align(left, right)
        op = _negate_op(comp.op) if not expect else comp.op
        e.emit("branch", [op, a.reg, b.reg, label], line)
        # 分支后比较值不再需要：回收对齐产生的临时值与两侧原始寄存器
        if a.reg != left.reg:
            e.release(a.reg)
        if b.reg != right.reg:
            e.release(b.reg)
        e.release(left.reg)
        e.release(right.reg)

    def _align(self, a: RegExpr, b: RegExpr) -> tuple[RegExpr, RegExpr]:
        if a.unit == b.unit:
            return a, b
        # 把单位更细的一侧换算到较粗侧；换算必须是整数可表达的
        wa = self.units.weight(a.unit) if a.unit else 1
        wb = self.units.weight(b.unit) if b.unit else 1
        if wa == wb:
            return a, b
        if wa < wb:  # a 细 -> b 粗
            return self._convert_coarser(a, b.unit, wb // wa), b
        return a, self._convert_coarser(b, a.unit, wa // wb)

    def _convert_coarser(self, side: RegExpr, unit: str,
                         factor: int) -> RegExpr:
        if factor == 1:
            return side
        if side.affine.is_constant():
            value = side.affine.const // factor
            reg = self.emitter.const(value)
            return RegExpr(reg, unit, Affine.constant(value), side.line)
        if "trunc_div" not in self.target.ops:
            raise Inexpressible("目标缺少 trunc_div，无法做单位换算")
        cst = self.emitter.const(factor)
        rd = self.emitter.alloc()
        self.emitter.emit("trunc_div", [rd, side.reg, cst], side.line)
        self.emitter.release(cst)
        grid = self.units.weight(unit)
        aff = self._affine_to_unit(side.affine, grid) or Affine({}, 0, linear=False)
        return RegExpr(rd, unit, aff, side.line)

    # ============================ 表达式编译 ================================
    def _compile_expr(self, node: ast.Node) -> RegExpr:
        if isinstance(node, ast.IntLit):
            return self._gen_literal(node)
        if isinstance(node, ast.Var):
            return self._gen_var(node)
        if isinstance(node, ast.BinOp):
            return self._gen_binop(node)
        if isinstance(node, ast.Round):
            return self._gen_round(node)
        raise SourceError(f"{node.loc} 无法编译的表达式 {type(node).__name__}")

    def _gen_literal(self, node: ast.IntLit) -> RegExpr:
        line = node.loc.line if node.loc else None
        if node.unit is None:
            reg = self.emitter.const(node.value, line)
            return RegExpr(reg, None, Affine.constant(node.value), line)
        # 质量字面量在其标注单位刻度上就是整数值
        reg = self.emitter.const(node.value, line)
        base = node.value * self.units.weight(node.unit)
        return RegExpr(reg, node.unit, Affine.constant(base), line)

    def _gen_var(self, node: ast.Var) -> RegExpr:
        line = node.loc.line if node.loc else None
        if node.name in self.analyzer.declared:
            reg = self.emitter.load_input(node.name, line)
            weight = self.units.weight(self.analyzer.var_unit[node.name])
            aff = (Affine.variable(node.name) if weight == 1
                   else Affine({node.name: weight}, 0))
            return RegExpr(reg, self.analyzer.var_unit[node.name], aff, line)
        assign = next(a for a in self.ast.assigns if a.name == node.name)
        return self._compile_expr(assign.expr)

    def _gen_binop(self, node: ast.BinOp) -> RegExpr:
        line = node.loc.line if node.loc else None
        e = self.emitter
        left = self._compile_expr(node.left)
        right = self._compile_expr(node.right)
        if node.op in ("+", "-"):
            a, b = self._align(left, right)
            self._assert_fit_unit(node, a.unit)
            rd = e.alloc()
            e.emit("add" if node.op == "+" else "sub", [rd, a.reg, b.reg], line)
            self._dispose(a, left)
            self._dispose(b, right)
            return RegExpr(rd, a.unit,
                           self.analyzer.affine(node, self.domain), line)
        if node.op == "*":
            if left.unit is not None and right.unit is not None:
                raise Inexpressible("质量乘质量没有物理意义，无法表达")
            self._assert_fit_unit(node, left.unit or right.unit)
            rd = e.alloc()
            e.emit("mul", [rd, left.reg, right.reg], line)
            unit = left.unit or right.unit
            self._dispose(left, left)
            self._dispose(right, right)
            return RegExpr(rd, unit,
                           self.analyzer.affine(node, self.domain), line)
        # 除法：只支持“质量 / 无量纲常数”且整除可表达，其余诊断升级
        if left.unit is not None and right.unit is not None:
            raise Inexpressible("质量/质量的分数商超出整数指令表达能力")
        if left.unit is None and right.unit is not None:
            raise Inexpressible("不能用质量去除无量纲值")
        raise Inexpressible("源除法不是常数整除形式，无法在整数机上忠实表达")

    def _gen_round(self, node: ast.Round) -> RegExpr:
        """显式 ties_even 舍入，见模块刻度模型说明。"""
        line = node.loc.line if node.loc else None
        grid = self.units.weight(node.unit)
        inner_aff = self.analyzer.affine(node.inner, self.domain)
        if not inner_aff.linear:
            raise Inexpressible("round 内部含非线性表达式，无法静态分解")
        _, residual = Analyzer.round_decomposition(inner_aff, grid)
        rem_bounds = residual.bounds(self.domain)
        rounded = Analyzer._round_residual(rem_bounds, grid)

        # K 在量化单位 U 刻度上物化（只含 grid 整除项）
        k_in_u = Affine(
            {n: c // grid for n, c in inner_aff.coefs.items() if c % grid == 0},
            inner_aff.const // grid)
        k_reg = self._materialize_unit_affine(k_in_u, node.unit, line)

        if rounded is not None:
            rounded_in_u = rounded // grid
            if rounded_in_u == 0:
                return RegExpr(k_reg, node.unit,
                               self.analyzer.affine(node, self.domain), line)
            addend = self.emitter.const(rounded_in_u, line)
            rd = self.emitter.alloc()
            self._assert_fit_unit(node, node.unit)
            self.emitter.emit("add", [rd, k_reg, addend], line)
            self.emitter.release(addend)
            self.emitter.release(k_reg)
            return RegExpr(rd, node.unit,
                           self.analyzer.affine(node, self.domain), line)

        # 残余不恒定：物化 R（底刻度）后合成 ties_even，输出 U 刻度。
        # 合成器内部已释放 r_reg，并把结果就地留在 k_reg（不释放）。
        r_reg = self._materialize_base_affine(residual, line)
        out = self._synthesize_ties_even(k_reg, r_reg, grid, line)
        return RegExpr(out, node.unit,
                       self.analyzer.affine(node, self.domain), line)

    def _materialize_unit_affine(self, aff_in_unit: Affine, unit: str,
                                 line: int | None) -> int:
        """物化一个已在 ``unit`` 刻度上的仿射式（系数为该单位的整数格数）。

        寄存器纪律（小目标只有 3 个寄存器）：首项就地缩放，峰值仅 2；
        后续每步“系数常数 + 新输入 + 累加结果”峰值 3。
        """
        if not aff_in_unit.linear:
            raise Inexpressible("非线性中间值无法在整数机上表达")
        e = self.emitter
        items = list(aff_in_unit.coefs.items())
        acc: int | None = None
        if items:
            first_name, first_coef = items[0]
            first_reg = e.load_input(first_name, line)
            acc = self._scale_var_inplace(first_reg, first_name, unit,
                                          first_coef, line)
            for name, coef in items[1:]:
                var_reg = e.load_input(name, line)
                factor = self._var_factor(name, unit, coef)
                # 用加/减就地累加，峰值仅 2 个寄存器（acc 与输入）；
                # |factor|≠1 时先就地缩放输入再累加，峰值 3。
                if factor == 1:
                    self._accum_inplace(acc, var_reg, "add", line)
                    e.release(var_reg)
                elif factor == -1:
                    self._accum_inplace(acc, var_reg, "sub", line)
                    e.release(var_reg)
                else:
                    term = self._scale_var_inplace(var_reg, name, unit,
                                                   coef, line)
                    op = "add" if factor > 0 else "sub"
                    self._accum_inplace(acc, term, op, line)
                    e.release(term)
        if aff_in_unit.const:
            cst = e.const(aff_in_unit.const, line)
            if acc is None:
                acc = cst
            else:
                new_acc = e.alloc()
                e.emit("add", [new_acc, acc, cst], line)
                e.release(cst)
                e.release(acc)
                acc = new_acc
        if acc is None:
            acc = e.const(0, line)
        box = aff_in_unit.bounds(self._domain_in_unit(unit, self.domain))
        if not self._box_fits(box):
            raise Inexpressible(
                f"中间值区间 [{box.low}, {box.high}]（{unit}）超出 "
                f"{self.target.bits} 位有符号范围")
        return acc

    def _scale_var_inplace(self, var_reg: int, name: str, unit: str,
                           coef: int, line: int | None) -> int:
        """就地把输入寄存器缩放为 coef 项；系数为 1 时原样返回。"""
        e = self.emitter
        factor = self._var_factor(name, unit, coef)
        if factor == 1:
            return var_reg
        cst = e.const(factor, line)
        rd = e.alloc()
        e.emit("mul", [rd, var_reg, cst], line)
        e.release(cst)
        e.release(var_reg)
        return rd

    def _var_factor(self, name: str, unit: str, coef: int) -> int:
        var_weight = self.units.weight(self.analyzer.var_unit[name])
        target_weight = self.units.weight(unit)
        if var_weight == target_weight:
            return coef
        if var_weight % target_weight == 0:
            return coef * (var_weight // target_weight)
        raise Inexpressible(f"输入 {name} 无法整数换算到 {unit} 刻度")

    def _accum_inplace(self, acc: int, other: int, op: str,
                       line: int | None) -> None:
        """acc = acc OP other，结果写回 acc，不额外占用寄存器。"""
        self.emitter.emit(op, [acc, acc, other], line)

    def _materialize_base_affine(self, aff: Affine, line: int | None) -> int:
        """物化底刻度仿射式（用于残余 R）。"""
        e = self.emitter
        items = list(aff.coefs.items())
        acc: int | None = None
        if items:
            first_name, first_coef = items[0]
            first_reg = e.load_input(first_name, line)
            weight = self.units.weight(self.analyzer.var_unit[first_name])
            factor = first_coef if (weight == 1 or first_coef % weight) else first_coef // weight
            acc = self._scale_inplace_base(first_reg, first_coef, line)
            for name, coef in items[1:]:
                var_reg = e.load_input(name, line)
                cst = e.const(coef, line)
                term = e.alloc()
                e.emit("mul", [term, var_reg, cst], line)
                e.release(cst)
                new_acc = e.alloc()
                e.emit("add", [new_acc, acc, term], line)
                e.release(term)
                e.release(var_reg)
                e.release(acc)
                acc = new_acc
        if aff.const:
            cst = e.const(aff.const, line)
            acc = cst if acc is None else self._add_const(acc, cst, line)
        if acc is None:
            acc = e.const(0, line)
        box = aff.bounds(self.domain)
        if not self._box_fits(box):
            raise Inexpressible(
                f"残余区间 [{box.low}, {box.high}] 超出 {self.target.bits} 位范围")
        return acc

    def _scale_inplace_base(self, var_reg: int, coef: int,
                            line: int | None) -> int:
        if coef == 1:
            return var_reg
        e = self.emitter
        cst = e.const(coef, line)
        rd = e.alloc()
        e.emit("mul", [rd, var_reg, cst], line)
        e.release(cst)
        e.release(var_reg)
        return rd

    def _add_const(self, acc: int, cst: int, line: int | None) -> int:
        e = self.emitter
        new_acc = e.alloc()
        e.emit("add", [new_acc, acc, cst], line)
        e.release(cst)
        e.release(acc)
        return new_acc

    # ===================== ties_even 运行时合成 =============================
    def _synthesize_ties_even(self, k_reg: int, r_reg: int,
                              grid: int, line: int | None) -> int:
        """合成 round_even((grid*K+R)/grid)，K/结果在量化单位刻度，R 在底刻度。

        寄存器纪律（峰值 4：base、R、余数、一个常数/比较临时）：
        base 就地占用 k_reg；余数只算一次，先据 R 记符号再取绝对值。
        """
        e, t = self.emitter, self.target
        g = e.const(grid)
        q0 = e.alloc()
        e.emit("trunc_div", [q0, r_reg, g], line)
        e.emit("add", [k_reg, k_reg, q0], line)  # base = K + q0
        e.release(q0)

        # rem = R - trunc(R/grid)*grid，只算一次
        if "rem" in t.ops:
            rem = e.alloc()
            e.emit("rem", [rem, r_reg, g], line)
        else:
            q0 = e.alloc()
            e.emit("trunc_div", [q0, r_reg, g], line)
            qg = e.alloc()
            e.emit("mul", [qg, q0, g], line)
            rem = e.alloc()
            e.emit("sub", [rem, r_reg, qg], line)
            e.release(q0)
            e.release(qg)
        e.release(g)

        # sign：rem>=0 用 +1 否则 -1，存入独立寄存器（rem 还要取绝对值）
        sign = e.alloc()
        zero = e.const(0)
        neg, sdone = e.new_label("r_neg"), e.new_label("r_sign_done")
        e.emit("branch", ["<", rem, zero, neg], line)
        one = e.const(1)
        e.emit("add", [sign, zero, one], line)
        e.release(one)
        e.emit("jump", [sdone], line)
        e.place(neg)
        minus_one = e.const(-1)
        e.emit("add", [sign, zero, minus_one], line)
        e.release(minus_one)
        e.place(sdone)
        e.release(zero)

        # rem 就地取绝对值
        zero2 = e.const(0)
        adone = e.new_label("abs_done")
        e.emit("branch", [">=", rem, zero2, adone], line)
        e.emit("sub", [rem, zero2, rem], line)
        e.place(adone)
        e.release(zero2)

        # twice = 2*|rem|，就地存入 rem
        two = e.const(2)
        e.emit("mul", [rem, rem, two], line)
        e.release(two)
        twice = rem

        g = e.const(grid)
        half, gt, finish = (e.new_label("on_half"), e.new_label("gt_half"),
                            e.new_label("round_finish"))
        e.emit("branch", ["==", twice, g, half], line)
        e.emit("branch", [">", twice, g, gt], line)
        e.emit("jump", [finish], line)

        e.place(gt)
        e.emit("add", [k_reg, k_reg, sign], line)
        e.emit("jump", [finish], line)

        e.place(half)
        # 进入半点判定后 twice 与 g 都不再需要，先释放腾出寄存器
        e.release(twice)
        e.release(g)
        parity = self._emit_parity(k_reg, line)
        zero_p = e.const(0)
        odd = e.new_label("half_odd")
        e.emit("branch", ["!=", parity, zero_p, odd], line)
        e.release(zero_p)
        e.emit("jump", [finish], line)
        e.place(odd)
        e.emit("add", [k_reg, k_reg, sign], line)
        e.emit("jump", [finish], line)

        e.place(finish)
        e.release(parity)
        e.release(sign)
        e.release(r_reg)
        return k_reg

    def _emit_parity(self, reg: int, line: int | None) -> int:
        e, t = self.emitter, self.target
        two = e.const(2)
        if "rem" in t.ops:
            parity = e.alloc()
            e.emit("rem", [parity, reg, two], line)
            e.release(two)
            return parity
        quotient = e.alloc()
        e.emit("trunc_div", [quotient, reg, two], line)
        back = e.alloc()
        e.emit("mul", [back, quotient, two], line)
        parity = e.alloc()
        e.emit("sub", [parity, reg, back], line)
        e.release(quotient)
        e.release(back)
        e.release(two)
        return parity

    # ============================== 小工具 ==================================
    def _assert_fit_unit(self, node: ast.Node, unit: str | None) -> None:
        box = self._machine_bounds(node, self.domain)
        if box is None:
            raise Inexpressible(f"{node.loc} 无法静态确定运算区间，不能保证不回卷")
        if not self._box_fits(box):
            raise Inexpressible(
                f"{node.loc} 运算区间 [{box.low}, {box.high}]"
                f"（{unit or '无量纲'}）超出 {self.target.bits} 位有符号范围")

    def _dispose(self, aligned: RegExpr, original: RegExpr) -> None:
        """释放比较/对齐后的寄存器；对齐产生的新寄存器与原寄存器都要回收。"""
        e = self.emitter
        if aligned.reg != original.reg:
            e.release(aligned.reg)
        e.release(original.reg)


def _negate_op(op: str) -> str:
    return {"<": ">=", "<=": ">", ">": "<=", ">=": "<",
            "==": "!=", "!=": "=="}[op]


def _finest_unit(units: UnitTable) -> str:
    return min(units.weights, key=lambda n: units.weights[n])


def _domain_ranges(domain: dict[str, Interval]) -> dict:
    return {name: [box.low, box.high] for name, box in domain.items()}


def compile_program(program_ast: ast.Program, units: UnitTable,
                    target: Target, version: str) -> CompileResult:
    try:
        return Compiler(program_ast, units, target, version).compile()
    except RegisterPressure as exc:
        raise Inexpressible(str(exc)) from exc
