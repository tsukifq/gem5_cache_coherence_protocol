"""Generate the offline dual-socket CXL benchmark dashboard from checked CSVs."""

import csv
import json
import math
from pathlib import Path

RESULT = Path(__file__).resolve().parents[1] / "results/numa-unified-bench.csv"
WORKLOADS = ("blackscholes", "lu", "radix", "jacobi")
PLACEMENTS = ("dram", "split", "cxl")
MODES = ("clean", "idle", "dma", "bi", "read", "forward")
POLICIES = ("owned", "migrate", "selective", "lru")
IDENTITY = ("workload", "placement", "mode", "policy", "xor")
MEASURES = [
    "cycles",
    "ipc_per_core",
    "link_bytes",
    "cross_c2c",
    "cross_putx",
    "cross_wb_responses",
    "remote_reads",
    "data_remote_reads",
    "dram0_write_bursts",
    "dram1_write_bursts",
    "cxl_write_bursts",
    "cxl_reads",
    "cxl_writes",
    "home_Adopted",
    "home_OwnerPut",
    "bi_count",
    "dma_mean_cycles",
    "burst_cycles",
    "forwarded",
    "array_early_all_loads",
    "array_early_all_load_cycles",
]
SHARED_MEASURES = ["dma_count", "bi_owned", "changed_words", "updated_lines"]


def checked_rows(records, shared=False, matched=False):
    """Reject incomplete comparisons rather than plotting missing samples as zero."""
    if matched:
        expected = {(w, "dram1", "clean", "owned", 0) for w in WORKLOADS}
        fields = MEASURES
    elif shared:
        expected = {
            (w, "cxl", mode, policy, 0)
            for w in WORKLOADS
            for mode in ("shared", "shared-forward")
            for policy in POLICIES
        }
        fields = MEASURES + SHARED_MEASURES
    else:
        expected = {
            (w, p, m, "owned", 0) for w in WORKLOADS for p in PLACEMENTS for m in MODES
        }
        expected.update(
            (w, p, "bi", policy, x)
            for w in WORKLOADS
            for p, x in (("split", 0), ("cxl", 0), ("cxl", 1))
            for policy in POLICIES
        )
        fields = MEASURES
    checksums = {}
    data = []
    for src in records:
        row = {k: src[k] for k in IDENTITY}
        row["xor"] = int(row["xor"])
        key = tuple(row.values())
        if key not in expected:
            raise ValueError(f"Unexpected or duplicate benchmark run {key}")
        expected.remove(key)
        # Protect the full uint64 checksum when the browser decodes JSON.
        checksum = str(src["checksum"])
        if (
            not checksum.isdecimal()
            or checksums.setdefault(key[0], checksum) != checksum
        ):
            raise ValueError(f"Inconsistent checksum in {key}")
        row["checksum"] = checksum
        for field in fields:
            value = float(src[field])
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid {field} in {key}")
            row[field] = int(value) if value.is_integer() else value
        if not row["cycles"] or row["data_remote_reads"] > row["remote_reads"]:
            raise ValueError(f"Invalid counters in {key}")
        if shared:
            lines = 56 if key[0] == "blackscholes" else 256
            if (
                row["dma_count"] != lines
                or not row["changed_words"] <= row["updated_lines"] <= lines
                or not row["bi_owned"] <= row["bi_count"] <= lines
                or row["forwarded"] > row["bi_count"]
                or (row["mode"] == "shared" and row["forwarded"])
            ):
                raise ValueError(f"Invalid shared array counts in {key}")
        data.append(row)
    if expected:
        raise ValueError(f"Missing {len(expected)} rows including {min(expected)}")
    return data


