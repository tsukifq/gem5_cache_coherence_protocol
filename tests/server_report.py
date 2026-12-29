"""Build the self-contained dual-socket report from the two audited CSV files."""

import csv
import json
import math
from pathlib import Path

APP_FIELDS = [
    "size",
    "rounds",
    "cycles",
    "ipc_per_core",
    "xor",
    "compact",
    "forward",
    "array_bytes",
    "array_lines",
    "array_touched_lines",
    "array_versions",
    "array_all_avg_load_cycles",
    "array_dram_avg_load_cycles",
    "array_cxl_avg_load_cycles",
    "home_OwnerPut",
    "home_Migrate",
    "home_Adopted",
    "dma_count",
    "device_checked",
    "device_updated_reads",
    "device_changed_reads",
    "device_revised_reads",
    "device_changed_lines",
    "device_overlap_reads",
    "cxl_pending_write_bursts_total",
]
STREAM_FIELDS = [
    "gap",
    "dma_unique_lines",
    "dma_passes",
    "dma_mean_cycles",
    "dma_p95_cycles",
    "dma_peak",
    "dma_returned_roi",
    "dma_active_at_stop",
    "dma_drain_cycles",
]
WINDOW_FIELDS = [
    "link_bytes",
    "cross_c2c",
    "cross_putx",
    "cross_wb_responses",
    "data_remote_reads",
    "bi_count",
    "bi_owned",
    "bi_retry",
    "forwarded",
    "dma_backend_reads",
    "cxl_reads",
    "cxl_read_bursts",
    "cxl_wrq_hits",
    "cxl_writes",
    "cxl_write_bursts",
]
PROBE_FIELDS = [
    "lines",
    "chase_ns",
    "reference_ns",
    "error_pct",
    "median_packet_ns",
    "p95_packet_ns",
    "line_bytes",
    "payload_bytes",
    "useful_GBs",
    "cacheline_GBs",
]


def _numbers(record, fields, optional=()):
    result = {}
    for name in fields:
        raw = record[name]
        if raw == "" and name in optional:
            result[name] = None
            continue
        x = float(raw)
        if not math.isfinite(x) or (x < 0 and name != "error_pct"):
            raise ValueError(f"Unexpected {name}={raw!r}")
        result[name] = int(x) if x.is_integer() else x
    return result


def _apps(records):
    seen = set()
    controls = {}
    for r in records:
        key = {
            name: r[name]
            for name in ("workload", "scale", "placement", "mode", "policy")
        }
        stream = r["mode"] != "clean"
        fields = APP_FIELDS + WINDOW_FIELDS + [k + "_total" for k in WINDOW_FIELDS]
        if stream:
            fields += STREAM_FIELDS
        row = _numbers(
            r, fields, ("array_dram_avg_load_cycles", "array_cxl_avg_load_cycles")
        )
        identity = (
            *key.values(),
            row["compact"],
            row["xor"],
            row["forward"],
            row.get("gap"),
        )
        if identity in seen:
            raise ValueError(f"Duplicate application {identity}")
        seen.add(identity)
        # Keep the uint64 checksum as decimal text for JavaScript.
        checksum = str(r["checksum"])
        match = (r["workload"], r["scale"])
        basis = (row["size"], row["rounds"], checksum, r["elf_sha256"])
        if (
            not checksum.isdecimal()
            or controls.setdefault(match, basis) != basis
            or row["cycles"] <= 0
            or not row["array_touched_lines"] == row["array_lines"] > 0
            or row["array_lines"] * 64 != row["array_bytes"]
            or stream != (row["dma_count"] > 0)
            or row["device_checked"] != row["dma_count"]
            or row["dma_backend_reads_total"] + row["forwarded_total"]
            != row["dma_count"]
        ):
            raise ValueError(f"Inconsistent application controls {identity}")
        target_lines = row["array_lines"] // (2 if r["placement"] == "split" else 1)
        if stream and (
            row["dma_active_at_stop"] + row["dma_returned_roi"] != row["dma_count"]
            or row["dma_unique_lines"] > target_lines
        ):
            raise ValueError(f"Inconsistent stream counts {identity}")
        yield {**key, **row, "checksum": checksum}


