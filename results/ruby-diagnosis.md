# Ruby 请求上限如何影响双路 O3 的顺序带宽

[阶段总结](p1-summary.md) · [16 组数据](ruby-diagnosis.csv) · [离线交互图](ruby-diagnosis.html) · [复现脚本](../tests/ruby_diagnosis.py) · [P1 原始基线](cz120-stream.csv)

**保持 CPU、缓存和 CZ120 参数不变，仅将每核 Ruby Sequencer 的请求上限从 16 改到 64，四个内核的有效带宽达到原来的 1.84 至 2.03 倍。** 原配置下，数组请求占满入口的时间超过各核活跃时间总和的 98%，同期 CXL 控制器的读写服务时隙只占计时区间的 15% 至 17%。因此，在这四个程序上，应先检查主机能同时发起多少独立访问，再用程序吞吐量判断设备性能。

## 单独改变 Ruby 请求上限

两列带宽均按程序有效字节计算，单位为十进制 GB/s。倍数取未舍入的 CSV 数值。并发行数按每个活跃核正在等待的不同物理缓存行计。

| 内核 | 16 槽 | 64 槽 | 相对基线 | 并发行数，16 → 64 槽 | 基线满槽时间占比 |
|---|---:|---:|---:|---:|---:|
| Copy | 3.65 | 7.43 | 2.03× | 2.20 → 4.77 | 98.51% |
| Scale | 3.88 | 7.39 | 1.91× | 2.37 → 4.72 | 98.26% |
| Add | 4.79 | 8.79 | 1.84× | 3.03 → 5.79 | 98.68% |
| Triad | 4.79 | 8.80 | 1.84× | 3.03 → 5.78 | 98.66% |

以 Copy 为例，每核平均有 15.93 个数组请求等待返回，实际只覆盖 2.20 条不同缓存行。入口改为 64 槽后，平均覆盖 4.77 行，8 核合计的 LSQ 发送被拒事件从 49,601 次降为 0，控制器服务时间占比从 14.95% 升到 30.40%。这四对实验中没有设备入口拒绝或 DDR 端口重试。

### 为什么 16 个请求只覆盖几条缓存行

本实验中，[处理器的指令和数据端口](../configs/example/mesi_ex_numa_cxl.py)共用每核一个 [RubySequencer](../configs/ruby/MESI_Ex.py)。每条 64 B 行包含 8 个连续的 8 B 标量。假如这 8 笔请求在第一次返回前全部进入 Sequencer，它们就占 8 个槽。对同一行的后续请求可以合并下发，但每笔请求仍需要跟踪到回调完成。不同指令的交错决定实际并发行数。

