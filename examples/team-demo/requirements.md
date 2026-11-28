# 区间合并模块

实现 `intervals.py` 中的 `merge_intervals(intervals)`，只使用 Python 标准库，不进行 I/O。

- 输入整体必须是 list 或 tuple，每项必须是长度为 2 的 list 或 tuple。
- 两个端点必须都是整数，bool 不属于合法整数；不接受 float、字符串等隐式转换。
- 起点不能大于终点，非法输入抛出 ValueError。
- 允许负数、重复项、未排序项、零长度区间。
- 按连续数轴上的闭区间合并，仅相交或端点相同才合并。例如 `(0,0)` 和 `(1,1)` 必须分开；不得因为整数相邻而合并。
- 返回按起点排序的 list，每项必须为 tuple，不能修改输入。空输入返回 `[]`。
- 保留 tests/test_intervals.py，不修改测试来迁就实现。
