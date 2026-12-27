# MESI_Ex 的 CXL.mem 反向失效仲裁

> 本文记录引入 CXL 共享读转发之前的 BI 基线。后续 `--shared-c2c` 实现见 [共享转发对比](cxl-c2c.html)。

**9 组长压力测试中，单笔设备请求发生多次成功召回的次数从 735 笔降到 0。** 10,431 笔设备请求全部完成。合计 BI 尝试从 79,359 降到 7,100，Retry 从 72,314 降到 3,030。这里的合计对每种测试配置各计一次。原测量见 [修改前的审查报告](cxl-audit.md)，[完整 CSV](cxl-bi.csv) 记录了 17 组配对实验与 4 组新增的独立请求流测试。

## 仲裁规则

1. [Home](../ruby/protocol/MESI_Ex-L2cache.sm) 遇到只等私有缓存确认安装的 Grant 或 GrantS 时，消费 BI 消息并进入 GrantBI 或 GrantSBI，释放有序链路。收到 Installed 后直接进入 RecallO 或 RecallS，保留完整的持有者集合，避免在召回前放行排队的主机访问。
2. 对已经发出或仍须发出设备侧请求的瞬态，Home 返回 Retry。例如 Downgrade 仍需等原持有者返回数据，再发 MemWrShared。如果把 BI 留到降级完成，双方会互等。[设备过滤器](../ruby/protocol/MESI_Ex-sf.sm) 收到 Retry 后给该主机请求让行，即使请求尚未到达。这一判断依赖 Data、Cmp 与 BI 同方向有序，且 Home 按行串行化。
3. 收到 BIRspI 或收到带数据召回的后端写回确认后，SF 进入 BI_Ready。此时仅唤醒被阻塞的设备队列，原发起者的请求保留偏移、长度和数据。设备读收到数据或设备写收到内存确认后再唤醒其余请求。等待中的主机优先于下一笔设备请求。当前使用 DMA 控制器标识匹配发起者，依赖每个控制器每行最多一笔在途请求。

主机目录、Exclusive LLC 和设备 I/S/A 稳定态不变。普通内存路径未启用上述 BI 状态。用新旧 NULL 构建分别运行 8 个合成主机端口、1,000 轮、随机延迟、种子 42 的普通内存 C2C 用例，8,169 次操作和 1,117 次共享转发的 ProtocolTrace 逐字节相同。本轮未重新运行 RISC-V O3 benchmark。

## 设备与主机的延迟

gem5 v23.1.0.0，Ruby 1 GHz，8 个合成主机端口，1 个设备端口，64 B 行。以下是 SimpleMemory 和固定延迟下的长压力测试。每行均有 9,342 次访问，其中设备读 647 次、写 512 次。箭头左侧为修改前，右侧为修改后。延迟单位为仿真周期。

| 单向链路 | BI 尝试 | Retry | 设备 P99 | 主机 P99 | 整段仿真周期变化 |
|---:|---:|---:|---:|---:|---:|
| 1 | 35,430 → 864 | 31,502 → 183 | 892 → 237 | 792 → 533 | −34.18% |
| 5 | 5,990 → 688 | 5,651 → 251 | 614 → 257 | 537 → 548 | −1.88% |
| 20 | 2,924 → 763 | 2,597 → 348 | 927 → 332 | 760 → 751 | −4.99% |
| 80 | 2,370 → 882 | 2,043 → 521 | 2,567 → 692 | 1,919 → 1,616 | −12.01% |

设备延迟从 DMA 控制器收到请求计至 Data 或 Ack，主机延迟取 Sequencer 的 Done 周期，P99 使用最近秩。整段周期用 simTicks 除以 Ruby 时钟周期。BI 尝试包括 Retry、BIRspI 和 BIRspData。20 周期用例中 257 笔设备请求经历过重试，最多 2 次，另有 305 次 BI 在安装期间被暂存。另测了 4 组随机延迟与 1 组 DDR3。DDR3 器件额定 8 GiB，测试空间 4 MiB，只用于验证后端行为。

**设备优先会改变主机的等待时间。** 在 [12 步同址写测试](../tests/cxl/bi_contention.trace) 中，1 周期链路下的一笔设备写从 60 次 Retry、6 次成功召回、685 周期变为 0 次 Retry、1 次召回、133 周期。20 周期链路下，同一笔写从 348 降到 152 周期，但后续主机重新取得该行，下一笔设备读又需要召回。整段操作从 603 增到 693 周期，增加 14.93%。两个方向最终读出的字节均正确。9 组长压力测试的整段耗时都降低，但部分配置的主机 P99 增加。

## 正确性与进展

- [回归](../tests/regression.py) 在两种内存模式均通过，含两个 Ruby Random Tester。CXL 的冷读在单向 5 和 20 周期时分别耗时 65 和 95 周期。
- [逐事务检查](../tests/cxl_audit.py) 将请求、BI、失效确认、召回写回与 DMA 完成配对。8 个共享者失效时仍须收到 7 个 Ack 和 1 个 LastAck。检查器要求延迟处理的 BI 在安装后直接召回，每笔设备请求最多成功召回一次。13 组均通过。
- [热点压力测试](../tests/cxl_pressure.py) 的同步模式交替进行同一行的分段并发写、整行核对以及跨行访问。4 组各 2,313 次操作，主机端口每个完成 256 次，设备完成 265 次。
- 独立请求流模式使用 `--stream-trace`。初始化后 9 个端口各自访问同一行内独有的 7 字节，交错读写 256 次，收到自己的响应即可继续。最后全部端口核对完整的 64 字节，包括未修改的最后一字节。4 组各 2,314 次操作，最快端口完成 256 次时，最慢端口已完成 155 至 160 次。全部端口最终完成。该测试只在新增了独立流支持的构建运行。

所有 21 组修改后用例共检查 12,533 笔设备访问，无重复成功召回。有限轨迹无法证明任意时序下绝无饥饿。模型仍使用逻辑 Retry 和带数据召回，未实现标准 BIConflict 握手、多笔同址设备事务、CXL 下的共享 C2C 或 O3 与设备共同执行。

## 复现

当前实现可在项目根目录独立验证。详细时序位于 `.build/regression/cxl-bi/` 和 `.build/pressure/`。

```sh
./tools/build null
python3 tests/regression.py
python3 tests/cxl_audit.py
python3 tests/cxl_pressure.py
python3 tests/cxl_pressure.py --streams
```

本机保留了修改前的 NULL 二进制。若需前后比较，在完成以上命令后运行下列命令。也可将旧二进制路径替换成用原始基线快照单独构建的对应文件。[比较脚本](../tests/cxl_compare.py) 校验每对 config.ini 中的配置和完整访问序列，仅归一化输出目录路径。

```sh
python3 tests/cxl_audit.py --baseline .build/baselines/mesi-ex-before-bi.debug
python3 tests/cxl_pressure.py --baseline .build/baselines/mesi-ex-before-bi.debug
python3 tests/cxl_compare.py
cmp results/cxl-bi.csv .build/regression/cxl-bi/comparison.csv
```
