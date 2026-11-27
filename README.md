# 包装净含量表达式的定点编译与批量执行

fixtures/program.txt 是一份源码样例，fixtures/inputs.json 是对应的合成业务输入。manifest.json 记录交接时的原始字节指纹。

## 对接约定

输入按已登记的整数刻度给出，g 和 dg 之间的比例见 units。源计算使用精确数，round 的参数指定量化单位，ties_even 对正负半点按最接近的偶格。if 顺序定义判定优先级，提前拒收不依赖不再需要的表达式结果。目标机器的寄存器均为有符号整数；add/sub/mul 超宽按低位回卷，trunc_div 向零截断，rem 由相同商余约定定义，branch 为比较后跳转。样本有设备实际返回的记录。

## 检查输入

使用 Python 3.11 或更新版本，仅需标准库。运行 `python3 -m unittest -v` 核验实际目录及资料。运行 `python3 fixture_tool.py inspect` 查看源文件行数和输入项，`python3 fixture_tool.py show` 可原样显示源码。--fixtures 参数接受另一份同结构的交接目录。数字、字符、缩进及换行均保留为交接时记录的内容。
