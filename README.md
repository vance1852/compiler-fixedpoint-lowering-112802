# 包装净含量表达式的定点编译与批量执行

计量组用一份 DSL 描述袋装产品的净含量换算与抽检判定，编译到两种秤旁整数指令
目标（`small` 16 位/3 寄存器、`large` 32 位/6 寄存器含 `rem`），并能从设备
实际执行轨迹追查某袋为何进入复称或拒收。

`fixtures/program.txt` 是源码样例，`fixtures/inputs.json` 是单位、目标能力、
合成样本与设备回传，`fixtures/manifest.json` 记录交接字节指纹。

## 为什么不能把除法搬到加法前面

源计算用精确数（`Fraction`），只有显式 `round(inner, unit, ties_even)` 才发生
量化。机器只有 `trunc_div`（向零截断），没有任何隐式舍入。编译器把每个 round
分解为 `inner = G*K + R`（G 为量化单位格宽）：

- K 由本就落在量化格上的粗刻度项构成，直接在量化单位刻度物化；
- R 是细刻度残余。**残余区间不含任何半格点时**才能折叠成常数（零运行时除法）；
  一旦含半格点（如 bias=±5 dg 落在 0.5 g），进位方向取决于 `K+q0` 的奇偶，
  必须运行时用 `trunc_div`/`rem` 合成 ties-to-even，负半点按偶格朝负方向进。

把除法提前、或把残余半格点当成普通就近舍入，平常称量无差异，到计量表规定的
舍入点就会误判（P6：495.5 g 必须进到偶格 496 g，而不是截成 495 g）。

## 关键纪律

- **量程/精度外不冒充有效读数**：声明量程守卫在任何计算之前发射，越界袋以
  `out_of_range` 结束并改办公室，拿不到形式正确的整数结论。
- **有风险计算前先区分**：每条会回卷的 `add/sub/mul` 发射前都用区间分析证明
  结果必在位宽内；证明不了的输入段由守卫导向 `return office`。目标能力不足
  （常数装不下、寄存器不够、源算式不可表达）时整体回退办公室，并给
  `inexpressible` 诊断，绝不发出会失真的程序。走不到的路径只给 `unreachable`
  提示，继续编译。
- **同一读数身份**：变量在任意位置都指向同一次输入读数；不做跨表达式寄存器
  缓存，避免别名自乘。
- **双目标同结果同拒收原因**：能在秤旁完成的计算不让每袋回办公室；能力不足
  的目标改办公室后，仍用同一读值、同一套源规则解释。
- **版本钉住**：每次发布把源码、单位表、目标能力快照、整数程序一起内容寻址
  归档。已解释的一袋按当时的编译目标复算，新版算式不会被当成旧机程序。
- **批量隔离与对账**：两袋的量程状态、精度回执、复称理由各归其自身。设备回传
  若引用未知版本/袋号，或与按当时目标的整数重放不符，该袋按“待核对”处理，
  其余记录继续。

## DSL 摘要

```
input gross : g in 0..32000          # 质量单位、输入精度、合法刻度区间
input bias : dg in -5..5
net := round(gross - tare + bias, g, ties_even)   # 显式舍入
if gross < tare then reject "negative"
if net < 495 g when tare > 0 g then reweigh "under"  # when 不满足则停用该判定
otherwise ok net
```

## 命令行

仅需 Python 3.11+ 标准库。

```bash
python3 -m unittest -v                       # 全部测试（含字节指纹核验）
python3 -m metrology.cli check               # 复核源码与资料适用范围
python3 -m metrology.cli compile --target large --emit prog.txt
python3 -m metrology.cli compile --target small
python3 -m metrology.cli programs            # 列出已发布版本
python3 -m metrology.cli batch --target large --version <ver>
python3 -m metrology.cli receive --target large --version <ver>   # 回传对账
python3 -m metrology.cli explain --bag P6 --target large --version <ver>
python3 -m metrology.cli trace --version <ver>
```

`--fixtures`/`--spec` 可指向另一份同结构交接目录；`--store` 指定程序归档目录。

## 模块划分

| 模块 | 职责 |
| --- | --- |
| `units` | 单位表与整数刻度换算 |
| `parser`/`ast` | DSL 词法语法与抽象语法树 |
| `semantics` | Fraction 精确源口径、负数 ties_even、when 停用 |
| `interval` | 底刻度仿射/区间分析、分支收窄、舍入分解 |
| `isa` | 整数指令接口、目标能力、定宽回卷模拟器 |
| `emitter`/`compiler` | 寄存器分配、守卫、ties_even 合成、诊断与回退 |
| `program` | 内容寻址的发布归档 |
| `batch` | 量程把关、设备执行、回传对账、单袋溯源 |
| `targets` | 从资料构造目标能力 |