在 gem5 v23.1 中，[入口容量检查](https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/system/Sequencer.cc#L824-L830)先于地址合并。[插入请求时](https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/system/Sequencer.cc#L350-L364)先递增未完成请求数，再判断同一行是否已有请求。这里有三个需要分别计量的资源。

| 资源 | 本实验的配置 | 跟踪对象 |
|---|---:|---|
| CPU 的 Sequencer | 每核 16 或 64 | 已接纳的请求包，同一缓存行可以有多笔 |
| [L0 事务缓冲表](../ruby/protocol/MESI_Ex-L0cache.sm) | 每核 256 项 | 按行地址保存一致性事务的瞬态信息 |
| [CXL 设备控制器](../configs/devices/cz120.json) | 512 个在途槽 | 到达设备并等待完成的请求 |

因此，测得的满槽率不能直接解释为缓存未命中资源或设备队列已经耗尽。

## 区分 CPU 内部队列与 Ruby 入口

Copy 和 Triad 另外各测了四组。SQ、LQ、IQ、ROB 分别指存储队列、加载队列、指令队列和重排序缓冲区，表中单位均为每核条目数。最后两列为有效 GB/s。

| CSV 组名 | Ruby | SQ | LQ | IQ | ROB | Copy | Triad |
|---|---:|---:|---:|---:|---:|---:|---:|
| `base` | 16 | 32 | 32 | 64 | 192 | 3.65 | 4.79 |
| `sq` | 16 | 96 | 32 | 64 | 192 | 3.78 | 4.81 |
| `ooo` | 16 | 96 | 96 | 128 | 384 | 4.00 | 4.87 |
| `seq` | 64 | 32 | 32 | 64 | 192 | 7.43 | 8.80 |
| `both` | 64 | 96 | 32 | 64 | 192 | 10.88 | 8.83 |
| `wide` | 64 | 96 | 96 | 128 | 384 | 12.28 | 12.04 |

- 保持 16 槽时，扩大四项 O3 资源使 Copy 提升 9.4%，Triad 提升 1.6%。两项的入口满槽时间仍超过 98%。
- 保持 64 槽时，单独扩大 SQ 使 Copy 从 7.43 升至 10.88 GB/s，Triad 只从 8.80 升至 8.83 GB/s。两者对存储队列的敏感度不同。
- `wide` 同时扩大多项资源。此时 Copy 和 Triad 的入口满槽时间又分别达到 91.86% 和 93.12%。这组实验无法单独确定 LQ、IQ 或 ROB 各自的贡献，也没有确定最符合实机的参数。

## 实验与计量口径

**固定条件。** 双 Socket，每路 4 个 1 GHz RiscvO3CPU，8 个线程，64 B 缓存行。使用 P1 的紧凑缓存配置，L0 指令和数据各 32 KiB、私有 L1 为 64 KiB、每路排他式 LLC 为 256 KiB。开启 Owned、共享读降级和同路优先 C2C，关闭迁移、XOR、预取和设备主动访问。CXL 设备连接 Socket 1。全部运行使用同一份 [CZ120 配置](../configs/devices/cz120.json) 和同一个 RV64 ELF。

**工作负载。** [四个标量内核](../tests/cpu/bench/p1stream.c)各冷遍历一次，合计输入和输出为 3 MiB，每次访问 8 B，普通写分配。按 P1 的[核验逻辑](../tests/p1_stream.py)检查退休浮点操作、每个标量的返回数据和最终校验和。不同内核的算式不同，校验和按内核在不同配置间比较。

**时间窗口。** 入口统计使用 [ARENA 轨迹](../tools/server-arena.patch)，从 Sequencer 接纳到回调取左闭右开区间。仅计入完整落在程序计时区间内、时长大于零的数组请求。同周期完成的包对时间积分贡献为零。分母为 8 个核各自从首笔数组请求到最后回调的活跃时长之和。基线 Copy 的近端核平均活跃 609.50 µs，跨路核为 853.94 µs，按各核活跃时长加权可避免把提前完成后的等待计作入口空闲。

| CSV 字段 | 含义 |
|---|---|
| `mean_active_packets`、`mean_active_distinct_lines` | 按活跃核时加权的平均在途数组包数和不同缓存行数。后者先对同核同一物理行的重叠时间取并集 |
| `active_full_pct` | 仅数组请求就占满该核请求槽的时间比例。未统计取指、其他地址和接纳前的重试，不能当成 CPU 停顿周期占比 |
| `near_span_us`、`far_span_us` | 近端核 4–7 和跨路核 0–3 的平均数组活跃时长 |
| `lsq_blocked_events` | 8 核计时区间内 `lsq0.blockedByCache` 的增量之和，单位为事件次数 |
| `useful_GBs`、`wire_GBs` | 程序有效字节和链路缓存行数据分别除以模拟耗时。链路含写分配读，计时区间后才发生的写回不计入 |
| `q_mean_outstanding`、`q_service_pct` | [设备控制器](../tests/profile_queue.py)在整个计时区间内的平均在途量、读写服务时隙占比。后者不包括等待 DDR 返回的全部时间 |
| `q_reject`、`q_busy` | 设备入口拒绝和下游 DDR 端口发送失败次数 |

## 复现方法

在仓库根目录运行。先按[构建说明](../README.md)准备工具链，使用启用断言的 Python。独立模式从头执行全部 16 组，基线使用原始 P1 入口，其他配置使用[单独的诊断入口](../configs/example/mesi_ex_ruby_diagnosis.py)。结果和轨迹写入 `.build/profile/host_diag_standalone/`，不会覆盖 P1 结果。

```bash
VARIANT=opt JOBS=4 ./tools/build riscv
python3 tests/ruby_diagnosis.py --standalone --jobs 4
python3 tests/ruby_diagnosis_report.py --results .build/profile/host_diag_standalone/results
```

保留上次的日志、轨迹、配置和匹配的 ELF 时可以只回放。后两条命令无需 gem5，分别用小样例检验积分、比对已发布的诊断数据与 P1 基线，以及从仓库内的 CSV 重新生成交互图。

```bash
python3 tests/ruby_diagnosis.py --standalone --analyze-only --jobs 4
python3 tests/ruby_diagnosis_checks.py
python3 tests/ruby_diagnosis_report.py
```

若已经完成 [P1 全套实验](cz120.md)，省略 `--standalone` 会只读复用其中 4 个基线，在 `.build/profile/host_diag/` 下运行另外 12 组。再次省略该参数并加 `--analyze-only` 可回放同一批数据。两种模式均可用 `--results DIR` 指定 CSV 输出目录。

这组对照衡量同一模拟平台上的资源敏感度。实机的线程绑定、向量化、预取和工作集与本实验并未对齐。上述倍数不能直接套用到真实服务器、四个多线程应用或带主动 BI 的负载。
