# 双 Socket 的 MESI_Ex 协议审查

[逐项计数](numa-protocol-audit.csv) · [回放脚本](../tests/numa_protocol_audit.py) · [原双路实验](o3-numa.md) · [定向一致性测试](numa.md)

**先处理读降级和写权限的正确性验证，再研究缓存行应留在哪一路。** 在这组固定工作负载下，Radix 跨路字节中有 72.09% 来自同一个核交回脏行、随后又从远端 LLC 取回同一行的两个数据包。减少干净行淘汰报文对这部分作用很小。这个比例描述现有路径，不能当作更改设计后的节省比例。

本次审阅 gem5 v23.1.0.0 的 [CHI](https://www.gem5.org/documentation/general_docs/ruby/CHI/) 和 [MOESI_CMP_directory](https://www.gem5.org/documentation/general_docs/ruby/MOESI_CMP_directory/) 状态机及默认配置。源码链接固定到提交 `bae34876780dfb2bc22b9151bfda1d39ee80cfb1`。**实测仅覆盖本项目 MESI_Ex**，没有跑 CHI、MOESI 的双路性能对比，也没有对照某台真实机器的逐周期轨迹。本轮没有更改模拟器或协议状态机。

## 1. 三套模型的对照边界

| 项目 | CHI（gem5 实现） | MOESI_CMP_directory | 本项目 MESI_Ex |
|---|---|---|---|
| 地址和层次 | 请求节点、Home、内存节点分离，可配置多级缓存。示例在各内存段中交织 Home | L1、L2 和目录。[L2 维护内部持有者][mo-directory]，上层目录记录 Owner 和 Sharers。默认同一地址只选一个 L2 | L0I/D 和统一 L1 私有，L2 是排他式 LLC。按物理区间把全映射目录、LLC 数据和内存控制器绑定到同一路 |
| 共享读 | 可由 Home 或指定缓存供数，[直接转发][chi-forward]可同时给 Home 探测响应、给请求者数据，按路径等完成确认 | L2 可找本组共享者。[全局 S + GETS][mo-concurrent] 可读内存，[O + GETS][mo-owned] 转给 Owner。部分读请求允许重叠 | 首次从唯一持有者降级，后续 S + GetS 由一个共享者供数，每行等 Installed 再接受下一次冲突请求 |
| 脏共享 | 配置允许时由一个缓存持有 Shared Dirty 责任，也可将脏数据交回 Home | Owned 可与共享副本共存。L1 的 M + Fwd_GETS 可进入 O，MM + Fwd_GETS 却可迁移排他权 | Home.O 仅表示唯一的 E/M 私有持有者。脏行转共享时写回，稳定 S 依赖内存最新。V / VS 表示数据仅在 LLC |
| 写权限 | 区分缺数据的 ReadUnique、已有副本的 CleanUnique 和失效后的重新取数 | 有 Owner 时可同时转发和失效。全局 S + GETX 可并行发内存读和失效 | 有副本时等其他持有者失效后授权。无副本时先收齐 ACK 再发读，普通写和 SC 失去副本时处理不同 |
| 淘汰 | 非 Home 的共享干净行可发 Evict，独占干净行可发 WriteEvictFull，脏行走 WriteBackFull 等路径 | 先通知，保留临时副本，根据 WB_ACK 或 WB_ACK_DATA 决定是否送数据 | 私有 L1 淘汰总是携带整行。Home 在还有共享者时仅删记录，最后一份装入 LLC |
| 资源与前进性 | 请求、替换和探测有独立的事务资源及重试机制。目录也有理想化部分 | 事务表和本地理想目录并存，回写重试代码里有死锁风险注释 | 私有层有事务表，Home 的在途状态直接存在全映射目录。请求队列未限容量，缓存阵列冲突停顿关闭 |

**不能直接用两个 bank 代替双路。** [CHI 的 Home 映射][chi-map] 和 [MOESI 的 L2 映射][mo-map] 都要核对。默认编号不代表 Socket 归属。若将来做等配置比较，需要逐 PA 验证请求者、Home、数据位置、内存节点和真实跨路端口，并解释额外一级缓存或节点的时延。MOESI 全局目录支持多持有者，不代表默认运行会触发两个 LLC 持有同一行。

[CHI 示例 Home][chi-config] 开启直接缓存及内存传输、允许共享脏态，并为请求与替换各设 32 项。该数值只是仿真配置。可借鉴其[缓存阵列资源检查][chi-resources]和[访问延迟建模][chi-timing]，实际端口数与延迟仍需校准。

**硬件参照。** [Intel 对某代 Xeon Scalable 的公开说明](https://www.intel.com/content/www/us/en/developer/articles/technical/xeon-processor-scalable-family-technical-overview.html) 描述了分布式一致性代理、目录缓存、非包含式 LLC 和基于再利用预期的插入。它表明内存归属、目录查询和末级数据存放可以分别建模。非包含与严格排他有不同约束。CPU 侧副本跟踪也不同于本项目的 CXL 设备 Snoop Filter。这里未把某款 Xeon、EPYC 或 Arm 芯片的做法当成 RISC-V 的要求。

## 2. 四个程序的逐行回放

沿用 2 × 4 核 RiscvO3CPU、1 GHz、64 B 行、每核 4 KiB L0I + 4 KiB L0D 和 8 KiB L1、每路 32 KiB LLC + 64 MiB DDR3、跨路每方向 16 B/周期和 20 周期传播延迟。SE 单进程 8 线程，工作区前后两半分布在两个节点，普通分配在节点 0。关闭 CXL、DMA 和设备 Snoop Filter。容量很小，目标是暴露状态机行为。

### 2.1 只读共享会触发额外失效

| 程序 | O + GetS | 原 L0 的 E→I / M→I | 其中读者跨路的失效 | 原核随后从 L1 重填 | S + GetS 跨路供数 | 其中请求侧有稳定共享候选 |
|---|---:|---:|---:|---:|---:|---:|
| Black-Scholes | 119 | 84 / 16 | 26 | 76 | 1,727 | 1,624 |
| LU | 429 | 245 / 120 | 263 | 291 | 1,691 | 1,573 |
| Radix | 594 | 37 / 238 | 151 | 36 | 370 | 300 |
| Jacobi | 303 | 52 / 176 | 28 | 47 | 323 | 242 |

**第一次共享。** 1,445 次 O + GetS 中，有 968 次原核 L0 从 E 或 M 失效，原核仍可在私有 L1 留下共享副本。其中 450 次在计时段内观察到原核从同一份 L1 副本重填。计数要求在同一地址上匹配原持有者、InvElse 与后续 Fwd_GETS，重填要求 L1 在离开 SS 时发生 Load→S。没有将 L0 的容量替换算作被动失效。

例如 Jacobi 的 PA `0x6cc0`，核 7 读指令，核 0 的 L0 从 E 到 I，核 0 的 L1 从 EE 到 SS，最后核 7 取得共享数据。这条路径沿袭了[原生三级私有层][native-probe]。现有 [L1 处理](../ruby/protocol/MESI_Ex-L1cache.sm#L356)将只读探测转成 INV_ELSE，尽管 [L0](../ruby/protocol/MESI_Ex-L0cache.sm#L979) 已有读降级分支。此处是保守的副本管理，不能由失效本身断言读错。

**已有共享者。** 四组 11,626 次 S + GetS 中，10,807 次由节点 0 供数。实际跨路供数 4,111 次，其中 3,739 次（90.95%）在 Home 作决定时，请求侧已有目录中登记且私有 L1 为 S 或 SS 的候选。Jacobi 的 `0x2900` 在核 4 收到副本后，核 5 仍由核 0 供数。节点 0 还承载代码和普通分配，不能把全部不平衡归因于编号。候选在探测到达前可能淘汰，Home 也未必能直接看到各 L1 的即时状态。

[Ex 供数选择](../ruby/protocol/MESI_Ex-L2cache.sm#L354)、[CHI 的一个转发分支][chi-donor]、[MOESI 的局部共享分支][mo-donor] 都有按最小编号选取的实现。真实设计可选指定转发者、轮转或按拓扑选取。用现有持有者位图按路筛选可以实现，直接读取所有核的瞬时私有状态会引入硬件没有的全局信息。应把 Home 到供数者的探测和供数者到请求者的数据分别计费，不能把 90.95% 当作可消除的流量。

### 2.2 跨路 PUTX 的主要代价

| 程序 | 跨路 PUTX | 唯一持有者交回且带脏标记 | Home 仍有其他共享者 | 原核在窗口内取回同一脏行 | 两个数据包占双向全部字节 |
|---|---:|---:|---:|---:|---:|
| Black-Scholes | 4,124 | 1,873 | 2,247 | 1,870 | 39.86% |
| LU | 6,326 | 4,966 | 1,181 | 4,843 | 58.75% |
| Radix | 23,303 | 22,785 | 476 | 20,709 | 72.09% |
| Jacobi | 2,089 | 1,446 | 431 | 1,151 | 40.86% |

两列 Home 处理方式未覆盖所有 PUTX。其余包括干净独占行、最后一个共享者和过时的淘汰请求。抓取跨路消息的 Dirty 标记，再按同一 PA、同一发起者匹配 [Home 的处理与 WB_ACK](../ruby/protocol/MESI_Ex-L2cache.sm#L521)。只有 O→V 且 Dirty=1 才归入表中脏行。共享副本可能携带历史脏标记，Home 向 S 降级时已安排回写。不能只看发送端的 Dirty 位。

计算往返比例时，要求该行下一次离开 V 是原核发起的 V→Grant，并在计时段结束前收到数据。每对包含一个跨路 PUTX 和一个返回原核的数据包，各 72 B。Radix 的 20,709 对均属于工作数组，其中 20,282 对由原核再次请求写权限。合计 2,982,096 B，分母为双向链路总计 4,136,480 B，未把请求或确认额外算入分子。这些是同核重复取回，不能一概解释为核间争写。若改变 LLC 容量、组映射、数据放置或协议，淘汰序列也会变化。

**工程含义。** 当前 [L1 淘汰](../ruby/protocol/MESI_Ex-L1cache.sm#L609)将整行发给地址对应的远端 Home，即便接下来还是同一核用它。应先做扩大私有缓存、调整地址冲突和保持总容量不变的分路存储对照。若数据保留在淘汰方 Socket 的 LLC，全局 Home 必须记录实际数据所在路和唯一回写责任方，处理远端读、写、召回及二次淘汰。仅改地址映射或把消息长度改为 8 B 会遗漏真实数据传输。

### 2.3 写权限和脏数据责任

| 程序 | S 多方竞争中写者已有副本 | 写者无副本，最后 ACK 后才读内存 | O + GetS 触发写回 | Home 0 / 1 瞬时忙行峰值 |
|---|---:|---:|---:|---:|
| Black-Scholes | 0 | 6 | 39 | 20 / 6 |
| LU | 90 | 5 | 402 | 17 / 9 |
| Radix | 127 | 311 | 558 | 17 / 23 |
| Jacobi | 6 | 16 | 248 | 21 / 13 |

前两列只统计 S→Upgrade，排除唯一共享者本地升级。338 个无副本写者全部沿 [Upgrade + LastAck → Fill](../ruby/protocol/MESI_Ex-L2cache.sm#L618) 再发读。这里的读发生在内存控制器一侧，写队列可能直接供数。[原实验的 DRAM 突发统计](o3-numa.md)另列。峰值按每个 Home 进入和退出瞬态的物理行数计算，不能直接换算为真实芯片所需的事务表容量。

- **取数与写授权分离。** [CHI ReadUnique][chi-ru] 仅在满足条件时允许单个上游副本直转。多个干净副本可请求返回数据给 Home。[CleanUnique][chi-cu] 区分已有副本和过时升级。[MOESI 全局目录][mo-getx] 的 S + GETX 可同时发内存读与失效。Ex 可以先保留现有串行路径作为参照，再测并行取数或指定返回数据。无副本的部分写必须持有正确的旧行数据，收到数据、清空失效集合且写权有效后才能完成。
- **脏共享是可选的架构变化。** [CHI 的共享转发][chi-dirty] 可以传递脏责任。[MOESI L1][mo-owners] 的 O 是可共享的责任持有者。Ex 的 O 表示唯一私有持有者，不能照搬同名字母。现有 1,247 次脏降级写回支撑稳定 S 可直接读内存的假设。若增加 Owned，必须改变 S 路径、清退、Owner 转移和回写顺序，在所有时刻能定位最新数据，禁止从过期内存完成读。
- **按需淘汰。** 参考 [CHI 的替换分支][chi-repl] 与 [MOESI 的回写握手][mo-wb]。共享淘汰可先发控制消息并保留临时数据，Home 确认仍有其他副本后才允许释放。若撤走的是最后一份，则按 LLC 插入策略取回数据或确认可从最新内存重取。MOESI 在 [L2 无数据时也可能要求上送数据][mo-drop]，其 NACK 重试处还有潜在死锁注释。不能机械移植。

## 3. 正确性风险与建议顺序

**P0 先锁定数据与权限约束。** 本轮没有观察到错误值、双写权限或未完成的普通 timing 事务。检查覆盖所有被记录的物理行、握手、端口和最终状态，程序自行校验计算结果。它没有独立核对每次 CPU Load 的数据版本。以下两类问题需专门验证。

1. **LR/SC 与失效。** [Sequencer 的淘汰回调][sequencer] 会清除保留。本项目为规避错误路径 LR 重新建立保留而采用[保守的非推测 LR](../tools/riscv-llsc.patch)。单次 SC 因干扰而失败并不能证明违反 ISA。依照 [RISC-V 原子扩展对受约束循环的前进性规定](https://docs.riscv.org/reference/isa/v20240411/_attachments/riscv-unprivileged.pdf#page=92)，在提供 eventuality 保证的区域中，单纯的远端读不能让符合约束的 LR/SC 循环永久无法前进。增加同址 LR→远端只读→SC、LR→远端覆盖写→SC、无关行冲突、相同保留集与不同保留集、错误路径 LR、多个写者和多轮压力用例。验证远端介入写后旧 SC 必须失败，失败不写数据，普通写丢失权限可以重取。记录每核成功数、最长等待和重试分布。
2. **在途数据的功能读取。** 静态审查发现两个待验证窗口。L0 脏替换后至 L1 消费 PUTX 之前，L1 可能仍有旧数据。另一个窗口从 LLC 的 V→Retire 释放数据开始，到后端接收写回为止。[Home 的功能查询](../ruby/protocol/MESI_Ex-L2cache.sm#L144)只看当前 LLC，[内存后端](../ruby/protocol/MESI_Ex-dir.sm#L57)报告 Backing_Store，[Ruby 功能读取][functional]有直接读取缓存或后端的路径，[内存查询][memfunc]优先查后端的内存请求队列。需在这两个窗口注入 SE 或调试器功能读，比较数据版本并与普通 timing 读对照。本轮未注入此类读，不能判定已有错误结果。

**P1 保持当前协议语义，逐项替换并回归。**

| 试验 | 改动边界 | 必须验证 |
|---|---|---|
| L0 保留共享副本 | 给只读探测独立降级事件，同步更改 L1 临时状态、脏数据采集和确认 | 原持有核不再能写，L0/L1 包含关系成立。并发替换、再写、同址升级和 LR/SC 均能收敛 |
| 共享者选择 | 比较最低编号、分路优先、轮转，同路无候选时回退 | 与 PUTX、SM 和在途供数竞争时仅一份有效交付，确认前不提前释放。交换核编号和地址归属复测偏置 |
| 写缺失取数 | 区分有数据升级和无数据写缺失，用独立的数据到达标志与 ACK 集合 | 数据先到、ACK 先到、重复 ACK、过时回复、失效交叉。普通写重取和失败 SC 分离 |
| 有限事务与队列 | 先限 Home 在途数，再限消息缓冲与端口，最后引入目录容量 | 满表仍能接收释放资源的回复、探测与回写。逐级增加背压、延迟和随机交错，检查死锁、饥饿及请求丢失 |

[CHI 事务表][chi-tbe]分别建模请求、替换和探测，[入口分配][chi-retry]和[释放后预留资源][chi-credit]可参考 [Arm CHI 的重试机制](https://developer.arm.com/Additional%20Resources/Video%20Tutorials/AMBA%20CHI%20-%20Request%20Retry)。Ex 的 Home 虽在配置里显示通用的 number_of_TBEs 参数，状态机直接用每行 DirEntry 保存事务，未用独立的有限表实施准入控制。此次请求队列 buffer_size=0 在 [gem5 中代表无限容量][queue]，resourceStalls=false。直接缩小所有队列可能改变依赖关系，须先画清请求、回写、探测、响应和完成确认的依赖，保留返回通路。一个物理行始终串行时，按行匹配可以成立。若允许多笔同址事务，必须能区分代次和应答归属。

**P2 单独验证体系结构选择。** 保留严格排他、全映射目录作为可回归基线。分别验证本地 Socket 留存淘汰数据、按复用概率插入、分层目录及可选的脏共享，避免一次改变全部路径。分层目录可由全局目录记录持有路，本地代理记录核集合并聚合确认。全局层不能因本地最后副本转移、目录条目被替换或并发升级而漏掉持有者。收益须与本地代理额外查询、容量冲突和消息成本一起统计。

**P3 校准硬件和并发模型。** 确定目标处理器，再测本地与远端冷读、热共享、交替写、脏行转手、假共享、原子争用和饱和带宽。用有序依赖链量延迟，用不同并发度量排队。将同一协议的单路 8 核与双路各 4 核对齐总缓存、总通道、分配和程序。独立留出应用验证，比较延迟分布、缓存失效、控制器请求、DRAM 突发和互连字节。不同 ISA 的 PMU 事件需重新对应。还应以 RISC-V 允许结果集校验跨行内存次序，单行一致性检查不能替代 RVWMO 验证。

## 4. 复现与审查范围

已有双路基准及相同来宾 ELF 时可从第四条命令开始。已有本次跟踪时只需最后一条命令。原始跟踪在 `.build/dualbench/audit/` 下，四组合计约 1 GiB。

```bash
JOBS=6 ./tools/build native
JOBS=6 ./tools/build riscv
python3 tests/numa_compare.py --jobs=4
python3 tests/numa_protocol_audit.py --jobs=4
python3 tests/numa_protocol_audit.py --analyze-only
```

- 各程序沿用对应基线的 Ex 模拟器、来宾二进制与输入。各自核对 ELF 摘要、配置（排除输出路径）、工作区 PA、开始结束时刻、校验和及全部非宿主整数型区间统计。四组与原实验分别一致。跟踪使用 ProtocolTrace、NumaTransactions 以及两个跨路 vnet 0 缓冲的 RubyQueue 日志。
- [逐行检查器](../tests/numa.py#L279)从冷启动回放到来宾退出后 2,000 周期，检查目录和私有状态、在途失效集合、交付、安装确认及两路实际端口请求，并核对各方向 Response_Data 总数。四个运行共 5,520 个程序内物理行记录。按 Home 受理时刻统计读写事务，按跨路发出时刻统计 PUTX。两个区间边界可能存在在途事务。传输周期与模型一致不等于已校准硬件。
- Radix 的 `0x19140` 在 L0 替换与 Fwd_GETS 相遇时出现一次 MM_IL0 自循环，下一周期才在 MM→SS 真实供数。按 [L1 阻塞规则](../ruby/protocol/MESI_Ex-L1cache.sm#L1137) 修正回放器，强制同一核心收到同类型的有效重试，ReadShared 等实际消费探测的自循环仍计数。[负例测试](../tests/numa_faults.py)覆盖删除重试和替换探测类型。原有 7 组双路定向及压力实验重分析结果未变化。运行这些旧测试需先生成 `.build/numa/`，见 [README](../README.md)。
- 原生对照还存在需要验证的边界。[MOESI 目录的 M/O + GETX][mo-x] 到 MM 未见显式分配事务表项，[Exclusive_Unblock][mo-unblock] 却调用[带有效性断言的释放操作][mo-free]。应先确认跨簇映射下该状态是否可达及是否继承旧表项，再通过 debug 构建定向复现。这里仅记录静态疑点。两种原生模型都有理想化的目录和策略，不能代替实机验证。

[chi-resources]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-funcs.sm#L1451-L1483
[chi-map]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/configs/ruby/CHI_config.py#L595-L611
[mo-map]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/configs/ruby/MOESI_CMP_directory.py#L150-L186
[native-probe]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MESI_Three_Level-L1cache.sm#L334-L355
[chi-donor]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L1824-L1848
[mo-donor]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-L2cache.sm#L1314-L1326
[chi-ru]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L645-L665
[chi-cu]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L678-L725
[mo-getx]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L810-L815
[chi-dirty]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L2760-L2797
[mo-owners]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-L1cache.sm#L1045-L1124
[chi-repl]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-transitions.sm#L712-L728
[mo-wb]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-L1cache.sm#L1260-L1309
[mo-drop]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-L2cache.sm#L2609-L2638
[sequencer]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/system/Sequencer.cc#L1062-L1073
[functional]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/system/RubySystem.cc#L564-L596
[memfunc]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/slicc_interface/AbstractController.cc#L354-L361
[chi-tbe]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache.sm#L787-L810
[chi-retry]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L43-L108
[chi-credit]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-funcs.sm#L746-L763
[queue]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/network/MessageBuffer.cc#L148-L156
[mo-x]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L862-L899
[mo-unblock]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L951-L956
[mo-free]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L738-L744
[mo-concurrent]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L832-L850
[mo-owned]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-dir.sm#L890-L900
[chi-config]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/configs/ruby/CHI_config.py#L301-L336
[chi-timing]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L3644-L3682
[mo-directory]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/MOESI_CMP_directory-L2cache.sm#L192-L243
[chi-forward]: https://github.com/gem5/gem5/blob/bae34876780dfb2bc22b9151bfda1d39ee80cfb1/src/mem/ruby/protocol/chi/CHI-cache-actions.sm#L496-L507
