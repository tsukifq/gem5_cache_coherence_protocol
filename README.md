# gem5 MESI_Ex 三级缓存与可选的 CXL.mem 设备内存

本项目在 [gem5 v23.1.0.0](https://github.com/gem5/gem5/tree/bae34876780dfb2bc22b9151bfda1d39ee80cfb1) 上实现 MESI_Ex。三种模式共用一套 Ruby 三级缓存，私有 L1 包含 L0，末级 L2 与私有缓存之间采用排他策略。RISC-V 构建可在运行时切换内存模式。

**[P1 阶段总结](results/p1-summary.md)** 汇总双路架构、CZ120 校准误差、已验证的一致性场景和模型边界。新增的 [Ruby 性能诊断](results/ruby-diagnosis.md)沿用 [P1 基线](https://github.com/tsukifq/gem5_cache_coherence_protocol/tree/e5382fbecfc7aca6fb3ed42deb4d0c29b0ea47ac)，默认每核仍允许 16 笔 Ruby 请求在途。

| 模式 | 主机内存路径 | 设备主动访问 |
|---|---|---|
| `local`（默认） | Home → Directory → SimpleMemory 或 DRAM | 无设备端口 |
| `cxl` | Home → CXL.mem 链路 → Snoop Filter → Directory → SimpleMemory 或 DRAM | 设备可读写自身内存并触发主机反向失效（BI） |
| `mixed`（CPU 入口） | 按物理缓存行选择以上两条路径，分别连接两个内存控制器 | DMA 和 BI 限于 CXL 地址区间 |

使用双 Socket、每路 4 核并同时访问普通 DRAM 与 CXL.mem 时，请从[双路统一配置与验证报告](results/numa-unified.md)开始。

双路服务器入口支持[可配置的 CXL.mem 设备和自动校准](results/numa-device.md)。用一份 [JSON](configs/devices/balanced.json) 设置容量、链路与读写延迟、读写带宽上限、队列深度、调度、最大在途量和设备 DMA。默认使用 Owned、线性索引、不迁移。下载[交互报告](results/numa-device.html)可对比三档设备的四项应用、冷读与饱和带宽。

```bash
VARIANT=opt JOBS=4 ./tools/build riscv
./tools/cxl-device run --device-profile configs/devices/balanced.json --benchmark lu
./tools/cxl-device calibrate --device-profile configs/devices/balanced.json \
    --read-ns 320 --write-ns 245 --read-gbs 9 --write-gbs 6 --output .build/profile/fitted.json
./tools/cxl-device validate --sweep --jobs 4
```

以上 P0 示例使用人为指定的目标。读延迟取同路 O3 冷读，写延迟取主机写回最快确认，带宽由独立的设备控制器和 DDR 压力测试测量。原有的[服务器缓存与持续设备读实验](results/numa-server.md)仍可用 `python3 tests/server.py --opt --jobs 4` 复现。该入口不启用新控制器。

### 使用 Micron CZ120 实测曲线

P1 提供 [CZ120 配置](configs/devices/cz120.json)、[校准方法和误差分析](results/cz120.md)、[离线交互图](results/cz120.html)与[公开数据来源](results/cz120-source.md)。在 CERN 单卡 MLC 曲线的 36 个留出点上，校正后的读延迟 MAPE 为 14.56%，完全留出的三组写入方式为 22.58%。双路 RV64 的跨路冷读低估 15.38%。该配置适合探索所测负载附近的变化，无法保证复现 EPYC 应用吞吐量。

```bash
./tools/cxl-device run --device-profile configs/devices/cz120.json --benchmark lu --activity clean
./tools/cxl-device cz120 --jobs 4
./tools/cxl-device cz120 --jobs 4 --analyze-only
```

此前的小缓存实验覆盖侧带读写与短时共享访问，详见[四个多线程基准的性能和一致性结果](results/numa-unified-bench.md)及[离线交互报告](results/numa-unified-bench.html)。

### 复现 Ruby 性能诊断

固定 CZ120、缓存和 CPU 时钟，仅把每核 Sequencer 上限从 16 提至 64，四个顺序内核的有效带宽达到原来的 1.84 至 2.03 倍。这组参数只在诊断中使用。可直接查看[实验设计](results/ruby-diagnosis.md)、[逐组数据](results/ruby-diagnosis.csv)或下载[离线交互图](results/ruby-diagnosis.html)。

构建 `gem5.opt` 后，下列命令在独立目录运行 16 组实验，无需先跑完整的 P1 校准。

```bash
python3 tests/ruby_diagnosis.py --standalone --jobs 4
```

## 快速运行

在本仓库根目录执行。构建需要 Git、C++ 编译器、Python 3 开发头文件和 `python3-config`、zlib，以及 SCons 或 uv。如果本机没有 SCons，脚本用 uv 在项目内准备 Python 3.11 和 SCons 4.5.2。gem5 用 PATH 上的 `python3-config` 选择嵌入式 Python，必要时可用环境变量 `PYTHON_CONFIG` 指定。回归脚本使用 Python 3.9 以上版本。

```bash
JOBS=4 ./tools/build
./tools/run --memory-mode local -n 1 --access-trace tests/hierarchy.trace
python3 tests/regression.py --memory-mode local
./tools/run --memory-mode cxl --access-trace tests/partial.trace
python3 tests/regression.py
```

首次构建会把官方仓库克隆到 `.build/gem5`，并校验提交 `bae34876780dfb2bc22b9151bfda1d39ee80cfb1`。脚本安装协议、配置、测试器，并在该副本应用 Python 模块加载和 Ruby 条件存储补丁。RISC-V 构建还会修复 Linux 线程共享地址空间的问题。请在本仓库修改源码，修改后重新运行对应的构建命令。构建目录中的对应文件会被覆盖。默认构建的可执行文件位于 `.build/gem5/build/NULL_MESI_Ex/gem5.debug`。

[合成访存入口](configs/example/mesi_ex.py) 和 `./tools/run` 默认使用本地内存。旧的 [cxl_mem.py](configs/example/cxl_mem.py) 入口默认使用 CXL。两者都接受 `--memory-mode`。配置使用 NULL ISA 的 Ruby timing 端口，每个主机端口各有一套 L0/L1。C++ 测试器逐字节比对读回值。成功时打印 `MESI_Ex PASS` 和 `MESI_Ex test completed`。数据错误、非法状态和超时会导致测试失败。

## 用 RISC-V CPU 运行多线程程序

[CPU 入口](configs/example/mesi_ex_cpu.py) 支持 `RiscvTimingSimpleCPU`（默认）和乱序核 `RiscvO3CPU`。默认使用本地内存，保留覆盖整个物理内存区域的 Full-map Directory，Home 直接连接内存后端，不创建 CXL Snoop Filter 或 DMA 控制器。MESI_Ex 也可用 `--memory-mode cxl` 将整个内存区间切到 CXL 后端。每核一个硬件线程，指令端口和数据端口连接同一个 RubySequencer。在 Linux 系统调用仿真（SE）下，所有核共用一个初始进程，主线程参与测试，其他线程由 `pthread_create` 通过 `clone` 启动。

```bash
JOBS=4 ./tools/build riscv
./tools/run-cpu -n 2 --rounds 64
OUTDIR=m5out/o3-4 ./tools/run-cpu --cpu-type RiscvO3CPU -n 4 --rounds 64 --mem-type DDR3_1600_8x8
python3 tests/cpu_regression.py --cpu-type RiscvO3CPU
python3 tests/cpu_regression.py
```

RISC-V 和 NULL ISA 分别构建到 `.build/gem5/build/RISCV_MESI_Ex/`、`.build/gem5/build/NULL_MESI_Ex/`。[负载构建脚本](tools/build-workload) 生成静态链接的 RV64GC Linux ELF，默认优先使用 `riscv64-linux-musl-gcc`，否则用 uv 在 `.build/toolchain/` 安装 Zig 0.13.0。也可用 `RISCV_CC` 指定支持静态 pthreads 的交叉编译器。改动协议或配置后重新执行 `./tools/build riscv`，改动 C 程序后 `./tools/run-cpu` 会自动重编负载。

[多线程程序](tests/cpu/coherence.c) 支持 2 至 8 核，每个线程执行 1 至 1024 轮。默认每核有 4 KiB 的 L0I 和 4 KiB 的 L0D、8 KiB 的私有 L1，所有核共享 32 KiB 的排他 L2。程序先用同组地址检查脏行替换和读回，再并行执行原子取号、比较交换（CAS）和同一缓存行内不同字的写入，最后通过 release/acquire 在各核间轮流交接数据。程序检查序号无遗漏和重复、CAS 计数、各核可见的写入值、每次交接的数据以及线程 ID。线程汇合后，成功时打印 `PTHREAD PASS` 和 `errors=0`。

[CPU 回归](tests/cpu_regression.py) 默认在两种 CPU 上分别运行 2 核 SimpleMemory、4 核和 8 核 DDR3，每线程 64 轮。可用 `--cpu-type` 单独选择一种模型。回归检查程序输出、线程创建次数、每核提交指令、三级缓存命中和本地内存连接，并核对私有缓存处理的失效与 Home 收到的确认总数、脏行淘汰与写回完成总数。结果保存在 `.build/regression/cpu-*/` 下的 `run.log`、`cpu.trace`、`stats.txt` 和 `config.ini`，乱序核的子目录以 `cpu-o3-` 开头。手动运行默认输出到 `m5out/cpu/`，在命令前设置 `DEBUG_FLAGS=SyscallBase,ProtocolTrace` 可记录系统调用与逐条状态转换。

四核回归还会记录 `ProtocolTrace`。脚本按物理地址归组，确认同一行从私有缓存进入 L2、命中后移回私有缓存，期间没有额外内存请求。随后检查该行再次进入 L2、脏写回和从内存重新取数的顺序。单线程替换测试在各阶段间用内存屏障约束访存顺序，避免 O3 提前读回目标行。多线程竞争阶段保留原有的原子操作和同步方式。对于丢失写权限的条件存储，脚本按时刻、核心和物理地址逐条匹配 L0 的 `LostUpgrade` 和 Sequencer 的 `SC_Failed`。

O3 回归还检查每核的指令分派、同周期提交多个操作的周期数、LSQ 加载检查及失效通知。Ruby 的 `m_outstandReqHistSeqr::mean` 必须大于 1。每个 Sequencer 在新地址行请求入队时采样本核未完成请求数，结果汇总所有核，覆盖取指和数据访存。该指标可以验证请求重叠，不能直接用作逐周期平均未命中并行度。

### 双 Socket ccNUMA

默认保留单 Socket。CPU 入口指定 `--num-sockets=2` 时使用两个 4 核 Socket、两套 Home 和独立的 DRAM 控制器。仅允许 `--memory-mode=local`，默认使用 8 个 RiscvO3CPU。双路 MESI_Ex 默认开启共享读降级、共享读转发和同路优先供数。这里的 local 表示系统只有普通内存，核仍可访问另一侧的 DRAM。

```bash
JOBS=4 ./tools/build riscv
./tools/run-cpu --num-sockets=2 --numa-test --rounds=8
./tools/run-cpu --num-sockets=2 --rounds=16
python3 tests/numa.py --jobs=3
python3 tests/numa_faults.py
```

`--mem-size` 和 `--l2_size` 在双路模式表示每路容量，默认为 64 MiB 和 32 KiB。两个物理区间相邻，每条缓存行只归一个 Home 管。每个 Home 的 Full-map Directory 跟踪全部 8 核的私有副本。两侧的 Crossbar 通过双向链路相连，`--socket-link-latency` 控制单向 Ruby 周期数，默认 20。用 `--no-shared-c2c` 只关闭 S + GetS 的共享者供数。

[定向 pthread 程序](tests/cpu/numa.c) 通过 SE 的 `/dev/numa` 从两路各分配 64 KiB，验证双向冷读、跨路共享和失效、脏行转手、排他 LLC 命中、回写再读与双计数器 CAS。不加 `--numa-test` 时仍运行原有 pthread 程序，默认分配在节点 0。单次运行检查来宾数据，[完整回归](tests/numa.py) 还会逐行重建目录并核实真实内存端口及跨路流量。详见[验证报告](results/numa.md)和[数据表](results/numa.csv)。

### 双路共享读供数策略

当前双路基线在 O + GetS 时保留原核的共享副本。S + GetS 由 Home 根据全映射目录选出一个供数者，优先选择请求核所在路的最低编号共享者，没有同路副本才跨路取数。选择依据是请求核的位置，与 Home 所在路无关。

| CPU 入口选项 | 行为 |
|---|---|
| 默认或 `--read-downgrade --local-c2c` | 共享读降级，同路优先 |
| `--no-local-c2c` | 保留降级，全局最低编号供数，本次 A/B 对照 |
| `--no-read-downgrade --no-local-c2c` | 复现启用降级前的协议 |
| `--no-shared-c2c` | 关闭 S + GetS 的直接供数，保留独占持有者转发 |

```bash
./tools/build riscv
python3 tests/numa.py --local-c2c --jobs=2
python3 tests/numa_p0.py --local-c2c --jobs=2
python3 tests/numa_donors.py --jobs=4 --timing-control
```

四个 benchmark 的跨路共享读供数合计从 4,133 次降到 373 次，双向链路总字节降幅为 3.76%。参见[实验报告](results/numa-donors.md)、[交互图表](results/numa-donors.html)和[原始指标](results/numa-donors.csv)。历史对比脚本显式固定原先的协议选项。运行新策略的回归时指定 `--local-c2c`，输出会与历史结果分开。

### 双路排他式 LLC 的远端脏行往返

双路默认继续使用共享读降级、同路优先 C2C 和线性组索引。可选的 `--l1-xor-index` 只改变八个私有统一 L1 的物理组索引，保留原来的缓存容量、相联度、排他式 LLC 和物理 Home。附加 `--l1-index-extra-cycle` 可测量 L0 发向 L1 的消息各多一拍时的表现。这两个选项仅用于双路普通 DRAM。

Radix 的 16 个桶在第一趟以 2 KiB 间隔散写，原先都落入同一个四路组。XOR 索引下，跨路 PUTX 从 23,292 次降至 4,047 次，模拟加速 2.599 倍。Jacobi 的模拟周期增加 9.31%。参见[实验报告](results/numa-migration.md)、[交互图表](results/numa-migration.html)、[四项数据](results/numa-migration.csv)及[散写核验](results/numa-radix-conflicts.csv)。

```bash
./tools/build riscv
python3 tests/numa_migration.py --jobs=4 --sensitivity --timing-control
python3 tests/numa_p0.py --local-c2c --l1-xor-index --jobs=2
```

### 双路 Owned 脏共享

在双 Socket 普通 DRAM 模式下指定 `--owned`，让降级后的原持有者保留脏共享副本和写回责任。其他核可以从同路共享者读取同一版本。写者没有副本时，Home 收齐其他读者的失效确认后才让脏主直接供数。脏主退出且仍有读者时写回，最后一个脏副本退出时交给排他式 LLC。默认保留原先的共享读降级和同路优先 C2C，`--l1-xor-index` 仍独立可选。

线性组四项合计，降级立即写回从 1,255 次降到 0 次，DRAM 写突发减少 24.04%，跨路总字节减少 0.78%。计时结束仍有未发出的写请求及未刷新的脏行。参见[实验和统计口径](results/numa-owned.md)、[交互图表](results/numa-owned.html)、[四项对照数据](results/numa-owned.csv)、[定向轨迹](results/numa-owned-directed.csv)和[P0 回归](results/numa-p0-owned.csv)。

```bash
./tools/build riscv
python3 tests/numa_owned.py --jobs=4 --with-xor --timing-control
python3 tests/numa_p0.py --owned --jobs=2
python3 tests/numa_owned_directed.py
python3 tests/numa_owned_faults.py
```

### 双路 Owner Migration

在普通 DRAM 的 `--owned` 基线上加 `--owner-migration` 启用写回责任转移。原 Owner 替换时仍发送整行 PUTX，Home 优先询问本路读者。收到肯定确认后才释放原 Owner。已经换出的读者会拒绝接管，若没有其他候选，原脏行可进入排他式 LLC。迁移不授予写权限，不触发 L0 失效。XOR 仍由 `--l1-xor-index` 独立控制。

线性组四项计时段合计，远端读减少 48.37%，DRAM 写突发减少 82.86%，跨路字节增加 0.033%。四项加速比的几何平均为 1.00039×，部分写被延后。参见[协议与测量结果](results/numa-owner-migration.md)、[交互图表](results/numa-owner-migration.html)、[配对数据](results/numa-owner-migration.csv)、[双向迁移](results/numa-owner-migration-directed.csv)、[并发替换与 LR/SC](results/numa-owner-migration-race.csv)和[P0](results/numa-p0-owner-migration.csv)。

```bash
./tools/build riscv
python3 tests/numa_owner_migration.py --jobs=4 --with-xor --timing-control --check-reference
python3 tests/numa_p0.py --owned --owner-migration --jobs=2
python3 tests/numa_owned_directed.py --owner-migration
python3 tests/numa_owner_migration_race.py
python3 tests/numa_owner_migration_faults.py
```

### 双路共享 Home 和 LLC 的 CXL.mem 实验

在相同双路配置下运行 Black-Scholes、LU、Radix 和 Jacobi 的步骤如下。完整实验包含 148 组计量和 12 组关闭跟踪的对照。设备写入使用独立缓冲区，直接读取应用数组的实验逐笔验证 CPU 写入版本。

```bash
JOBS=6 ./tools/build riscv
python3 tests/unified_bench.py --jobs 6
python3 tests/unified_bench_check_faults.py
python3 tests/unified_bench_faults.py
python3 tests/unified_bench_shared_faults.py
```

[验证报告和完整复现步骤](results/numa-unified.md)涵盖设备 BI、脏共享、迁移交接、LR/SC、共享 LLC 冲突和功能读写。[逐行记录](results/numa-unified-lines.csv)保留了主机交接、设备部分写和预留失效的时序与数据。

[统一入口](configs/example/mesi_ex_unified.py)提供两个 Socket、每路 4 个 RiscvO3CPU，每路 32 KiB 排他式 LLC。两段 64 MiB DRAM 分别由 Home 0、1 负责，128 至 192 MiB 的 CXL.mem 也归 Home 1。CXL 区与第二路 DRAM 共享 LLC 的组和路，设备仍有独立 SF 与内存控制器。原三 Home 入口保留作回归。

默认使用 Owned，`--policy` 可选 `owned`、`migrate`、`selective`、`lru`，分别对应不迁移、无条件迁移、读者数筛选和候选核 LRU 筛选。`--xor` 单独控制私有层索引。设备发起的 BI 会回收所有副本，脏主返回的数据必须等其他读者失效才能交给设备。纯主机事务暂存同址 BI，已经发出设备请求时通过 Retry 解除循环等待。

```bash
JOBS=6 ./tools/build riscv
./tools/build-workload numa_unified
.build/gem5/build/RISCV_MESI_Ex/gem5.debug -d .build/unified-example configs/example/mesi_ex_unified.py --policy lru --rounds=16
```

可选 `--bi-read-forward` 在后端确认整行写回后，直接将 BI 召回数据返回给对应的设备读。默认关闭。四种策略在线性索引下都缩短了设备测试时间，XOR 下部分组合的程序总周期略增。下节保留的是较早的独立 Home 实验。

### 候选核 LRU 与独立 CXL Home 的历史对照

双路普通 DRAM 在 `--owned` 基线上新增 `--lru-owner-migration`。Home 每轮脏共享最多交接一次。候选核用本地真实 LRU 排序判断是否为下一替换对象，冷拒绝保留读权限。Home 和候选分别默认支付两个周期。XOR 仍按需启用。

线性 LU 相对原读者数筛选，重复交接均为 0，DRAM 写突发从 199 降至 169，模拟周期增加 0.527%。XOR 组未复现相同的写入优势。独立双路 CXL 配置把设备挂在 Socket 1，设备区沿用 BI，LRU 迁移仅用于 DRAM。

[四方案报告及复现](results/numa-lru.md) · [交互对比](results/numa-lru.html) · [配对数据](results/numa-lru.csv) · [CXL 并发验证](results/numa-lru-cxl.md)

```bash
./tools/build riscv
python3 tests/numa_lru.py --jobs=4 --with-xor --sensitivity --check-reference --timing-control
python3 tests/numa_p0.py --owned --lru-owner-migration
python3 tests/numa_lru_cxl.py
```

### 选择性 Owner Migration

在双路普通 DRAM 上，`--owned` 为本组不迁移基线。`--owned --owner-migration` 始终尝试迁移。`--owned --selective-owner-migration` 仅在还剩一至两个读者、且本轮脏共享还未成功接管时尝试迁移。每行增加一位历史，Home 在发探测或直接写回之前都等待 `--owner-decision-latency` 指定的周期数，默认 2。XOR 索引仍需单独启用。

在线性索引的 LU 上，计时段内同一轮脏共享的重复接管从 238 次降到 0。相对无条件迁移，模拟周期减少 0.491%，DRAM 写突发由 18 次升至 199 次。四个程序的平均加速幅度很小，保留三种方案分别评估。

参见[三组实验与建模说明](results/numa-selective.md)、[交互对比](results/numa-selective.html)、[三组数据](results/numa-selective.csv)、[LU 交接明细](results/numa-selective-lu.csv)、[LU 决策延迟](results/numa-selective-latency.csv)及[历史位和读者数边界测试](results/numa-selective-policy.csv)。

```bash
./tools/build riscv
python3 tests/numa_selective.py --jobs=4 --with-xor --timing-control --check-reference --sensitivity
python3 tests/numa_p0.py --owned --selective-owner-migration --jobs=2
python3 tests/numa_owned_directed.py --selective-owner-migration
python3 tests/numa_owner_migration_race.py --selective-owner-migration
python3 tests/numa_selective_policy.py
python3 tests/numa_selective_faults.py
```

### 双 Socket 的原生 MESI 与 MESI_Ex 对比

在相同的两路 8 核 O3、缓存容量、DDR3 和跨路链路上，把工作区按字节均分到两路 DRAM。原生 MESI_Three_Level 保留每簇独立的 LLC 和原生状态机。MESI_Ex 采用按物理地址归属的排他式 LLC、Full-map Directory 与共享读转发。两套系统均关闭 CXL。

```bash
JOBS=4 ./tools/build native
JOBS=4 ./tools/build riscv
python3 tests/numa_compare.py --jobs=4
python3 tests/numa_controls.py --jobs=4
```

8 次正式运行全部通过校验。MESI_Ex 在 Black-Scholes、LU 和 Jacobi 上减少了模拟 CPU 的运行周期，Radix 增加了 7.48% 的周期。四项送到远端内存控制器的读请求都减少，LU 和 Radix 的跨路字节却有所增加。详见[实验报告和适用范围](results/o3-numa.md)、[交互图表](results/o3-numa.html)和[逐项数据](results/o3-numa.csv)。

### 双路一致性协议审查

[CHI、MOESI_CMP_directory 与 MESI_Ex 状态机对照](results/numa-protocol-audit.md)区分了原生源码审查与 MESI_Ex 实测。逐行回放发现，Radix 中同一个核把脏行交给远端 LLC 后又取回的两个数据包占跨路总字节的 72.09%。该比例描述当前小缓存配置，不能直接预测改变 LLC 放置后的收益。详见[四项回放数据](results/numa-protocol-audit.csv)。

完成上述双路基准后，运行以下命令追踪 MESI_Ex。附加日志约占 1 GiB。若已完成跟踪，可直接运行第二条命令。

```bash
python3 tests/numa_protocol_audit.py --jobs=4
python3 tests/numa_protocol_audit.py --analyze-only
```

### 双路 P0 与共享读降级

保留排他式 LLC 和全映射目录。双路普通内存默认启用 `--read-downgrade`，让第一次共享读把原核 L0 的 E/M 降到 S，保留读权限和 LR 监视。这个选项与已有共享副本间的 `--shared-c2c` 独立。以下命令显式固定全局最低编号选择，复现当时的降级验证。

```bash
./tools/build riscv
python3 tests/numa_p0.py --jobs=2
python3 tests/numa_p0_faults.py
python3 tests/numa.py --read-downgrade --jobs=2
```

[验证报告](results/numa-p0.md)记录了功能访问修复、每次读写的版本校验、LR/SC 进展、降级和替换竞争，也给出了[分组结果](results/numa-p0.csv)和[每核重试分布](results/numa-p0-cores.csv)。

### gem5 v23.1 的线程与原子操作处理

- [Linux clone 补丁](tools/linux-clone.patch) 按客体 Linux 的标志解析 `CLONE_VM` 等参数。这样即使宿主机是 macOS，多个线程也能共享同一张页表。
- [Sequencer 补丁](tools/mesi-ex-sc.patch) 保留条件存储（SC）请求类型。RISC-V 的 CAS 通过保留加载（LR）和 SC 实现。其他核使缓存行失效时，L0 通知 Sequencer 清除保留。若写权限升级已经发出，私有 L1 或 Home 会拒绝丢失共享副本的 SC，让请求核收到失败并重试。普通写仍可请求独占权限。回归核对 Home 和 L1 拒绝的请求总数与 L0 收到的 `LostUpgrade` 次数，防止遗漏或重复通知。
- [RISC-V LR/SC 补丁](tools/riscv-llsc.patch) 将 LR.W 和 LR.D 标记为非推测指令，避免 O3 中错误路径上的 LR 在失效后为较早的 SC 重新建立保留。一次四核 DDR3 回归曾观察到两个核心先后把计数器写成 32，256 次 CAS 最终只累加到 255。修复后该用例通过。失败的 SC 也会单独完成，同一行排队的后续请求重新发往 Ruby。普通加载和存储仍可乱序执行。该补丁对 LR 采用保守的发射策略，可能影响原子操作密集程序的仿真时序。

### RiscvO3CPU 与 CXL 设备并发访问

[验证报告](results/cxl-o3.md) · [逐组结果](results/cxl-o3.csv) · [pthread 程序](tests/cpu/cxl.c) · [设备模型](tests/cxl/MESIExDevice.cc) · [轨迹检查](tests/cxl_o3.py)

```bash
JOBS=4 ./tools/build riscv
./tools/run-cpu --cpu-type RiscvO3CPU --memory-mode cxl --shared-c2c --cxl-device -n 4 --rounds 8
python3 tests/cxl_o3.py --jobs 3
python3 tests/cxl_o3.py --analyze-only
```

`--cxl-device` 会选择专用 RV64GC pthread 程序并接入一个设备时序端口。只指定 `--memory-mode cxl` 时，原多线程程序仍通过 CXL 后端访问内存，设备不主动发请求。`--shared-c2c` 开启共享读转发。设备突发写默认在上一次应答后等待一个设备周期再发下一笔，使用 `--cxl-burst-gap 160` 可给主机重新共享该行留出时间。

程序检查无关行 BI、同址 LR.W/LR.D、所有核同时持有保留、条件写升级遇到 BI、脏行局部写和同址双读。回归还按物理行、核心、时刻和指令序号检查 BI、保留清除、SC 结果与 O3 重新执行。完整跟踪保存在 `.build/cxl-o3/suite/`，需要数 GiB 磁盘空间。单次手动运行默认只生成统计和配置。

### 单端口多笔并发 DMA 与 BI

[并发验证报告](results/cxl-multi.md) · [逐组 CSV](results/cxl-multi.csv) · [多线程程序](tests/cpu/cxl_multi.c) · [轨迹检查](tests/cxl_multi.py) · [反例测试](tests/cxl_multi_faults.py)

```bash
JOBS=4 ./tools/build riscv
./tools/run-cpu --cpu-type RiscvO3CPU --memory-mode cxl --shared-c2c \
    --cxl-multi --cxl-dma-depth 16 -n 8 --rounds 32
python3 tests/cxl_multi.py --jobs 3
python3 tests/cxl_multi.py --analyze-only
python3 tests/cxl_multi_faults.py
```

`--cxl-multi` 自动启用主动设备，选择多请求 pthread 程序。原有 `--cxl-device` 单请求程序保持可用。两者均通过一个真实的 Ruby DMASequencer 端口访问内存。控制命令逐批执行，一批内按缓存行轮转，不同缓存行允许乱序完成，同一缓存行的下一笔要等上一笔返回。

| 选项 | 默认值 | 用途 |
|---|---:|---|
| `--cxl-dma-depth` | 8 | 多请求设备窗口，可选 1 至 16 |
| `--cxl-dma-credits` | 64 | DMASequencer 接收槽，可选 1 至 64。低于设备窗口时可测试端口背压 |
| `--cxl-dma-timeout` | 10000 | 设备就绪等待、重试或在途请求的超时阈值，单位为设备周期 |

回归在 `.build/cxl-multi/` 中保存模拟日志、配置、统计和跟踪。反例测试读取 `backpressure` 组，先运行完整回归。单次手动运行只检查程序内的返回值和数据。批量回归还核对端口请求、DMA 控制器、Snoop Filter、Home、私有缓存及 CPU 保留状态。

### 同时分配本地 DRAM 和 CXL.mem

[混合地址验证报告](results/cxl-mixed.md) · [逐组 CSV](results/cxl-mixed.csv) · [SE 映射驱动](tests/cxl/MESIExPageDriver.cc) · [分配和对照测试](tests/cpu/cxl_mixed.h) · [逐行检查](tests/cxl_mixed.py)

```bash
JOBS=4 ./tools/build riscv
./tools/run-cpu --memory-mode mixed --cpu-type RiscvO3CPU --shared-c2c \
    --mem-size 64MiB --cxl-mem-size 32MiB --cxl-dma-depth 16 -n 8 --rounds 32
python3 tests/cxl_mixed.py --jobs 4
python3 tests/cxl_mixed.py --analyze-only
python3 tests/cxl_mixed_faults.py
```

`mixed` 自动启用多请求设备和专用 pthread 程序。`--mem-size L` 指定本地容量，`--cxl-mem-size C` 额外提供设备容量，均默认 64 MiB。物理地址范围依次为 `[0, L)` 和 `[L, L+C)`。两段默认各有一个 `DDR3_1600_8x8` 控制器，使用相同的 `--mem-type`。每段须为 4 KiB 的整数倍，至少 1 MiB。

程序用匿名 `mmap` 申请本地页，用 SE 驱动 `/dev/cxl0` 申请设备页。两段各 64 KiB，代码、栈、普通堆仍从本地页池分配。驱动只支持该程序的一次固定地址映射。设备通过首个共享页接收命令、并发读写并触发 BI。回归还逐笔检查内存端口、跨区脏行替换、同页内偏移的两组 LR/SC 和退出后的缓存状态。运行反例测试前先运行完整回归，原始日志和轨迹保存在 `.build/mixed/`。

## 运行 O3 多线程基准

[实验脚本](tests/benchmarks.py) 先构建 RV64GC 静态可执行程序，再用 1、2、4、8 核运行相同输入。每核一个线程，单核基准也走相同的工作函数。单次实验输出在 `.build/benchmarks/<负载>-<核数>/`，128 KiB 对照组使用 `.build/benchmarks-128/`。保留每次的日志、系统调用记录、gem5 配置与统计。汇总 CSV 中的加速比以同一容量、同一负载的单核时间为分子。

```bash
JOBS=4 ./tools/build riscv
python3 tests/benchmarks.py --jobs 2
python3 tests/benchmarks.py --cases radix jacobi --llc-kib 128 --jobs 2
python3 tests/benchmarks.py --analyze-only
```

`--jobs` 控制宿主机上同时运行的仿真进程数。`--cores 1 4 8` 可缩小扫描范围，需包含单核基线。`--out` 可指定独立输出目录，复跑同组配置会覆盖该目录中对应的结果。`--analyze-only` 不重新编译或运行，按所选用例检查已有结果。

| 负载 | 固定工作量 | 正确性检查 |
|---|---|---|
| [Black-Scholes](tests/cpu/bench/blackscholes.c) | PARSEC 原版 `bs_thread`，前 128 条样本，每条 100 轮 | 最终结果逐项与上游 DerivaGem 参考值比较，绝对误差小于 1e-4 |
| [稠密 LU](tests/cpu/bench/lu.c) | 64 × 64 双精度矩阵，无主元交换，按行交错分工 | 按已知 L、U 构造矩阵，逐项精确比较分解结果 |
| [并行基数排序](tests/cpu/bench/radix.c) | 8,192 个 32 位无符号数，8 趟稳定分桶 | 检查严格升序，并用可逆映射验证所有元素属于输入集合 |
| [二维 Jacobi](tests/cpu/bench/jacobi.c) | 96 × 96 固定边界网格，6 步五点迭代 | 与倒序遍历的串行参考实现逐点比较 |

首次构建 Black-Scholes 时，[下载脚本](tools/parsec-source.py) 使用 curl 获取[固定版本的 PARSEC 源文件和数据](https://github.com/bamos/parsec-benchmark/tree/2e492f771c6749577fe4e7610d516a9e7f8ad580/pkgs/apps/blackscholes/src)，核对 SHA-256 后缓存在 `.build/parsec/`。复用原始计算循环，替换输入和线程启动方式。其余三个负载为仓库内实现，可用 `--cases lu radix jacobi` 离线运行。

### 本地 DRAM、CXL.mem 和混合放置

[实验报告](results/o3-tier.md) · [交互图表](results/o3-tier.html) · [32 组 CSV](results/o3-tier.csv) · [运行与轨迹检查](tests/tier_bench.py) · [统计检查](tests/tier_stats.py)

```bash
JOBS=4 ./tools/build riscv
python3 tests/tier_bench.py --jobs 4
python3 tests/tier_bench.py --analyze-only
python3 tests/tier_faults.py
```

所有实验使用 4 核 RiscvO3CPU、相同的混合地址空间、排他 LLC、完整目录和 C2C。主实验将每个程序的工作数组分别放在本地、CXL 或按字节对半放置，使用 `clean-*` 程序，不访问设备测试缓冲区。每种放置的虚拟地址、页内偏移、工作量和 ELF 保持一致。验证程序和参考数组留在本地。

干扰实验使用 `tier-*` 程序，所有工作数组留在本地。先预热独立的 256 条 CXL 脏行，在计时开始时让设备保持空闲、写 256 条冷行或写 256 条热行。最后一组触发 BI。还会对另外两种放置运行相同预热的空闲对照。两套程序分别比较，防止额外的缓存占用混入主实验。

每组输出位于 `.build/tier/<负载>-<放置>-<流量>/`。针对工作数组，`TierRequests` 在 Ruby Sequencer 返回时记录请求起止时刻、核心、虚拟和物理地址、方向及合并标志。前 8,000 周期还开启协议轨迹。反例测试读取 LU 的 BI 组，需先完成仿真。原有 `tests/benchmarks.py` 和单内存模式入口仍可独立使用。

### 计时与统计

[公共线程驱动](tests/cpu/bench/driver.c) 在工作线程就绪后由主线程发出 `m5_work_begin`，在全部计算完成后发出 `m5_work_end`。计时包含释放线程、负载内部同步和等待最慢线程，排除创建线程、初始化、回收线程及结果检查。开始时重置计数器并保留缓存内容，结束时不强制冲刷缓存。只解析 `stats.txt` 第一段并核对 `simTicks` 与两个标记之差，程序正常退出后再跨核数核对校验和。

默认 1 GHz、64 MiB 地址范围、DDR3-1600，私有缓存大小与前述 CPU 回归一致。保持全映射目录和 8 路相联度不变，容量对照只改变共享 L2 的组数，未为更大的缓存另加延迟。每个配置记录一次确定性仿真。结果用于分析当前模型和输入的相对性能，不能换算为真实服务器吞吐量。

- 平均 IPC 用各核提交的指令总数除以核数和区间周期，包含自旋等待。L0D、L1 命中率先对各核求和再相除。
- L2 统计排他缓存向私有层提供数据的次数，核对 `V.GetS`、`V.GetX`、`VS.LocalHit` 之和。共享状态访问内存时不一定增加 L2 的缺失计数，因此不据此推算总访存量。
- 失效统计私有 L1 的 `Inv`，目录从独占持有者转发的读写另计。DRAM 字节数取 `dramBytesRead` 和 `dramBytesWritten`。计时标记不排空在途请求，可能有少量确认跨越边界。

本次运行的结果见[交互报告](results/o3-local.html)和[完整数据](results/o3-local.csv)。24 个配置均通过结果校验。DDR3 模型的标称容量为 8 GiB，使用原 CPU 回归的 64 MiB 地址范围，gem5 会报告容量不匹配。下表给出共享 L2 为 32 KiB 时并行区间的模拟时间，单位为微秒。

| 负载 | 1 核 | 2 核 | 4 核 | 8 核 | 8 核加速比 |
|---|---:|---:|---:|---:|---:|
| Black-Scholes | 2326.339 | 1393.033 | 756.805 | 391.188 | 5.95× |
| 稠密 LU | 1006.084 | 528.634 | 285.033 | 171.552 | 5.86× |
| 并行基数排序 | 1214.003 | 653.725 | 387.168 | 319.360 | 3.80× |
| 二维 Jacobi | 503.426 | 264.389 | 135.915 | 56.956 | 8.84× |

Jacobi 的双缓冲占 72 KiB。核心数增加也增加了私有缓存总量。将共享 L2 增大到 128 KiB，单核耗时降低 34.1%，八核耗时降低 6.5%，加速比回落到 6.23×。这个对照支持缓存容量对超线性加速有贡献的解释。八核基数排序在相同容量对照下的 DRAM 读写量减少 58.3%，耗时只缩短 0.04%。该负载还有大量跨核写权限转移，单独增加末级缓存容量的收益有限。

### 对照原生 MESI_Three_Level

两套 `gem5.debug` 使用同一份 v23.1.0.0 源码、SE 线程共享补丁和 RISC-V 非推测 LR 设置。原生基线沿用上游 `MESI_Three_Level` 的 L0/L1 和它引用的 `MESI_Two_Level` L2、内存目录。构建原生目标时会核对这些协议文件和原生配置模块与固定版本一致。Ex 专用的失败 SC 处理保留在 Ex 的编译条件内。

```bash
JOBS=4 ./tools/build riscv
JOBS=4 ./tools/build native
python3 tests/compare.py --jobs 4
python3 tests/compare.py --analyze-only
```

[对照脚本](tests/compare.py) 使用上面四组固定输入和相同的 RV64 ELF，每个协议运行 1、2、4、8 核。原始文件、汇总 CSV 和 HTML 放在 `.build/comparison/`。程序在工作区间外检查计算结果，脚本再核对每个负载的 ELF SHA-256、客体校验和、退出状态、线程创建次数、各核提交指令和实际生成的 CPU、网络、内存参数。另以 2、4、8 核运行 [coherence.c](tests/cpu/coherence.c)，每核 64 轮。

| 参数 | 两侧设置 |
|---|---|
| 核心、时钟 | 每核一个 RiscvO3CPU 线程，CPU、Ruby、内存控制器均为 1 GHz |
| 缓存 | 每核 L0I / L0D 各 4 KiB 2 路，私有 L1 8 KiB 4 路，单个共享 L2 32 KiB 8 路，64 B 行，LRU，关闭预取 |
| 控制器 | 每级每周期至多 32 次转换，L0、L1 请求及响应各 2 周期，L1 到 L2 为 1 周期，L2 到 L1 为 2 周期 |
| 互连和内存 | SimpleNetwork Crossbar，单通道 DDR3-1600，64 MiB 地址范围，无 Snoop Filter、DMA 或 CXL 设备 |

[共同启动脚本](configs/example/mesi_ex_cpu.py) 显式启用 O3 失效通知，将原生 L1/L2 的 TreePLRU 改为 LRU，原生 L2 每周期转换上限由 4 调到 32，`to_l1_latency` 由 1 调到 2。保留各协议原有的数据路径。Ex 的 Home 与内存目录通过直连队列通信，原生 L2 与内存目录通过 Crossbar 通信。后端的排队和传输时延会影响总耗时。两套设计的 LLC 命中事件对授权升级、转发和 victim 数据的定义不同，因此不直接比较命中率。

- 使用 `--snapshot-roi` 在 workbegin 和 workend 导出累计计数并相减。gem5 v23.1 的 SimpleNetwork `Switch::resetStats()` 不清空全部 throttle 计数，直接使用 reset 后的网络总数会混入预热。退出时的第三段统计不参与性能计算。计时标记不排空在途请求，也不强制回写。
- `messages` 统计私有 L1 实际消费的探测和响应，加上 LLC 消费的私有层请求、响应及 unblock。原生 LLC 的响应队列还承载目录回复，扣除 `Mem_Data` 和 `Mem_Ack`，并检查没有 `MEM_Inv`。核间直供在目的端计一次，多播按接收副本计。排除 L0 与 L1 的内部通信和 LLC 与内存目录的通信。
- `inv`、`fwd_gets`、`fwd_getx` 只计真正弹出探测消息的 L1 转换，三者之和必须等于探测队列的消费数。失效包含 LLC 替换回收和接收方已经处于 I 的请求。`llc_replacements_sending_inv` 是触发失效的原生 LLC 替换事务数，一次可能有多个目的端。
- `l1_in_bytes`、`l1_out_bytes` 分别取私有 L1 叶交换机面向控制器和面向中心的输出字节。每包 8 B 控制开销，携带数据时再加 64 B。核间直供会经过两个私有端口，两列不可相加当作唯一传输量。DRAM 只计内存接口的实际读写字节。

### 两套协议的实测差异

[交互对照报告](results/o3-comparison.html)可切换核心数和流量指标。[逐次结果](results/o3-comparison.csv)包含所有 32 次运行的计时、校验和、程序 SHA-256、端口字节、消息分类及 DRAM 读写量。每种配置测量一次。下表给出 8 核结果，箭头两侧依次为原生和 Ex。变化量均以原生为分母。

| 负载 | 并行区间耗时（µs） | 耗时变化 | 核心侧消息数 | 失效请求数 | L1 发出字节变化 | DRAM 读写变化 |
|---|---:|---:|---:|---:|---:|---:|
| Black-Scholes | 311.594 → 391.188 | +25.5% | 35,599 → 58,943 | 1,385 → 15 | +275.3% | +4567.7% |
| 稠密 LU | 174.000 → 171.552 | −1.4% | 64,649 → 72,098 | 1,201 → 488 | +22.1% | −19.3% |
| 基数排序 | 416.667 → 319.360 | −23.4% | 279,792 → 259,479 | 9,290 → 634 | +2.5% | −85.3% |
| 二维 Jacobi | 97.070 → 56.956 | −41.3% | 40,094 → 26,450 | 7,434 → 75 | −2.3% | −83.4% |

- **Jacobi 和基数排序**受益最明显。原生 LLC 分别有 6,528 和 7,738 次替换触发失效。Ex 只在共享 L2 存储私有层已交出的行，淘汰这些行无需收回私有副本。这两项的 DRAM 流量都减少了八成以上。基数排序的转发 GETX 从 209 次增至 2,464 次，仍有大量跨核写权限转移。
- **Black-Scholes** 的原生 DRAM 基数很小，读写合计仅 12,096 B，Ex 为 564,608 B。Ex 在 [S 状态处理 GetS](ruby/protocol/MESI_Ex-L2cache.sm) 时向内存读取数据，8 核共有 9,210 次。原生可直接在共享 L2 提供这些共享行。另一个开销来自 [L1 的 PUTX](ruby/protocol/MESI_Ex-L1cache.sm)，Ex 连干净行也携带完整数据，8 核整行 PUTX 从 1,097 个增至 11,307 个。
- **LU** 的耗时差异较小。Ex 减少了 DRAM 写入和失效，但解除阻塞消息从 11,424 条增加到 14,694 条。四项的失效都变少了，只有 Jacobi 和基数排序的核心侧总消息数随之下降。

32 组的客体检查均为 `errors=0`，每个负载跨协议和核数的校验和一致。Ex 的 16 组计时、指令数和 DRAM 读写量与此前的独立运行一致。两侧 2、4、8 核的六组竞争测试都通过。原生 8 核额外重放一次，24 次 L0 提前失败的 SC 均匹配同一时刻、核心和缓存行的失败回调，重放与原运行退出时刻相同。

原生 v23.1 的 L0 在 I 状态提前拒绝 SC 时仍把缓存条目的数据块作为引用传入回调。条目缺失且有同址请求合并时，这一路径值得单独审查。四项基准各核数的计时区间内均未观察到 `I.Failed_SC`，原生 8 核基数排序在 workend 后记录到一次。保留原生状态机，以上测试覆盖指定输入和执行时序，未穷尽并发交错。

## 普通内存的共享副本转发

在 MESI_Ex 的普通内存或 CXL 模式下加 `--shared-c2c` 可开启 Cache-to-Cache Transfer。单 Socket 默认关闭，双 Socket 默认开启。两种 Ex 使用同一个可执行文件、同样的排他式 LLC 和全映射目录，区别仅在于 `S + GetS` 的供数路径。原来的独占持有者转发和写权限升级流程不变。

1. [Home](ruby/protocol/MESI_Ex-L2cache.sm) 在 S 状态收到新的共享读，断言请求者尚未持有副本，从目录中的共享者选编号最小的一个，单播 `ReadShared` 探测并进入 `SharedFwd`。选择固定供数核使重放确定，也可能使流量集中到低编号核心。
2. [供数 L1](ruby/protocol/MESI_Ex-L1cache.sm) 将整行以干净的 `DATA` 直接发送给请求者，保留自身状态和 L0 副本。等待写权限的 SM 仍能提供旧的已提交值。若副本正在淘汰，L1 从等待 PUTX 确认的 TBE 取数。共享副本不能静默丢弃，这是转发路径成立的前提。
3. 请求者安装数据后向 Home 发送 `UNBLOCK`。Home 将新共享者加入目录，回到 S 并唤醒同址请求。在此之前不批准写升级，也不确认供数者的 PUTX。整个过程不向内存取数，不在 L2 分配数据行。

### 复现实验

```bash
JOBS=4 ./tools/build riscv
JOBS=4 ./tools/build native
python3 tests/compare.py --with-c2c --jobs 4
python3 tests/compare.py --with-c2c --analyze-only
```

已有上节两组完整的原始仿真目录时，可用 `python3 tests/compare.py --with-c2c --reuse-baselines --jobs 4` 仅补跑优化组。脚本读取所有组的原始配置、日志和统计，核对客体 ELF 的 SHA-256、输入、校验和、线程和硬件参数。输出在 `.build/comparison/summary-c2c.csv` 和 `.build/comparison/summary-c2c.html`。可单独执行 `python3 tests/c2c_regression.py` 重跑两项转发跟踪。

核心侧消息数包含新增加的 `ReadShared` 探测和核间直供的数据包，原有 `fwd_gets` 只计独占持有者降级。每次共享读分别记录 Home 发起（`c2c_issued`）、发送方供数（`c2c_hits`）和 Home 收到安装确认（`c2c_installed`）。`c2c_tbe_hits` 和 `c2c_upgrade_hits` 是供数次数的子集。计时边界允许在途请求，脚本在退出时另行核对全程三项总数相同，并检查 `S.GetS` 访存次数为零。

### 共享副本转发实测

[三方交互报告](results/o3-c2c.html)与[逐组数据](results/o3-c2c.csv)包含原生、优化前 Ex、启用 C2C 的 Ex 三组结果。此次补跑 16 组 C2C，复用并重新核对前次的 32 组基线。两组 Ex 的实际配置除实验输出路径和 C2C 开关外逐项相同。另用新构建关闭转发复跑四核 LU，计算结果、计时和流量等 25 项与原 Ex 一致。

以下为 8 核并行区间。每项测量一次，百分比均相对优化前 Ex。

| 负载 | 原生 µs | Ex µs | C2C µs | 耗时变化 | 核心侧消息变化 | L1 发出字节变化 | DRAM 读写变化 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Black-Scholes | 311.594 | 391.188 | 322.858 | −17.47% | +18.44% | +66.39% | −98.41% |
| 稠密 LU | 174.000 | 171.552 | 167.382 | −2.43% | +4.68% | +18.82% | −61.95% |
| 基数排序 | 416.667 | 319.360 | 316.623 | −0.86% | +0.11% | +0.73% | −9.66% |
| 二维 Jacobi | 97.070 | 56.956 | 53.103 | −6.76% | +1.93% | +9.22% | −35.30% |

Black-Scholes 的 DRAM 读写量从 564,608 B 降到 8,960 B，与原生的耗时差距从 25.54% 降至 3.61%。传输开销转向私有缓存之间。8 核下有 9,423 次共享供数，私有 L1 发出的字节从 1,063,416 B 增至 1,769,400 B。此次保留了 Ex 整行 PUTX 策略。基数排序只有 511 次共享供数，整体收益较小。各负载速度变化还受到同步、访问顺序以及在途请求的影响。

四个单核实验的计时和所有流量指标与原 Ex 一致。双核基数排序只在 workend 后出现了 4 次共享转发。16 组 C2C 全程共 35,994 次共享转发，逐组核对发起、供数、安装确认总数相等。并行区间供数 34,476 次，其中 73 次来自淘汰缓冲，`S + GetS` 走内存的次数为零。原生 8 核和 C2C 4 核基数排序在计时结束后各有一次 `I.Failed_SC`，计时段均未出现。Ex 的失败 SC 使用独立占位数据，后续同址请求重新发往 Ruby。

三组共 48 次计算结果校验和 9 次多核竞争测试通过。[四核 O3 定向测试](tests/cpu/c2c.c)覆盖 128 个版本、384 次完整缓存行校验。另用 8 个请求端口、小容量缓存和随机队列延迟完成 8,169 次访问。[协议跟踪检查](tests/c2c_regression.py)逐地址验证这两项测试中的 2,349 次共享转发都有唯一供数方、不同的接收方和一次安装确认，期间没有同址目录访存。覆盖等待写授权的 SM 供数 34 次、正在淘汰的 M_I 供数 1 次。测试没有穷举所有并发时序。

## 先验证普通内存

[单端口访问序列](tests/hierarchy.trace) 向 `0x1000` 写入 `deadbeeffeedface`，再用同组地址逐级替换这条缓存行。测试检查每次读回值及发生替换、命中和写回的顺序。默认测试参数为 1 GHz、64 字节缓存行、L0D 128 B 直接映射、L1 256 B 两路、L2 512 B 四路、SimpleMemory。以下为相同主机序列的实测周期数，CXL 模式下设备没有主动发起访问。

| 对 `0x1000` 的操作 | local | cxl（单向 20 周期） |
|---|---:|---:|
| 首次写入，三级未命中 | 55 | 95 |
| 读命中 L0 | 1 | 1 |
| 读命中 L1 | 5 | 5 |
| 读命中 L2 | 25 | 25 |
| 脏行写回后重新读内存 | 59 | 99 |

可在 `.build/regression/local-hierarchy/` 查看 `config.ini` 和 `protocol.trace`。本地模式下 `use_cxl=false`，Home 的两条队列直接接到 Directory，拓扑中没有 Snoop Filter、DMA 控制器或 DMASequencer。目标行先经历 `PutLast O>V`，再经历 `GetS V>Grant`，命中 L2 时没有向内存取数。整个测试产生 12 次取数和 1 次脏写回，干净行淘汰不访问内存。

`local-large` 用例改用 32 KiB 八路 L0D、256 KiB 八路 L1、2 MiB 十六路 L2 和 DDR3。它按组索引构造冲突地址，验证同样的三级命中、淘汰和脏数据读回。生成的访问文件保存在 `.build/regression/local-large.trace`。

## 数据路径

```text
RubySequencer → L0 I/D → private L1 → Home + exclusive L2
                                          │
          local ┌─────────────────────────┴──────────────┐ cxl
                │                               CXL.mem + BI
                │                                        ↕
                │                        Device DMA → I/S/A snoop filter
                │                                        │
                └──────────→ Directory memory port ←──────┘
                                       ↕
                               SimpleMemory / DRAM
```

- [协议入口](ruby/protocol/MESI_Ex.slicc) 使用基于 v23.1 改造的 [L0 前端](ruby/protocol/MESI_Ex-L0cache.sm)，复用原有 DMA 控制器。[私有 L1](ruby/protocol/MESI_Ex-L1cache.sm) 在换出或响应探测前先向 L0 取回最新数据。私有缓存间可以直接传数。
- [主机 Home Agent](ruby/protocol/MESI_Ex-L2cache.sm) 在同一个控制器内使用独立的全映射目录和有限容量的排他式 L2 数据阵列。目录记录独占持有者或共享者集合。最后一个私有副本被替换时才将数据移入 L2。L2 命中后移走数据，保留目录信息。独占状态允许 E 到 M 的静默写。
- [后端配置](configs/ruby/MESI_Ex.py) 在本地模式下将 Home 的原生 `MemoryMsg` 直接送到 [Directory](ruby/protocol/MESI_Ex-dir.sm)。共享行升级在主机确认失效后即可完成。干净行降级或淘汰不需要写回，脏行降级和淘汰等待内存确认。
- 混合模式同时启用图中的两条路径。Home 对本地请求使用独立双向队列，CXL 请求通过链路和设备过滤器。两者共用同一个 Directory 内存接口，IOXBar 按物理地址选择内存端口。LLC 淘汰和应答都按各自地址选路。设备目录仅覆盖 CXL 区间。

### CXL 模式

#### 共享转发与 BI 交叉

打开 `--shared-c2c` 后，Home 从 S 态持有者中选择一个供数方，让它通过片上互连把干净的 64 B 缓存行直接交给新读者。设备 SF 保留 S，主机无须发送 MemRdShared。若转发期间收到 BI，Home 进入 `SharedFwdBI`，等新读者发回 UNBLOCK 后先登记它，再向完整持有者集合发失效。最后一个确认到达后才能回复设备。同址的升级和换出在此期间不能取得访问权。共享转发没有依赖 SF 的主机请求，此时返回 Retry 会令 SF 等待一笔不会到达的请求。

[交互对比报告](results/cxl-c2c.html) · [逐组结果](results/cxl-c2c.csv) · [配对测试与逐行检查](tests/cxl_c2c.py)

25 对测试使用相同的 NULL_MESI_Ex 构建，逐对校验配置和访问序列。9 组长压力测试合计仿真周期减少 13.22%，CXL 双向逻辑消息减少 12.40%，CXL 数据载荷减少 13.59%，主机片上消息增加 2.40%。整个测试集包含 11,674 次共享转发，其中 555 次与 BI 交叉。所有交叉均核对了新读者和供数方的失效及最后一个确认。结果适用于单个设备请求端口与 8 个合成主机端口，不能直接换算为 O3 应用加速比。

```sh
./tools/build null
./tools/run --memory-mode cxl --shared-c2c -n 8 --access-trace "$PWD/tests/cxl/bi_forward.trace"
python3 tests/cxl_c2c.py --jobs 4
python3 tests/cxl_c2c.py --analyze-only
```

结果保存在 `.build/cxl-c2c/comparison.html` 和 `.build/cxl-c2c/comparison.csv`。耗时取测试器完成时的 tick。随后两组均继续运行 2,000,000 ticks，核对尾部确认与队列收发。CXL 逻辑消息按两个有序方向实际消费数求和，载荷只统计整行数据。片上消息按主机各私有缓存和 Home 的接收端统计，向多个目标发出的失效按送达份数计。模型未加入真实 CXL 帧开销。

#### 设备侧权限

- [设备侧过滤器](ruby/protocol/MESI_Ex-sf.sm) 跟踪主机权限，按行协调主机事务和设备访问。设备端口连接 DMASequencer。Directory 把设备发起的访问交给过滤器，把获准的内存操作送到 gem5 的实际内存端口。
- [链路消息](ruby/protocol/MESI_Ex-msg.sm) 使用两个独立方向的有序 MessageBuffer。若主机只等私有缓存确认安装，Home 会在 `GrantBI` 或 `GrantSBI` 暂存 BI，安装后直接召回。若主机仍依赖 SF，Retry 让这笔主机操作先通过。成功失效并完成必要写回后，`BI_Ready` 为发起召回的设备保留访问权，设备操作完成后再放行同址主机请求。详见 [BI 仲裁验证与前后对照](results/cxl-bi.md)。

| 过滤器状态 | 主机可能保留的副本 | 设备读 | 设备写 |
|---|---|---|---|
| I | 无 | 直接读内存 | 直接写内存 |
| S | 只读且干净 | 直接读，保留共享副本 | 等所有共享副本失效后写 |
| A | 可能持有最新脏数据 | 召回主机数据并失效，再读 | 召回并提交整行，再写指定字节 |

A 状态采取保守策略，即使设备只读也会失效主机副本。设备局部写必须等待召回的整行写回完成，避免覆盖其他字节。主机从独占降为共享时，目录同时等待新共享者安装数据和设备内存完成写回。

## 实验和追踪

```bash
OUTDIR=m5out/parallel ./tools/run -n 4 --rounds 100 --seed 42 --randomize
OUTDIR=m5out/dram ./tools/run --memory-mode local --mem-type DDR3_1600_8x8
OUTDIR=m5out/short ./tools/run --memory-mode cxl --cxl-latency 5
OUTDIR=m5out/cxl-dram ./tools/run --memory-mode cxl --mem-type DDR3_1600_8x8 --cxl-rate 2
```

| 参数 | 默认值 | 含义 |
|---|---|---|
| `--memory-mode` | `local` | 选择 `local` 或 `cxl`。本地模式拒绝包含 `dev` 的访问文件 |
| `--mem-type` | `SimpleMemory` | 两种模式均可选择具体 DRAM，例如 `DDR3_1600_8x8` |
| `-n` | 2 | 主机请求端口数。CXL 内置测试至少需要两个，其余可用一个 |
| `--cxl-latency` | 20 | 仅 CXL 模式生效，每个方向的链路延迟，单位为 Ruby 周期 |
| `--cxl-rate` | 1 | 仅 CXL 模式生效，每个方向每周期最多出队的消息数，控制和数据消息均计一次 |
| `--rounds` | 0 | 追加的并发批次数，轮换同一行竞争与多行并行 |
| `--seed` | 1 | 测试地址及操作的随机种子 |
| `--randomize` | 关闭 | 启用 Ruby 随机延迟，保持 CXL 链路配置不变 |
| `--access-trace` | 无 | 用用户访问文件替换内置负载 |
| `--stream-trace` | 无 | 同一批中允许每端口有多条操作，各端口收到响应后独立按序继续，批间仍同步 |
| `--shared-c2c` | 关闭 | 普通内存和 CXL 模式均可使用共享读转发 |
| `--settle-ticks` | 0 | 在最后一次已检查的访问完成后继续运行指定的 ticks 以观察尾部消息 |

每次运行默认写入 `m5out/`。用不同的 `OUTDIR` 保留多次实验。`protocol.trace` 记录逐地址状态变迁，`stats.txt` 包含控制器事件和状态计数，`config.ini` 记录仿真参数。观察 `SnoopFilter_Controller.BI_A.BIRspData`、`BI_S.BIRspI` 和 `L2Cache_Controller.RecallS.LastAck` 可以区分带数据的召回、干净共享失效和最后一个失效确认。被阻塞后重放的事件可能计数多次。

[自定义访问示例](tests/partial.trace) 每行包含批次号、端口、操作、地址和十六进制数据。批次递增，同批不同端口并发执行，后一批等待前一批全部完成。端口为 `h0`、`h1` 等或 `dev`。写操作给出写入值，读操作给出期望值，均按内存地址递增排列。每次访问支持 1 至 64 字节，跨行请求需拆开。例如下面的设备写只更新主机脏行的中间两个字节。

```text
0 h0  W 0x1000 deadbeef
1 dev W 0x1001 1122
2 h1  R 0x1000 de1122ef
```

## 验证范围

运行 `python3 tests/cxl_audit.py` 可检查 BI 交叉、局部写和失效确认。运行 `python3 tests/cxl_pressure.py` 和 `python3 tests/cxl_pressure.py --streams` 分别检查逐轮同步和各端口独立发请求时的同址竞争。结果和对照流程见 [CXL BI 报告](results/cxl-bi.md)。

[回归测试](tests/regression.py) 默认先执行本地测试，再执行 CXL 测试并比较两种模式的访问延迟。可用 `--memory-mode local` 或 `--memory-mode cxl` 单独运行。两组均检查拓扑、读回值、关键状态转换、并发失效与写回、DDR3 后端和原生 Ruby Random Tester。结果按用例写到 `.build/regression/`。本地模式忽略 CXL 链路参数。CXL 单向时延从 5 增至 20 周期时，回归要求首次冷访问增加 30 周期。

模型使用 64 字节缓存行，每个 Socket 一个主机 Home Agent。合成测试一次使用一个物理区间，RISC-V CPU 入口还支持两个相邻的物理区间。CPU 入口执行真实 RISC-V 用户态指令，由 gem5 仿真系统调用，不启动 Linux 内核。设备过滤器采用完整目录，未模拟容量替换。主动设备使用单端口，支持最多 16 条不同缓存行的并发 DMA，每条缓存行最多一笔未完成请求。模型没有实现 PCIe 枚举、CXL.io、CXL.cache、HDM 解码、多主机交换、链路 flit/credit 或协议一致性认证。链路参数用于可控实验，未使用真实硬件标定。