def verify_samples(readings, records):
    """Check the optional per-read export and retain one real example per run."""
    groups = {(r["workload"], r["mode"], r["policy"]): r for r in readings}
    seen = {k: set() for k in groups}
    totals = {k: [0, 0, 0, 0] for k in groups}
    best = {}
    for sample in records:
        key = sample["workload"], sample["mode"], sample["policy"]
        row = groups[key]
        index = int(sample["index"])
        initial, expected, received = (
            int(sample[k]) for k in ("initial", "expected", "received")
        )
        if (
            index in seen[key]
            or not 0 <= index < row["dma_count"]
            or expected != received
            or not 0 <= initial < 2**64
            or not 0 <= received < 2**64
        ):
            raise ValueError(f"Bad read in {key}, line {index}")
        seen[key].add(index)
        changed = initial != received
        updated = int(sample["cpu_stores"]) > 0
        owned = "Owned" in sample["bi_sources"].split("|")
        forwarded = sample["source"] == "BI_Forward"
        for i, flag in enumerate((changed, updated, owned, forwarded)):
            totals[key][i] += flag
        score = (changed, owned, updated, forwarded)
        if key not in best or score > best[key]:
            best[key] = score
            row["example"] = {
                "index": index,
                "pa": hex(int(sample["pa"], 16)),
                "initial": f"0x{initial:016x}",
                "expected": f"0x{expected:016x}",
                "received": f"0x{received:016x}",
            }
    for key, row in groups.items():
        fields = ("changed_words", "updated_lines", "bi_owned", "forwarded")
        if len(seen[key]) != row["dma_count"] or totals[key] != [
            row[k] for k in fields
        ]:
            raise ValueError(f"Per-line results do not match summary for {key}")


def render(main, shared, matched, samples):
    rows = checked_rows(main)
    readings = checked_rows(shared, shared=True)
    fixed = checked_rows(matched, matched=True)
    expected = {r["workload"]: r["checksum"] for r in rows}
    if any(r["checksum"] != expected[r["workload"]] for r in readings + fixed):
        raise ValueError("Shared application results differ from placement controls")
    verify_samples(readings, samples)
    page = PAGE
    for token, data in (
        ("__DATA__", rows),
        ("__SHARED__", readings),
        ("__MATCHED__", fixed),
    ):
        page = page.replace(token, json.dumps(data, separators=(",", ":")))
    return page


