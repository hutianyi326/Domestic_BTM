# 绿电直连 — 数据源样例

4 个标准文件示例, 给用户参考"如何上传自己的数据"。

| 文件 | 用途 | 关键列 | 行数 |
|---|---|---|---|
| `sample_pv_8760.csv` | PV 出力曲线 | `datetime`, `pv_capacity_factor` (0-1) | 8760 |
| `sample_wind_8760.csv` | 风电出力曲线 | `datetime`, `wind_capacity_factor` (0-1) | 8760 |
| `sample_中长期价格_12x24.xlsx` | 中长期价格矩阵 | 行=月, 列=小时 | 12×24 |
| `sample_现货逐时价_8760.xlsx` | 现货逐时价 | `datetime`, `spot_price_rmb_per_kwh` | 8760 |
| `standard_input_template.csv` | 一站式标准输入模板 | `datetime`, `load_kw`, `wind_cf`, `pv_cf`, `grid_price`, `spot_price`, `green_price`, `transformer_kva` | 8760 |
| `standard_input_example.csv` | 一站式标准输入样例 (河北沧州) | 同模板 | 8760 |

## 规范

- **datetime 列格式**: `YYYY-MM-DD HH:MM:SS`, 从 1 月 1 日 0 时起 8760 行连续小时
- **PV/Wind 容量因子**: 0-1 之间, 表示该小时实际出力占装机容量比例。8760h 总和 ≈ 等效利用小时
- **价格单位**: 元/kWh
- **中长期矩阵**: 第一行可为 "月\小时" 列头, 数据 12 行 × 24 列, 索引 1-12 月 × 0-23 时
