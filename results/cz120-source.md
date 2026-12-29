# Micron CZ120 实测数据与数字化方法

[参考数据 CSV](cz120-reference.csv) · [提取与核验脚本](../tests/p1_extract.py)

数据取自 Guilherme Paulino、Giovanna Lazzari Miotto、Thomas Owen James 的 CERN openlab 2024 报告 [CXL Memory Management for the CMS L1 Scouting System and Beyond](https://doi.org/10.5281/zenodo.14629426)，2025 年 1 月 10 日存档。原作使用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。本项目选取表格读数和图中可辨识的点，换算单位并添加分组与不确定性标记，未获得原始仪器日志。以下均按 PDF 实际页码定位。

[第 7 页](https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf#page=7)给出的平台为两颗 48 核 AMD EPYC 9454、两张各 256 GB 的 Micron CZ120 Type-3 扩展卡，DDR4 介质，PCIe 5.0 ×8，每个 Socket 近端各有一张。图 4 明确测量一张卡。其他实验按图表披露的模式分别保留，未假定其具有相同的线程绑定和负载。

| 原报告 | CSV 分组 | 取值方式和比较边界 |
|---|---|---|
| [第 8 页，图 4](https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf#page=8) | mlc，71 行 | 横轴是负载下实测带宽，纵轴是前景读延迟。保留原图的 1:1、2:1 常规写和 0:1、1:1、2:1 非临时写。0:1 仍测读延迟。 |
| [第 9 页，图 5](https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf#page=9) | stream，4 行 | 左下 NUMA 面板 Rate 列手工转录，MB/s 除以 1,000 得 GB/s。读写比按数组操作数计。有效字节不含写分配读。原表未给出线程数。 |
| [第 10 页，表 1b](https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf#page=10) | multichase，2 行 | NUMA 同一张卡的节点 2 列，CPU 0 的近端 176.4 ns 与 CPU 1 的跨路 328.7 ns。手工转录，不混入节点 3 或 DAX。 |
| [第 11 页，图 6](https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf#page=11) | stressapptest，10 行 | 保留 NUMA 与 DAX 两组。cores 沿用横轴标注，192 超过该双路平台物理核总数，报告未说明具体线程映射。 |

[Intel 的 MLC 方法说明](https://www.intel.com/content/www/us/en/developer/articles/tool/intelr-memory-latency-checker.html)区分产生背景流量的线程和计时的依赖读线程。报告没有公布完整命令、线程数、页大小、预取设置、带宽计数细节和每档注入间隔。图 4 的 `read_write` 沿用图例，`non_temporal=1` 表示非临时写。不能从横轴反推在途请求数，也不能用 Multichase 的空载值代替图 4 低负载的读延迟。

## 复核

```bash
mkdir -p .build/p1
curl -fL https://zenodo.org/records/14629426/files/GuilhermePAULINO_Report2024.pdf \
    -o .build/p1/cern.pdf
python3 tests/p1_extract.py .build/p1/cern.pdf --check
```

脚本只用 Python 标准库，先检查 PDF 的 SHA-256 为 `0fda40482806148eac434e50f3df98e2c7672d9be37ef79129cee39c33dc9c0a`。去掉 `--check` 可重新生成 CSV，`--output` 可指定另一个文件。脚本使用预先人工选定的标记中心，解压原始图像核验坐标轴及颜色，再换算数值。手工转录的表格数据可按上表直接复核。

- 图 4 和图 6 的内嵌图像均为 796 × 572，左上角像素坐标为 (0, 0)。图 4 使用 `GB/s = (x−79)×35/602`、`ns = 200+(514−y)×1600/430`。横纵一像素约为 0.058 GB/s 和 3.72 ns。图 6 使用 `cores = round((x−79)×200/605)`、`GB/s = (514−y)×20/419`，纵向一像素约为 0.048 GB/s。CSV 的 `gbps` 均表示十进制 GB/s。
- `marker_support` 是中心 9 × 9 像素内、各 RGB 通道与对应标记颜色相差均不超过 8 的像素数。少于 14 的点不取。低于 30 或高于 50 时标记 `uncertain=1`，可能有遮挡或重叠。即使标记清晰也有像素量化误差，`uncertain` 不能当作置信区间。
- 图 4 的 `region` 由人工按曲线形状划分。40 个上升段点和 13 个转折段点中，有 12 个标记不确定。另保留 18 个接近竖直或折返的饱和区读数，全部标记 `saturation` 和 `uncertain=1`。这些点仅取各组横轴中位数来估计带宽平台，纵轴只展示范围。同一吞吐量可以对应多种延迟，不拟合单值，也未对图中相互遮挡的低负载点补值。