def _probes(records):
    seen = set()
    for r in records:
        key = {k: str(r[k]) for k in ("set", "placement", "probe", "core")}
        identity = tuple(key.values())
        row = _numbers(r, PROBE_FIELDS, ("chase_ns", "reference_ns", "error_pct"))
        if (
            identity in seen
            or row["lines"] <= 0
            or row["line_bytes"] != row["lines"] * 64
            or row["payload_bytes"]
            != row["lines"] * (64 if r["probe"] == "stream" else 8)
            or (r["probe"] == "chase") != (row["chase_ns"] is not None)
        ):
            raise ValueError(f"Invalid cold-read probe {identity}")
        seen.add(identity)
        yield {**key, **row}


def _document(bench, probes, *, preview=False):
    a, p = list(_apps(bench)), list(_probes(probes))
    if not a or not p:
        raise ValueError("Expected both application and probe measurements")
    # Never combine incomplete pairs in the published comparison.
    if not preview:
        _check_matrix(a, p)
    payload = json.dumps([a, p], separators=(",", ":"), allow_nan=False)
    return HTML.replace("@@DATA@@", payload.replace("<", r"\u003c")).replace(
        "@@PREVIEW@@", "预览 · 部分数据" if preview else ""
    )


def _check_matrix(apps, probes):
    baseline = {
        ("main", 0, x, "clean", "owned", 0, 0)
        for x in ("dram", "dram1", "split", "cxl")
    }
    baseline.add(("main", 0, "split", "stream", "owned", 0, 0))
    for compact in (0, 1):
        policies = [("owned", 0, 0), ("owned", 1, 0), ("migrate", 0, 0)]
        if not compact:
            policies += [("owned", 0, 1), ("selective", 0, 0), ("lru", 0, 0)]
        baseline.update(("main", compact, "cxl", "stream", *v) for v in policies)
    for pool, mode in (("dram1", "clean"), ("cxl", "clean"), ("cxl", "stream")):
        baseline.add(("large", 0, pool, mode, "owned", 0, 0))
    for policy, xor in (("owned", 1), ("migrate", 0), ("selective", 0), ("lru", 0)):
        baseline.add(("large", 0, "cxl", "stream", policy, xor, 0))
    workloads = ("blackscholes", "lu", "radix", "jacobi")
    gaps = sorted({r["gap"] for r in apps if r["mode"] == "stream"})
    if len(gaps) != 2:
        raise ValueError(f"Expected two stream intervals, found {gaps}")
    baseline = {(*v, gaps[0] if v[3] == "stream" else None) for v in baseline}
    baseline.add(("main", 0, "cxl", "disjoint", "owned", 0, 0, gaps[0]))
    baseline.add(("main", 0, "cxl", "stream", "owned", 0, 0, gaps[1]))
    keys = (
        "workload",
        "scale",
        "compact",
        "placement",
        "mode",
        "policy",
        "xor",
        "forward",
        "gap",
    )
    actual = {tuple(r.get(k) for k in keys) for r in apps}
    expected = {(w, *v) for w in workloads for v in baseline}
    missing, unknown = expected - actual, actual - expected
    if missing or unknown:
        raise ValueError(f"Application matrix missing {missing}, unknown {unknown}")
    expected = {
        (group, pool, kind, core)
        for group in ("fit", "validation")
        for pool in ("dram1", "cxl")
        for kind in ("chase", "lines", "stream")
        for core in (("0", "4") if kind == "chase" else ("all", "4-7"))
        if group == "fit" or core != "4-7"
    }
    actual = {
        tuple(r[k] for k in ("set", "placement", "probe", "core")) for r in probes
    }
    if actual != expected:
        raise ValueError(f"Probe matrix differs on {actual ^ expected}")


def publish(results: Path):
    """Read the server CSVs in results and write their portable HTML report."""
    with (
        (results / "numa-server.csv").open(encoding="utf-8", newline="") as apps,
        (results / "numa-server-probes.csv").open(
            encoding="utf-8", newline=""
        ) as probes,
    ):
        html = _document(csv.DictReader(apps), csv.DictReader(probes))
    (results / "numa-server.html").write_text(html, encoding="utf-8")


