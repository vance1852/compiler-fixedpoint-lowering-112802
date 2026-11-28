"""袋装净含量 DSL：定点编译、双目标执行与批量核对。

模块划分
--------
- ``units``      质量单位与量化单位换算（以最小刻度为整数底）
- ``parser``     计量 DSL 源码 -> AST
- ``semantics``  精确源口径求值（Fraction，ties_even 显式舍入）
- ``isa``        仓库约定的整数指令接口与两种目标能力
- ``compiler``   源表达式 -> 整数程序（含可达性/可表达性诊断）
- ``program``    编译目标归档（版本钉住，复算用当时的程序）
- ``batch``      设备执行、批量回传核对与拒收/复称溯源
- ``cli``        命令行入口
"""

__all__ = [
    "units",
    "parser",
    "semantics",
    "isa",
    "compiler",
    "program",
    "batch",
]
