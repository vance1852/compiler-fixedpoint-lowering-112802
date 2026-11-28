"""从交接资料构造目标能力。

资料 ``targets`` 列出每种秤旁程序可用的运算与寄存器；结构化控制流所需的
``jump`` 是指令接口的控制流原语（不增加运算能力），在载入时补入。
原始资料仍按 manifest 字节指纹核验，这里只做能力视图的扩展。
"""

from .isa import Target

_CONTROL_OPS = ("jump",)


def load_targets(targets_mapping: dict) -> dict[str, Target]:
    result = {}
    for name, data in targets_mapping.items():
        ops = set(data["ops"]) | set(_CONTROL_OPS)
        extended = dict(data)
        extended["ops"] = sorted(ops)
        result[name] = Target.from_mapping(name, extended)
    return result