HTML = r"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>双路 CXL.mem 性能与一致性 · MESI_Ex</title>
<style>
:root{color-scheme:light;--ink:#192f42;--sub:#52687a;--dim:#607588;--border:#dbe4ea;--bg:#f4f7f9;--blue:#335f98;--teal:#047b74;--tealbg:#e7f5f2;--graybg:#f2f5f8}
*{box-sizing:border-box}html{scroll-padding-top:1rem}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main,nav{width:min(1160px,93%);margin:auto}
nav,.row,.choices,.pair,header,.legend{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
nav,header,.row,.pair{justify-content:space-between}
nav{padding:20px 0;border-bottom:1px solid var(--border);font-size:13px}
nav strong{font-weight:750;letter-spacing:.6px}nav a{color:var(--sub);text-decoration:none}nav a:hover{text-decoration:underline}
header{padding:32px 0 22px}h1,h2,h3,p{margin:0}
h1{font-size:clamp(25px,4vw,36px);line-height:1.35;letter-spacing:-.04em}
h2{font-size:21px;letter-spacing:-.02em;line-height:1.4}h3{font-size:16px;margin:24px 0 10px}
p,.note,footer{color:var(--sub)}p{margin-top:6px;font-size:14px}.note,footer{font-size:13px;line-height:1.8}
.eyebrow{display:block;font-size:12px;font-weight:650;letter-spacing:.08em;color:var(--teal);margin-bottom:6px}
.tag{padding:6px 12px;color:var(--teal);border:1px solid #bbdcd9;border-radius:8px;background:var(--tealbg);font-size:13px}
section{background:white;border:1px solid var(--border);border-radius:15px;margin:0 0 18px;padding:clamp(16px,2.5vw,28px)}
.choices{display:inline-flex;background:var(--graybg);padding:4px;border-radius:9px;gap:3px}
button{border:0;background:transparent;cursor:pointer;color:var(--sub);padding:8px 13px;font:inherit;font-weight:560;font-size:13px;border-radius:6px;line-height:1.45}
button:hover{background:#e3ebef}button[aria-pressed=true]{color:white;background:var(--ink)}
button:focus-visible,a:focus-visible,summary:focus-visible,.scroll:focus-visible{outline:3px solid #39948d;outline-offset:2px}
#context{margin:0 0 14px}#context .row{padding-top:0}
#spec{margin-top:16px;padding-top:15px;border-top:1px solid var(--border)}#spec strong{font-size:18px}
.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;border:1px solid var(--border);background:var(--border);overflow:hidden;border-radius:12px;margin:19px 0 12px}
.card{background:#fff;padding:16px 18px}.card b{font-size:clamp(21px,2.8vw,29px);letter-spacing:-.03em;font-weight:640}
.card .pair{gap:6px}.card .note{display:block;margin-top:2px}
.change{font-size:13px;color:#33516b;background:#ebf1f8;padding:2px 6px;border-radius:5px;white-space:nowrap}
.key{width:9px;height:9px;display:inline-block;border-radius:2px;background:var(--blue);margin-right:6px}
.key.alt,.fill.alt{background:var(--teal)}.legend{color:var(--sub);font-size:13px}
.graph{margin:15px 0 10px}.group{display:grid;grid-template-columns:150px 1fr;align-items:center;border-bottom:1px solid #edf1f4;padding:10px 0}.group:last-child{border:0}
.bar{display:grid;grid-template-columns:1fr 104px;gap:10px;align-items:center;font-size:13px;line-height:1.8}
.track{height:11px;background:var(--graybg);border-radius:3px;overflow:hidden;min-width:1px}.fill{height:100%;border-radius:3px;background:var(--blue)}
.bar span{text-align:right}.sep{margin:20px 0;border:0;border-top:1px solid var(--border)}
.scroll{overflow-x:auto;margin:12px 0;overscroll-behavior-x:contain}
table{border-collapse:separate;border-spacing:0;font-size:13px;width:100%;text-align:right;white-space:nowrap}
th,td{padding:10px 12px;border-bottom:1px solid #e9edf0}th{color:var(--sub);font-weight:570;background:var(--graybg)}
tbody th{background:white;color:var(--ink);font-weight:560}tr>:first-child{position:sticky;left:0;text-align:left;z-index:1}
tbody tr:hover>*{background:#f3f9f9}.focus>*{background:#eef8f6}
details{border-top:1px solid var(--border);margin-top:18px;padding-top:14px}summary{cursor:pointer;font-weight:590;color:var(--blue);font-size:14px}
code{font:13px ui-monospace,Menlo,monospace;overflow-wrap:anywhere}
footer{padding:4px 0 36px}.hint{margin-top:12px;background:#f4f8fa;padding:13px 16px;border-radius:9px}
@media(max-width:760px){
 main,nav{width:95%}nav{gap:7px;padding:14px 4px}header{padding:20px 4px 14px}
 .cards{grid-template-columns:1fr}.card{padding:10px 13px}.card b{font-size:24px}
 .group{grid-template-columns:1fr;gap:5px;font-size:14px}.bar{grid-template-columns:1fr 86px}
 .row{gap:9px}.choices{width:100%;gap:2px}button{flex:1 0 auto;padding:8px 7px}
 #apps button{flex-basis:45%}th,td{padding:9px}table{font-size:12px}
 .scroll{background:linear-gradient(to left,#f3f6f8,transparent 20px)}
 h2{font-size:19px}.tag{font-size:12px}.note{line-height:1.7}
}
@media print{body{background:white}section{break-inside:avoid}main{width:100%}nav,button[aria-pressed=false]{display:none}.scroll{overflow:visible}th,td{font-size:9px;padding:4px}}
</style></head><body>
<nav aria-label="章节"><strong>gem5　/　MESI_Ex</strong><div class="row"><a href="#context">应用</a><a href="#device">设备</a><a href="#policy">策略</a><a href="#probe">冷读</a></div></nav>
<main>
<header><div><span class="eyebrow">RISC-V O3　·　双路 × 4 核　·　1 GHz</span>
<h1>双路 CXL.mem 性能与一致性</h1>
<p>观察设备持续读取共享数组时，应用用时、跨路流量和数据版本如何变化。</p></div>
<div><span class="eyebrow">@@PREVIEW@@</span><span class="tag" id="count"></span></div></header>
<section id="context">
<div class="row"><div id="apps"></div><div id="scales"></div></div>
<div id="spec" aria-live="polite"></div>
</section>
<section id="app">
<div class="row"><div><span class="eyebrow">01　应用 · ROI</span><h2>设备持续读的影响</h2></div><div id="pools"></div></div>
<div id="contrast" aria-live="polite"></div>
<hr class="sep">
<div class="row"><h2>内存放置对照</h2><div id="measures"></div></div>
<div id="placement"></div></section>
<section id="device">
<span class="eyebrow">02　设备 · 共享数组</span>
<h2 id="deviceTitle">设备看到了哪些更新</h2>
<div id="versions"></div></section>
<section id="policy">
<div class="row"><div><span class="eyebrow">03　策略 · ROI</span><h2>全 CXL.mem 持续读</h2></div>
<div class="row"><div id="policyScale"></div><div id="sizes"></div></div></div>
<div id="policies"></div><div id="extra"></div></section>
<section id="probe">
<div class="row"><div><span class="eyebrow">04　独立探针 · 无设备流量</span><h2>冷读延迟与吞吐</h2></div><div id="sets"></div></div>
<div id="calibration"></div></section>
<footer>输入为 numa-server.csv 和 numa-server-probes.csv。此离线报告展示 gem5 模拟时间，单次确定性运行没有置信区间。固定输入、缓存容量、链路定时和 SE 线程调度会影响结果，外推到实际硬件需要独立测量。</footer>
</main>
<script type="application/json" id="data">@@DATA@@</script>
<script>
'use strict';
const [apps, probes] = JSON.parse(document.getElementById('data').textContent);
const get = id => document.getElementById(id);
const appNames = {blackscholes:'Black-Scholes',lu:'LU',radix:'Radix',jacobi:'Jacobi'};
const scales = {main:'标准规模',large:'放大规模'};
const pools = {dram:'DRAM 0 + 1',dram1:'DRAM 1',split:'DRAM 0 + CXL',cxl:'CXL.mem'};
const modes = {clean:'设备空闲',stream:'共享持续读',disjoint:'分离区域读'};
const primaryGap = Math.min(...apps.filter(r=>r.mode==='stream').map(r=>r.gap));
const state = {workload:'blackscholes',scale:'main',placement:'cxl',metric:'time',compact:'0',set:'validation'};
const num = (n,d=0) => n==null ? '—' : n.toLocaleString('zh-CN',{minimumFractionDigits:d,maximumFractionDigits:d});
const signed = (n,d=0) => (n>0?'+':'')+num(n,d);
const delta = (after,before) => before ? signed(100*(after/before-1),2)+'%' : signed(after-before);
const pct = (x,n) => n ? num(100*x/n,2)+'%' : '—';
const tag = (x,cls='note') => `<p class="${cls}">${x}</p>`;
const key = (text,alt=false) => `<span><i class="key ${alt?'alt':''}"></i>${text}</span>`;
const card = (label,value,subtitle,extra='') => `<div class="card"><span>${label}</span>
  <div class="pair"><b>${value}</b>${extra?'<span class="change">'+extra+'</span>':''}</div>
  <span class="note">${subtitle}</span></div>`;
const cards = (...parts) => '<div class="cards">'+parts.join('')+'</div>';
const bar = (value,base,text,alt=false) => `<div class="bar"><div class="track" aria-hidden="true"><div class="fill ${alt?'alt':''}" style="width:${base?100*value/base:0}%"></div></div><span>${text}</span></div>`;
const table = (name,headers,rows,focus=-1) => `<div class="scroll" role="region" aria-label="${name}" tabindex="0"><table aria-label="${name}">
  <thead><tr>${headers.map(x=>'<th scope="col">'+x+'</th>').join('')}</tr></thead>
  <tbody>${rows.map(([label,...rest],i)=>`<tr class="${focus===i?'focus':''}"><th scope="row">${label}</th>${rest.map(x=>'<td>'+x+'</td>').join('')}</tr>`).join('')}</tbody></table></div>`;
function choices(id,field,name,options){
  const entries = Object.entries(options);
  if (!entries.length){get(id).innerHTML='';return}
  if (!Object.prototype.hasOwnProperty.call(options,state[field])) state[field]=entries[0][0];
  get(id).innerHTML=`<div class="choices" role="group" aria-label="${name}">${entries.map(([k,label])=>
    `<button type="button" data-option="${field}" data-value="${k}" aria-pressed="${state[field]===k}">${label}</button>`).join('')}</div>`;
}
const subset = (labels,rows,key) => Object.fromEntries(Object.entries(labels).filter(([x])=>rows.some(r=>r[key]===x)));
const isBase = r=>r.policy==='owned'&&!r.forward&&!r.xor;
const metrics = {
  time:['应用用时 · μs',r=>r.cycles/1000,2],
  bytes:['跨路流量 · KiB',r=>r.link_bytes/1024,2],
  remote:['远端后端读 · 次',r=>r.data_remote_reads,0]
};

function describe(r) {
  const n=num(r.size), count=num(r.rounds);
  const specs = {
    blackscholes:[`${n} 份期权 × ${count} 遍`,'循环填充 PARSEC 样本，每遍完整定价一次。旧小规模工作负载每轮重复定价，跨版本总周期不宜直接比较。'],
    lu:[`${count} 个 ${n} × ${n} 矩阵`,'逐个分解独立矩阵，采用无主元交换的 Doolittle 算法。分批增加矩阵数只增加总工作集，不增加单个矩阵的维度。'],
    radix:[`${n} 个键 × ${count} 批`,'每批对 32 位键做 8 趟稳定排序。连续工作区同时包含输入、暂存数组和直方图。'],
    jacobi:[`${n} × ${n} 网格 · ${count} 步`,'五点更新交替读写两个网格。混合放置时两平面分属不同后端，两端的读写角色逐步交换。']
  };
  const [spec,note]=specs[r.workload];
  get('spec').innerHTML=`<div class="row"><strong>${spec}</strong><span>工作集 ${num(r.array_bytes/1024,1)} KiB　·　${num(r.array_lines)} 行</span></div>`+
    tag(note+' 工作集按数组实际字节统计。应用在计时前由主线程初始化，缓存可能已热。');
}
function performance(a,b){
  if(!a||!b){get('contrast').innerHTML=tag('此放置缺少配对数据。');return}
  const tiles=Object.values(metrics).map(([title,value,d])=>card(
    title,num(value(b),d),`设备空闲　${num(value(a),d)}`, delta(value(b),value(a))));
  get('contrast').innerHTML=tag(`${pools[b.placement]} · Owned 基线。设备每隔至少 ${num(b.gap)} ns 尝试一次共享读。变化以同一放置、设备空闲为基准。`)+
    cards(...tiles)+tag('正值表示用时、流量或读次数增加。基准为零时显示绝对增量。ROI 从 workbegin 到 workend，含线程放行、同步和收尾等待。');
}
function placement(rows){
  choices('measures','metric','图表指标',Object.fromEntries(Object.entries(metrics).map(([k,v])=>[k,v[0].split(' · ')[0]])));
  const [title,value,d] = metrics[state.metric];
  const max = Math.max(...rows.map(value));
  const ordered = [];
  const graph = Object.entries(pools).map(([pool,name])=>{
    const group=rows.filter(r=>r.placement===pool).sort((a,b)=>a.mode.localeCompare(b.mode));
    ordered.push(...group);
    if(!group.length)return '';
    return `<div class="group"><span>${name}</span><div>${group.map(r=>bar(value(r),max,num(value(r),d),r.mode==='stream')).join('')}</div></div>`;
  }).join('');
  get('placement').innerHTML=`<div class="row" style="margin-top:16px"><strong>${title}</strong><div class="legend">${key(modes.clean)}${key(modes.stream,true)}</div></div>
    <div class="graph">${graph}</div>`+
    tag('各条从零开始，同图共用刻度。只展示已测放置。DRAM 0 + 1 和混合放置按数组字节对半切分，访问次数未必各半。DRAM 1 与 CXL.mem 同属 Socket 1，可作同 Home 对照。')+
    table('应用 ROI 明细',['放置 · 设备','周期','每核 IPC','数组读均值','DRAM 地址读','CXL 地址读','跨路 C2C','远端后端读'],
      ordered.map(r=>[pools[r.placement]+' · '+(r.mode==='clean'?'空闲':'共享'),
        num(r.cycles),num(r.ipc_per_core,3),num(r.array_all_avg_load_cycles,2),num(r.array_dram_avg_load_cycles,2),num(r.array_cxl_avg_load_cycles,2),num(r.cross_c2c),num(r.data_remote_reads)]))+
    tag('三列读均值的单位均为周期，按地址分类，含缓存命中与推测读。远端后端读只统计 CPU 工作数组实际送到另一 Socket 后端的读请求。跨路流量合计两方向全部消息，含控制开销。窄屏可横向滚动表格。');
}
function windows(a,b){
  const fields=[
    ['跨路字节','link_bytes'],['跨路 C2C','cross_c2c'],['跨路 PUTX','cross_putx'],
    ['跨路写回响应','cross_wb_responses'],['数组远端后端读','data_remote_reads'],
    ['BI 已完成','bi_count'],['BI 重试','bi_retry'],['Owned 收到 BI','bi_owned'],
    ['设备转发','forwarded'],['设备后端读','dma_backend_reads'],
    ['CXL 读请求','cxl_reads'],['CXL 读突发','cxl_read_bursts'],['CXL 写队列供读','cxl_wrq_hits'],
    ['CXL 写请求','cxl_writes'],['CXL 写突发','cxl_write_bursts']
  ];
  return '<details><summary>核对 ROI 与全程流量</summary>'+
    table('统计窗口',['指标','空闲 · ROI','持续读 · ROI','空闲 · 全程','持续读 · 全程'],
      fields.map(([name,k])=>[name,num(a[k]),num(b[k]),num(a[k+'_total']),num(b[k+'_total'])]))+
    tag(`全程包含初始化、应用 ROI、验收和模拟收尾。每项按事件发生时刻计数，跨界请求可能在不同区间返回。CXL 后端同时服务主机和设备，写队列可直接供读。持续读样本全程结束时仍有 ${num(b.cxl_pending_write_bursts_total)} 个 CXL 写突发待处理。`)+'</details>';
}
function device(a,b){
  if(!a||!b){get('versions').innerHTML=tag('缺少共享读配对。');return}
  const total=b.dma_count;
  const lines=b.array_lines/(b.placement==='split'?2:1);
  get('deviceTitle').textContent=appNames[b.workload]+' · '+pools[b.placement]+' 的设备读取';
  get('versions').innerHTML=tag('设备在 ROI 内循环扫描 CXL 工作区，每行只读首 8 B。按授权时刻的 CPU 写入重放镜像逐笔对照，包含 ROI 结束后的在途返回。')+
    cards(
      card('设备读已核对',num(b.device_checked),`ROI 内返回 ${num(b.dma_returned_roi)} 笔，结束时在途 ${num(b.dma_active_at_stop)} 笔`),
      card('不同地址行覆盖',pct(b.dma_unique_lines,lines),`${num(b.dma_unique_lines)} / ${num(lines)} 行，完整扫描 ${num(b.dma_passes)} 遍`),
      card('与初值不同的读',num(b.device_changed_reads),`涉及 ${num(b.device_changed_lines)} 行，占设备读 ${pct(b.device_changed_reads,total)}`)
    )+
    table('设备读取验证',['统计窗口','曾写入行的读','与上次读值不同','与 CPU 同行重叠','均值 · ns','P95 · ns','峰值在途','排空 · ns'],
      [['全部设备读',num(b.device_updated_reads),num(b.device_revised_reads),num(b.device_overlap_reads),num(b.dma_mean_cycles,2),num(b.dma_p95_cycles,2),num(b.dma_peak),num(b.dma_drain_cycles,2)]])+
    tag('曾写入行指 ROI 内曾被 CPU 写过任意字节的行。重叠表示同一行的 CPU 访问完成时刻落在设备请求发出到返回之间，不能直接推断冲突。这里仅验证被读到的字，未覆盖设备对数组的写入。')+
    windows(a,b)+
    `<details><summary>应用校验依据</summary>
      <p>同一工作负载和规模的结果校验和为 <code>${b.checksum}</code>。持续读样本触及 ${num(b.array_touched_lines)} 条数组行，重放 ${num(b.array_versions)} 个映射区数据包，含初始化、验收和推测读。</p>
      <p>Black-Scholes 对照样本价格和重复输入的一致性。LU 对照解析因子，Radix 对照排序结果与游标，Jacobi 对照串行双网格。校验和一致只能说明受测结果吻合。</p></details>`;
}
function strategy(runs){
  choices('policyScale','scale','策略比较规模',subset(scales,runs,'scale'));
  const options=runs.filter(r=>r.scale===state.scale&&r.placement==='cxl'&&r.mode==='stream'&&r.gap===primaryGap);
  choices('sizes','compact','策略比较缓存容量',subset({'0':'标准缓存','1':'小缓存'},
    options.map(r=>({size:String(r.compact)})),'size'));
  const selected=options.filter(r=>String(r.compact)===state.compact);
  const titles={owned:'Owned',forward:'BI 读转发',xor:'XOR 索引',migrate:'无条件迁移',selective:'选择性迁移',lru:'LRU 辅助迁移'};
  const id=r=>r.forward?'forward':r.xor?'xor':r.policy;
  const order=Object.keys(titles);
  selected.sort((a,b)=>order.indexOf(id(a))-order.indexOf(id(b)));
  const base=selected.find(isBase);
  if(!base){get('policies').innerHTML=tag('暂无同容量基线。');return}
  const moved=selected.filter(r=>r.home_Adopted>0).length;
  const coverage=selected.length===1?'该规模目前只有 Owned 基线，未测其他策略。':
    `本组 ${selected.length} 个配置中有 ${moved} 个记录到成功接管。这里只列出已测的配置。`;
  const capacity=state.compact==='1'?'小缓存同时缩小私有 L2 和共享 LLC。':'使用标准缓存。';
  get('policies').innerHTML=tag(`${appNames[base.workload]} · ${scales[base.scale]} · ${num(base.array_bytes/1024,1)} KiB · 最短间隔 ${num(base.gap)} ns。${capacity}下表仅比较同容量、同规模的 ROI，时间变化以首行 Owned 为基准。`)+
    table('策略 ROI',['策略','用时 · μs','时间变化','跨路 · KiB','BI 完成','读转发','Owner 退出','发起迁移','接管成功','CXL 写突发'],
     selected.map(r=>[titles[id(r)],num(r.cycles/1000,2),r===base?'基准':delta(r.cycles,base.cycles),
        num(r.link_bytes/1024,2),num(r.bi_count),num(r.forwarded),num(r.home_OwnerPut),num(r.home_Migrate),num(r.home_Adopted),num(r.cxl_write_bursts)]),0)+
    tag(coverage+' 迁移开关表示允许转移写回责任，实际发生次数看接管成功列。BI 读转发复用召回的数据，XOR 改变 L2 索引，两者均独立于 Owner 迁移。','note hint');
}
function controls(rows){
  const selected=rows.filter(r=>isBase(r)&&!r.compact&&r.placement==='cxl');
  const base=selected.find(r=>r.mode==='clean');
  if(!base||!selected.some(r=>r.mode==='disjoint')){get('extra').innerHTML='';return}
  const order=['clean','disjoint','stream'];
  selected.sort((a,b)=>order.indexOf(a.mode)-order.indexOf(b.mode)||a.gap-b.gap);
  get('extra').innerHTML='<h3>标准缓存下的分离区域与发起间隔对照</h3>'+
    tag('保持 Owned 和全 CXL 放置。分离区域读与 CPU 工作数组没有地址交集，仍使用同一设备后端。')+
    table('标准工作集额外对照',['访问范围','最短间隔 · ns','用时 · μs','较空闲','跨路 · KiB','设备发出','BI 完成','设备后端读'],
      selected.map(r=>[modes[r.mode],num(r.gap),num(r.cycles/1000,2),r===base?'基准':delta(r.cycles,base.cycles),
        num(r.link_bytes/1024,2),num(r.dma_count),num(r.bi_count),num(r.dma_backend_reads)]),0)+
    tag('发起间隔是下限。应用用时、并发上限和后端反压都会影响发出笔数。共享与分离的差值包含数据位置和请求总量的变化，无法单独归因于 BI。');
}
function calibration(){
  choices('sets','set','冷读探针分组',subset({validation:'另一规模验证',fit:'参数拟合'},probes,'set'));
  const rows=probes.filter(r=>r.set===state.set).sort((a,b)=>a.probe.localeCompare(b.probe)
    ||b.core.localeCompare(a.core)||b.placement.localeCompare(a.placement));
  const chase=rows.filter(r=>r.probe==='chase'), streaming=rows.filter(r=>r.probe!=='chase');
  const peak=Math.max(...streaming.map(r=>r.cacheline_GBs));
  const label=r=>pools[r.placement]+' · '+(r.core==='all'?'全核':'核 '+r.core);
  const title=r=>(r.probe==='lines'?'行首读':'整行读')+' · '+label(r);
  get('calibration').innerHTML=tag('独立的冷读程序通过 SE 功能访问初始化数据，避免 CPU 预热。两种后端同接 Socket 1，核 4 在本路，核 0 走跨路路径。验证组使用另一工作集规模，保持定时参数。')+
    '<h3>随机指针链 · 单核串行</h3>'+
    table('指针链冷读',['后端与核心','行数','每跳 · ns','包中位 · ns','包 P95 · ns','目标 · ns','相对目标'],
      chase.map(r=>[label(r),num(r.lines),num(r.chase_ns,2),num(r.median_packet_ns,2),num(r.p95_packet_ns,2),num(r.reference_ns),
        r.error_pct==null?'—':signed(r.error_pct,2)+'%']))+
    tag('每跳用时为 ROI 时长除以行数，含线程放行、循环和完成等待。包延迟从 Sequencer 接收到回调计算。目标来自校准输入，缺少目标的路径保留空值。')+
    '<h3>多核独立流读 · GB/s</h3>'+
    `<div class="legend">${key('CPU 有效负载')}${key('按缓存行折算',true)}</div>`+
    '<div class="graph">'+streaming.map(r=>`<div class="group" style="grid-template-columns:1fr"><div class="pair">
      <strong>${title(r)}</strong><span class="note">${num(r.lines)} 行 · 有效 ${num(r.payload_bytes/1024)} KiB / 整行 ${num(r.line_bytes/1024)} KiB</span></div>
      <div>${bar(r.useful_GBs,peak,num(r.useful_GBs,3))}${bar(r.cacheline_GBs,peak,num(r.cacheline_GBs,3),true)}</div></div>`).join('')+'</div>'+
    tag('行首读每行使用 8 B，整行读使用 64 B。两条分别用有效字节与覆盖行数 × 64 B 除以同一 ROI 时长。GB/s 使用十进制。行吞吐不含协议头，不能作为物理链路峰值或饱和证明。');
}
function render(){
  get('count').textContent=`${apps.length} 组应用　·　${probes.length} 组冷读`;
  choices('apps','workload','工作负载',subset(appNames,apps,'workload'));
  const runs=apps.filter(r=>r.workload===state.workload);
  choices('scales','scale','应用工作集规模',subset(scales,runs,'scale'));
  const rows=runs.filter(r=>r.scale===state.scale&&!r.compact&&isBase(r)&&
    (r.mode==='clean'||r.mode==='stream'&&r.gap===primaryGap));
  const stream=rows.filter(r=>r.mode==='stream');
  choices('pools','placement','配对放置',subset({cxl:'全 CXL.mem',split:'混合放置'},stream,'placement'));
  const primary=rows.filter(r=>r.placement===state.placement);
  const a=primary.find(r=>r.mode==='clean'),b=primary.find(r=>r.mode==='stream');
  describe(b||rows[0]||runs[0]);
  performance(a,b);
  placement(rows);
  device(a,b);
  strategy(runs);
  controls(runs.filter(r=>r.scale===state.scale));
  calibration();
}
document.addEventListener('click',event=>{
  const button=event.target.closest('button[data-option]');
  if(!button)return;
  const {option,value}=button.dataset;
  const container=button.closest('[id]').id;
  state[option]=value;
  const expanded=Array.from(document.querySelectorAll('details')).map(d=>d.open);
  render();
  document.querySelectorAll('details').forEach((d,i)=>d.open=!!expanded[i]);
  get(container).querySelector(`button[data-option="${option}"][data-value="${value}"]`)?.focus({preventScroll:true});
});
render();
</script></body></html>
"""


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "results", type=Path, help="directory containing both server CSVs"
    )
    publish(parser.parse_args().results)