def publish(source=RESULT):
    source = Path(source)
    shared = source.with_name("numa-unified-shared.csv")
    details = source.with_name("numa-unified-reads.csv")
    matched = source.with_name("numa-unified-home1.csv")
    with (
        source.open(encoding="utf-8", newline="") as main_csv,
        shared.open(encoding="utf-8", newline="") as shared_csv,
        matched.open(encoding="utf-8", newline="") as matched_csv,
        details.open(encoding="utf-8", newline="") as lines,
    ):
        main = csv.DictReader(main_csv)
        reads = csv.DictReader(shared_csv)
        page = render(main, reads, csv.DictReader(matched_csv), csv.DictReader(lines))
    target = source.with_suffix(".html")
    target.write_text(page, encoding="utf-8")
    return target


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>双路 CXL.mem 性能与一致性流量 · MESI_Ex</title>
<style>
:root{--ink:#112e45;--muted:#526878;--teal:#00695d;--blue:#335eb0;--rust:#a34920;
--line:#d9e3e8;--wash:#f2f6f7;--pale:#e5f4f0}
*{box-sizing:border-box}
body{margin:0;background:var(--wash);color:var(--ink);font:15px/1.6 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1200px;margin:auto;padding:30px 26px 50px}
header,nav,.row,.controls{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
header,.eyebrow{font-weight:650;color:var(--teal);font-size:13px;letter-spacing:.05em}
a{color:var(--teal);text-underline-offset:3px}
h1{font-size:clamp(27px,4vw,40px);letter-spacing:-.035em;margin:15px 0 0}
h2{font-size:21px;margin:0 0 4px}h3{font-size:15px;margin:0 0 8px}
small,p,footer{color:var(--muted)}p{margin:4px 0 13px}small{font-size:13px;display:block;margin-top:10px}
section,details{padding:22px;margin:14px 0;border:1px solid var(--line);border-radius:14px;background:white}
nav{position:sticky;top:0;z-index:4;background:var(--wash);padding:12px 0;box-shadow:0 1px var(--line)}
.controls{justify-content:flex-start;gap:7px}
select,button{background:white;cursor:pointer;color:var(--ink);border:1px solid #a8bec7;border-radius:7px;padding:7px 12px;font:inherit}
button[aria-pressed=true]{background:var(--ink);color:white;border-color:var(--ink)}
button:hover,select:hover{border-color:var(--teal)}
button:focus-visible,select:focus-visible,summary:focus-visible{outline:3px solid #38aa97;outline-offset:2px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:15px;margin:18px 0}
.grid article{border:1px solid var(--line);border-radius:10px;padding:16px}
.stat{font-size:clamp(24px,3vw,32px);font-weight:680;line-height:1.25;letter-spacing:-.04em}
.stat em{font-size:14px;letter-spacing:0;margin-left:6px;font-style:normal;font-weight:500}
.kpi{font-size:13px;color:var(--muted);margin-top:8px}
.track{display:block;width:100%;height:8px;margin:14px 0 8px;border-radius:4px;overflow:hidden}
.wide{overflow-x:auto;max-width:100%;margin:10px 0}
table{border-collapse:collapse;width:100%;white-space:nowrap;text-align:right;font-size:14px}
th,td{padding:9px 12px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-size:13px;font-weight:600}
th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:white}
tr.focus td{background:var(--pale);font-weight:600}
tr:hover td{background:#edf3fb}
.bg{background:var(--wash);border-radius:9px;padding:13px 16px}
.pos{color:var(--rust)}.neg{color:var(--teal)}
.pair{margin:12px 0 2px;display:grid;grid-template-columns:1fr auto;gap:4px 10px;align-items:baseline;font-size:14px}
.pair svg{grid-column:1/-1;width:100%;height:12px}
summary{font-weight:650;cursor:pointer}details .wide{max-height:430px}
details th{position:sticky;top:0;background:white;z-index:1}details th:first-child{z-index:2}
footer{font-size:13px}
@media(max-width:840px){main{padding:18px 14px}.grid{grid-template-columns:1fr;gap:8px}
.grid article,section,details{padding:15px}.controls{gap:5px}select,button{padding:6px 8px;font-size:14px}
nav{position:static}nav small{margin:0}.row{gap:5px}table{font-size:13px}th,td{padding:8px 9px}.stat{font-size:26px}}
@media print{nav{position:static}body{background:white}.grid article,.wide{break-inside:avoid}th,td{font-size:9px;padding:3px}.wide{overflow:visible}details{display:none}}
</style>
<main>
<header><span>GEM5 v23.1　/　MESI_Ex</span><div class="controls"><a href="numa-unified-bench.md">实验方法与限制</a>　<a href="numa-unified-bench.csv">主实验 CSV</a>　<a href="numa-unified-shared.csv">直接读取 CSV</a></div></header>
<h1>双路 CXL.mem 的性能与一致性流量</h1>
<p>2 个 Socket × 4 核 RiscvO3CPU　·　1 GHz　·　每路 32 KiB 排他式 LLC　·　设备与第二路 DRAM 共用 Home 1</p>
<noscript>请启用 JavaScript 查看内嵌数据，或打开上方 CSV。</noscript>
<section>
<div class="eyebrow">01　全局对照</div>
<h2>放置与设备操作分别改变了多少程序周期？</h2>
<p>正值表示程序耗时增加，负值表示缩短。前三列比较无设备活动时的数组放置，后两列将工作数组固定在 CXL.mem，比较同一程序内的设备模式。</p>
<div id="overview" class="wide"></div>
<small>基线为 Owned、不迁移、线性索引。每项程序有 28 组主实验、1 组同 Home 对照和 8 组<a href="#shared">直接读取工作数组的对照</a>。仅统计工作标记内的模拟时间，不含初始化和结果验证。</small>
</section>
<nav aria-label="工作负载">
<div class="controls" id="tabs"></div>
<span id="selection" aria-live="polite"></span>
</nav>
<section>
<div class="eyebrow">02　工作数组放置　/　无侧带流量</div>
<h2>程序时间和跨路流量</h2>
<p>双路 DRAM 将数组按字节平分在两路 DRAM。混合放置前半在 DRAM 0，后半在 CXL.mem。全 CXL 仅指工作数组，代码和线程栈仍使用普通内存。</p>
<div id="placement" class="grid"></div>
<div class="wide" id="traffic"></div>
<div id="matched" class="bg"></div>
<small>条形长度从零起，程序周期和跨路字节分别按三种放置中的最大值缩放。远端读按请求核和内存后端是否跨路统计，跨路缓存供数 C2C 单独计数。跨路字节统计两方向总和。</small>
</section>
<section>
<div class="eyebrow">03　独立侧带　/　不迁移、线性索引</div>
<div class="row">
<h2>同样的工作数组，切换设备操作</h2>
<select id="contrast" aria-label="设备操作对照">
<option value="bi dma">预热行写 BI 相对冷行写 DMA</option>
<option value="bi idle">预热行写 BI 相对预热空闲</option>
<option value="dma idle">冷行写 DMA 相对预热空闲</option>
<option value="forward read">读转发开启相对关闭</option>
</select></div>
<p>设备在计时开始时访问 256 条独立的 CXL 侧带行，工作数组与侧带不重叠。程序与设备共享缓存和互连。写入冷行与预热行的对照还包含地址、行状态和排队差异。</p>
<div id="impact" class="grid"></div>
<small>每项显示相对变化。中线为零，向右增加，向左减少。同一指标在三种放置间共用刻度。零分母显示横线。</small>
<div class="row" style="margin-top:24px"><h3>设备操作与工作数组访存</h3>
<select id="pool" aria-label="设备明细中的工作数组放置"></select></div>
<div class="wide" id="device"></div>
<small>上表使用同一个带预热的二进制程序。无侧带组使用另一个 ELF，不跨组计算设备影响。空闲组不发 DMA，冷行写与 BI 写均更新 4 B，读与转发读使用相同的预热行。设备批次从计时开始至最后一次回包，DMA 均值从请求发出至响应返回，单位均为周期。</small>
<small>早期读均值使用最初 8,000 个周期内完成的工作数组读包，含私有命中、合并请求和推测读。它不代表单次 DRAM 访问延迟。CXL 读写请求是设备内存控制器受理次数。</small>
</section>
<section>
<div class="eyebrow">04　BI 写入预热行　/　Owner Migration</div>
<div class="row">
<h2>转移写回责任的收益和成本</h2>
<select id="policyPool" aria-label="策略对照配置">
<option value="cxl 0">全 CXL · 线性索引</option>
<option value="split 0">混合放置 · 线性索引</option>
<option value="cxl 1">全 CXL · XOR 索引</option>
</select></div>
<p>各策略相对同一放置、同一索引的不迁移组比较。每核 IPC 为平均值，所有写突发均取三个内存控制器的 DRAM 计数之和。</p>
<div class="wide" id="policies"></div>
<div class="bg" id="policyNote"></div>
<small>接管和 OwnerPut 为两个 Home 的合计。OwnerPut 计数反映脏主离开共享行时的主动写回，写突发还受合并和计时边界在途请求影响。不可由接管次数直接推导带宽节省。</small>
</section>
<details><summary id="rawTitle"></summary>
<div class="wide" id="raw"></div>
<small>跨路 PUTX 和跨路写回应答来自不同虚拟网络，单列统计。完整字段和 ELF 哈希见 CSV。</small>
</details>
<section id="shared" style="scroll-margin-top:85px">
<div class="eyebrow">05　直接共享工作数组　/　全 CXL、线性索引</div>
<div class="row">
<h2>设备读到了 CPU 的哪个数据版本？</h2>
<select id="sharedPolicy" aria-label="直接读取时的迁移策略"></select></div>
<p>设备从计时开始后第 20,000 周期发起读取，逐行取应用数组的前 8 B。回放程序按 CPU 写入顺序重建每个值，在 SF 允许后端读或转发时确定预期版本，再与设备实际返回值逐笔比较。</p>
<div id="sampleScope" class="bg"></div>
<div id="sampleCounts" class="grid"></div>
<div id="sampleValues"></div>
<small>已写行包括只更新其余字节或写回相同值的行。首字变化按与计时开始时前 8 B 的值比较。Owned 召回是 BI 的一部分，独占行或 LLC 行也可能返回可转发的数据。</small>
<h3 style="margin-top:20px">同一策略下，读转发开启与关闭的对照</h3>
<div class="wide" id="sharedPair"></div>
<div id="sharedNote" class="bg"></div>
<small>每行从左到右为关闭、开启。程序周期和 DMA 平均响应时间分别计量。不同调度可能改变设备采样时的行状态和数据版本，返回值只和本次运行中对应的 CPU 版本比较。</small>
<details><summary>查看直接读取的 8 组明细</summary>
<div class="wide" id="sharedRaw"></div>
<small>设备批次从发起采样至末次回包，单位为周期。CXL 读请求含 CPU 和设备触发的后端读。这里只测设备读取应用行，不包含设备修改应用数组。</small>
</details></section>
<footer>工作标记内的单次确定性仿真。不同放置、索引和调度会改变缓存内容与同步时序。未校准实机带宽或协议链路，微小差值仅描述本组轨迹。独立侧带流量不能证明设备与应用并发修改同一条数据时的正确性。</footer>
</main>
<script>
'use strict';
const data=__DATA__;
const readings=__SHARED__;
const matched=__MATCHED__;
const id=k=>document.getElementById(k);
const apps={blackscholes:'Black-Scholes',lu:'LU',radix:'Radix',jacobi:'Jacobi'};
const sizes={blackscholes:'128 份期权 · 100 遍',lu:'64 × 64 矩阵',radix:'8,192 个键',jacobi:'96 × 96 网格 · 6 步'};
const pools={dram:'双路 DRAM',split:'混合放置',cxl:'全 CXL'};
const modes={clean:'无侧带',idle:'预热空闲',dma:'冷行写 DMA',bi:'预热行写 BI',read:'预热行读',forward:'预热行读转发'};
const policies={owned:'不迁移',migrate:'无条件迁移',selective:'读者数筛选',lru:'候选核 LRU'};
const fmt=(x,d=0)=>x===null?'—':x.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const diff=(a,b)=>b===null||a===null||!b?null:100*(a-b)/b;
const sign=x=>x>0?'pos':x<0?'neg':'';
const pct=x=>x===null?'—':(x>0?'+':x<0?'−':'')+(x&&Math.abs(x)<0.005?'&lt;0.005':fmt(Math.abs(x),2))+'%';
const delta=x=>'<span class="'+sign(x)+'">'+pct(x)+'</span>';
const bursts=r=>r.dram0_write_bursts+r.dram1_write_bursts+r.cxl_write_bursts;
const early=r=>r.array_early_all_loads?r.array_early_all_load_cycles/r.array_early_all_loads:null;
const all=Object.keys(pools);
let workload='radix';
function run(p,m,policy='owned',x=0,w=workload){
  return data.find(r=>r.workload===w&&r.placement===p&&r.mode===m&&r.policy===policy&&r.xor===x);
}
function table(target,columns,rows,active=-1){
  id(target).innerHTML='<table><thead><tr>'+columns.map(k=>'<th scope="col">'+k+'</th>').join('')+
    '</tr></thead><tbody>'+rows.map((r,i)=>'<tr'+(i===active?' class="focus"':'')+'>'+
    r.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
}
function overview(){
  const cols=['工作负载','混合 / 双路 DRAM','全 CXL / 双路 DRAM','全 CXL / DRAM 1','BI 写 / 冷行写','读转发开 / 关'];
  const rows=Object.keys(apps).map(w=>{
    const c=(p,m='clean')=>run(p,m,'owned',0,w).cycles;
    return [apps[w],...[diff(c('split'),c('dram')),diff(c('cxl'),c('dram')),diff(c('cxl'),matched.find(r=>r.workload===w).cycles),
      diff(c('cxl','bi'),c('cxl','dma')),diff(c('cxl','forward'),c('cxl','read'))].map(delta)];
  });
  table('overview',cols,rows,Object.keys(apps).indexOf(workload));
}
function track(v,max,color){
  const width=max?100*v/max:0;
  return '<svg aria-hidden="true" class="track" viewBox="0 0 100 8" preserveAspectRatio="none">'+
    '<rect width="100" height="8" fill="#e6edf1"/><rect width="'+width+'" height="8" fill="'+color+'"/></svg>';
}
function placement(){
  const rows=all.map(p=>run(p,'clean'));
  const fixed=matched.find(r=>r.workload===workload),device=rows[2];
  id('matched').innerHTML='<b>固定 Home 1 和 LLC 索引</b>　将工作数组从 <a href="numa-unified-home1.csv">DRAM 1</a> 移到 CXL 后，程序从 '+fmt(fixed.cycles)+' 变为 '+fmt(device.cycles)+' 周期（'+delta(diff(device.cycles,fixed.cycles))+'），跨路流量从 '+fmt(fixed.link_bytes)+' 变为 '+fmt(device.link_bytes)+' B。';
  const max=k=>Math.max(...rows.map(r=>r[k]));
  id('placement').innerHTML=rows.map(r=>'<article><h3>'+pools[r.placement]+'</h3>'+
    '<div class="stat">'+fmt(r.cycles)+'<em>周期</em></div>'+
    track(r.cycles,max('cycles'),'#00695d')+'<div class="kpi">每核 IPC　'+fmt(r.ipc_per_core,3)+'</div>'+
    track(r.link_bytes,max('link_bytes'),'#335eb0')+'<div class="kpi">跨路流量　'+fmt(r.link_bytes)+' B</div></article>').join('');
  table('traffic',['放置','远端读','其中数组读','跨路 C2C','跨路 PUTX','跨路写回应答','写突发'],
    rows.map(r=>[pools[r.placement],...[r.remote_reads,r.data_remote_reads,r.cross_c2c,r.cross_putx,r.cross_wb_responses,bursts(r)].map(v=>fmt(v))]));
}
function impact(){
  const [a,b]=id('contrast').value.split(' ');
  const metrics=[['程序周期',r=>r.cycles],['早期数组读均值',early],['跨路字节',r=>r.link_bytes]];
  if(b!=='idle')metrics.push(['DMA 平均响应时间',r=>r.dma_mean_cycles]);
  const changes=all.map(p=>metrics.map(([,metric])=>diff(metric(run(p,a)),metric(run(p,b)))));
  id('impact').innerHTML=changes.map((arr,i)=>'<article><h3>'+pools[all[i]]+'</h3>'+arr.map((x,j)=>{
    const scale=Math.max(...changes.map(c=>Math.abs(c[j])))||1, width=48*Math.abs(x)/scale;
    return '<div class="pair">'+metrics[j][0]+'<b>'+delta(x)+'</b>'+
      '<svg aria-hidden="true" viewBox="0 0 100 12" preserveAspectRatio="none">'+
      '<rect width="100" height="12" fill="#f0f4f6"/><rect x="'+(x<0?50-width:50)+'" width="'+width+
      '" height="12" fill="'+(x<0?'#00695d':'#a34920')+'"/><rect x="49.85" width=".3" height="12" fill="#617989"/></svg></div>';
  }).join('')+'</article>').join('');
  const rows=Object.keys(modes).slice(1).map(m=>run(id('pool').value,m));
  const time=(r,v)=>r.mode==='idle'?'—':fmt(v,2);
  table('device',['模式','程序周期','早期读包数','早期读均值','BI 次数','DMA 均值','设备批次','转发次数','CXL 读 / 写请求'],
    rows.map(r=>[modes[r.mode],fmt(r.cycles),fmt(r.array_early_all_loads),fmt(early(r),2),fmt(r.bi_count),
    time(r,r.dma_mean_cycles),time(r,r.burst_cycles),fmt(r.forwarded),fmt(r.cxl_reads)+' / '+fmt(r.cxl_writes)]),rows.findIndex(r=>r.mode===a));
}
function policy(){
  const [p,x]=id('policyPool').value.split(' ');
  const rows=Object.keys(policies).map(k=>run(p,'bi',k,+x)), base=rows[0];
  table('policies',['策略','程序周期','相对周期','每核 IPC','跨路字节','远端读','接管','OwnerPut','写突发','BI 次数'],
    rows.map(r=>[policies[r.policy],fmt(r.cycles),r===base?'基线':delta(diff(r.cycles,base.cycles)),fmt(r.ipc_per_core,3),
    ...[r.link_bytes,r.remote_reads,r.home_Adopted,r.home_OwnerPut,bursts(r),r.bi_count].map(v=>fmt(v))]),0);
  const lru=rows[3];
  id('policyNote').innerHTML='候选核 LRU 相对不迁移，程序周期 '+delta(diff(lru.cycles,base.cycles))+
    '，跨路字节 '+delta(diff(lru.link_bytes,base.link_bytes))+'。三个后端的写突发从 '+fmt(bursts(base))+' 次变为 '+fmt(bursts(lru))+' 次。';
}
function raw(){
  const rows=data.filter(r=>r.workload===workload);
  id('rawTitle').textContent=apps[workload]+' · 主实验 '+rows.length+' 组明细　校验值 '+rows[0].checksum;
  table('raw',['放置','模式','策略','索引','程序周期','每核 IPC','跨路字节','远端读','跨路 C2C','跨路 PUTX','跨路写回应答',
    'DRAM 0 写突发','DRAM 1 写突发','CXL 写突发','BI 次数','读转发'],
    rows.map(r=>[pools[r.placement],modes[r.mode],policies[r.policy],r.xor?'XOR':'线性',fmt(r.cycles),fmt(r.ipc_per_core,3),
      ...[r.link_bytes,r.remote_reads,r.cross_c2c,r.cross_putx,r.cross_wb_responses,r.dram0_write_bursts,r.dram1_write_bursts,
      r.cxl_write_bursts,r.bi_count,r.forwarded].map(v=>fmt(v))]));
}
function sharedReads(){
  const scope={blackscholes:'工作数组全部 56 行',radix:'第二个键缓冲区前 256 行',jacobi:'工作数组前 256 行',lu:'工作数组前 256 行'};
  const chosen=id('sharedPolicy').value;
  const subset=readings.filter(r=>r.workload===workload);
  const pairs=Object.keys(policies).map(k=>['shared','shared-forward'].map(m=>
    subset.find(r=>r.policy===k&&r.mode===m)));
  const index=Object.keys(policies).indexOf(chosen), pair=pairs[index];
  const [base,enabled]=pair;
  const path=r=>r.mode==='shared'?'关闭':'开启';
  const total=subset.reduce((n,r)=>n+r.dma_count,0);
  id('sampleScope').textContent=apps[workload]+' · 每组采样'+scope[workload]+'。8 组共 '+fmt(total)+
    ' 次读取，回放校验通过。下面三项显示'+policies[chosen]+'的两组结果。';
  const fields=[['CPU 已写行','updated_lines'],['首 8 B 已变化','changed_words'],['Owned 召回','bi_owned']];
  id('sampleCounts').innerHTML=fields.map(([name,key])=>'<article><h3>'+name+'</h3>'+
    pair.map((r,i)=>'<div class="row">转发'+path(r)+'<b>'+fmt(r[key])+' / '+fmt(r.dma_count)+'</b></div>'+
      track(r[key],r.dma_count,i?'#00695d':'#335eb0')).join('')+'</article>').join('');
  if(base.example){
    id('sampleValues').innerHTML='<div class="row"><h3>返回值核对样例 · 各组优先展示读到变化的行</h3>'+
      '<a href="numa-unified-reads.csv">逐行 CSV</a></div><div id="versions" class="wide"></div>';
    table('versions',['转发','行序号','物理地址','初始值','CPU 预期值','设备实读值'],
      pair.map(r=>[path(r),r.example.index,r.example.pa,r.example.initial,r.example.expected,r.example.received]));
  }
  const arrow=(a,b,d=0)=>fmt(a,d)+' → '+fmt(b,d);
  table('sharedPair',['策略','程序周期','周期变化','DMA 均值（周期）','DMA 变化','Owned 召回','转发次数'],
    pairs.map(([a,b])=>[policies[a.policy],arrow(a.cycles,b.cycles),delta(diff(b.cycles,a.cycles)),
      arrow(a.dma_mean_cycles,b.dma_mean_cycles,2),delta(diff(b.dma_mean_cycles,a.dma_mean_cycles)),
      arrow(a.bi_owned,b.bi_owned),fmt(b.forwarded)]),index);
  id('sharedNote').innerHTML=policies[chosen]+'开启转发后，'+fmt(enabled.dma_count)+' 笔设备读中有 '+
    fmt(enabled.forwarded)+' 笔经 BI 数据转发。程序周期变化 '+delta(diff(enabled.cycles,base.cycles))+
    '，跨路字节变化 '+delta(diff(enabled.link_bytes,base.link_bytes))+'。';
  table('sharedRaw',['策略','读转发','CPU 已写行','首字变化','BI','Owned 召回','转发次数','设备批次','跨路字节','CXL 读请求','接管'],
    pairs.flat().map(r=>[policies[r.policy],path(r),fmt(r.updated_lines),fmt(r.changed_words),fmt(r.bi_count),fmt(r.bi_owned),
      fmt(r.forwarded),fmt(r.burst_cycles,2),fmt(r.link_bytes),fmt(r.cxl_reads),fmt(r.home_Adopted)]));
}
function select(w){
  workload=w;
  for(const button of id('tabs').children)button.setAttribute('aria-pressed',button.value===w);
  id('selection').textContent=apps[w]+'　·　'+sizes[w];
  overview();placement();impact();policy();raw();sharedReads();
}
for(const [value,label] of Object.entries(apps)){
  const btn=document.createElement('button');
  btn.value=value;btn.textContent=label;btn.onclick=()=>select(value);id('tabs').append(btn);
}
for(const p of all)id('pool').add(new Option(pools[p],p));
for(const [k,label] of Object.entries(policies))id('sharedPolicy').add(new Option(label,k));
id('sharedPolicy').value='owned';
id('sharedPolicy').onchange=sharedReads;
id('pool').value='cxl';
id('pool').onchange=id('contrast').onchange=impact;
id('policyPool').onchange=policy;
select(workload);
</script>
</html>
"""

if __name__ == "__main__":
    print(publish())
