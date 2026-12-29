"""Render the audited default CXL.mem matrix as one portable offline page."""

import csv
import json
import math
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "results"
PROFILES = ("constrained", "balanced", "fast")
WORKLOADS = ("blackscholes", "lu", "radix", "jacobi")
METRICS = ("cycles", "bi_count", "cxl_write_bursts", "q_reject")


def read(name):
    with (RESULTS / f"numa-device-{name}.csv").open(newline="") as stream:
        return list(csv.DictReader(stream))


def one(rows, **keys):
    [row] = [r for r in rows if all(r[k] == v for k, v in keys.items())]
    return row


def collect():
    apps, probes, media = map(read, ("apps", "probes", "media"))
    answers = {}
    profiles = []
    for name in PROFILES:
        group = "devices/" + name
        cfg = one(media, profile=name, read_pct="100")

        def same(row, cfg=cfg):
            assert all(row[k] == cfg[k] for k in cfg if k.startswith("cfg_"))
            return row

        series = {}
        for mode in ("stream", "clean"):
            values = []
            for app in WORKLOADS:
                row = same(one(apps, group=group, run=f"{app}-cxl-{mode}-owned"))
                pair = row["elf_sha256"], row["checksum"]
                assert answers.setdefault(app, pair) == pair
                assert int(row["device_checked"]) == int(row["dma_count"])
                values.append([int(row[k]) for k in METRICS])
            series[mode] = values
        cold = [
            float(
                same(
                    one(probes, group=group, probe="chase", core=core, placement=pool)
                )["chase_ns"]
            )
            for core, pool in (("4", "cxl"), ("0", "cxl"), ("4", "dram1"))
        ]
        rates = [
            float(same(one(media, profile=name, read_pct=p))["steady_GBs"])
            for p in ("100", "0", "50")
        ]
        assert all(math.isfinite(v) and v > 0 for v in cold + rates)
        knobs = [
            int(cfg["cfg_" + key])
            for key in (
                "capacity_mib",
                "max_outstanding",
                "read_queue_depth",
                "write_queue_depth",
                "link_latency_ns",
                "read_bandwidth_gbs",
                "write_bandwidth_gbs",
            )
        ]
        scheduler = {"fcfs": "FCFS", "batch": "Batch × " + cfg["cfg_batch_size"]}[
            cfg["cfg_policy"]
        ]
        profiles.append(
            {
                "name": name,
                "series": series,
                "cold": cold,
                "rates": rates,
                "cfg": knobs,
                "scheduler": scheduler,
            }
        )
    extra = None
    if any(r["profile"] == "constrained64" for r in media):
        base = one(media, profile="constrained", read_pct="100")
        more = one(media, profile="constrained64", read_pct="100")
        assert {k for k in base if k.startswith("cfg_") and base[k] != more[k]} == {
            "cfg_max_outstanding"
        }
        assert base["sequence_sha256"] == more["sequence_sha256"]
        extra = [int(more["cfg_max_outstanding"]), float(more["steady_GBs"])]
    return {"profiles": profiles, "extra": extra}


PAGE = r"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CXL.mem ｜双路服务器实验</title>
<style>
:root{color-scheme:light;--page:#f3f5f5;--ink:#142c39;--muted:#516974;--line:#dce5e8;--panel:#fff;--accent:#006756;--tint:#e5f6f1;--p0:#c67321;--p1:#227864;--p2:#366cd2}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#091922;--ink:#edf7fa;--muted:#afc4cf;--line:#29404d;--panel:#112430;--accent:#70e5c3;--tint:#163d39;--p0:#f3ae61;--p1:#5bd5b9;--p2:#83afff}}
*{box-sizing:border-box}
body{margin:auto;padding:36px 20px;max-width:1100px;background:var(--page);color:var(--ink);font:15px/1.65 system-ui,sans-serif;font-variant-numeric:tabular-nums}
header,section,footer{margin:0 0 18px}
section{padding:24px;background:var(--panel);border:1px solid var(--line);border-radius:18px}
h1,h2,h3,p{margin:0}
h1{font-size:clamp(26px,4vw,40px);letter-spacing:-.02em}
h2{font-size:20px}h3{font-size:16px;margin-bottom:10px}p,footer{color:var(--muted);font-size:14px}
header b{font:700 12px ui-monospace,monospace;color:var(--accent);letter-spacing:.09em}
.head,.tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;justify-content:space-between}
.tools{justify-content:flex-start;margin:16px 0 8px;gap:6px}
button,select{cursor:pointer;color:inherit;background:var(--panel);font:inherit;font-size:14px;padding:8px 13px;border:1px solid var(--line);border-radius:9px}
button[aria-pressed=true]{color:var(--panel);background:var(--accent);border-color:var(--accent)}
button:hover,select:hover{border-color:var(--accent)}
#charts{display:grid;grid-template-columns:repeat(2,1fr);gap:20px 32px;margin-block:18px}
article{border-top:1px solid var(--line);padding-top:15px}
.bar{display:grid;grid-template-columns:50px 1fr 82px 95px;gap:8px;align-items:center;font-size:14px;line-height:2.1}
.track{background:var(--page);border-radius:4px}
i{display:block;height:11px;border-radius:4px}
.bar b,.bar small{text-align:right}.bar small{color:var(--muted);font-size:12px}
.scroll{overflow:auto;margin-block:8px 16px}table{border-collapse:collapse;width:100%;font-size:14px;white-space:nowrap}
th,td{padding:10px;text-align:right;border-bottom:1px solid var(--line)}
th:first-child{text-align:left;position:sticky;left:0;background:var(--panel)}
thead{color:var(--muted);font-size:13px}th span{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px}
aside{background:var(--tint);color:var(--accent);border-radius:9px;padding:12px 15px;margin-bottom:15px}
a{color:var(--accent);display:inline-block;margin-right:14px}
@media(max-width:740px){body{padding:20px 10px}section{padding:15px}#charts{grid-template-columns:1fr}button{padding:6px 9px}.bar{grid-template-columns:44px 1fr 74px 83px;gap:4px}}
</style>
<header><b>GEM5 V23.1　/　MESI_EX　/　OWNED</b>
<h1>CXL.mem 设备性能与一致性</h1>
<p>双 Socket × 每路 4 核 RiscvO3CPU　·　1 GHz　·　排他式 LLC　·　线性索引　·　关闭 Owner Migration</p></header>
<section>
<div class="head"><h2>四个多线程程序</h2>
<select id="mode" aria-label="设备活动"><option value="stream">设备持续读取共享数据</option><option value="clean">设备空闲</option></select></div>
<div class="tools" id="controls" role="group" aria-label="观测指标"></div>
<p id="definition"></p><div id="charts" aria-live="polite"></div>
<p>应用工作数组全部放在 CXL.mem。各图从零起算，宽度以本图最大值为准。右侧显示相对均衡档的变化，基数为零时省略百分比。绝对计数受程序执行时长和 DMA 完成量影响。</p>
</section>
<section><h2>主机延迟与设备带宽</h2><p>冷读采用单核依赖指针追逐，近端为核 4，跨路为核 0。设备带宽通过独立发生器直连控制器和 DDR5，取 8,192 笔 64 B 请求完成时间段中间 50% 的吞吐量。混合采用 50% 读概率。</p>
<div id="probes" class="scroll"></div><aside id="slots" hidden></aside>
<h2>三种设备配置</h2>
<div id="configs" class="scroll"></div>
<p>读写队列分别限深，共用在途槽位和介质数据通路。主机链路另计传播与串行时间。各档同时改变多个参数，应用差异无法单独归因于容量或带宽。</p>
</section>
<footer>数据来自同一组 gem5 SE 模拟实验。时间为模拟程序计时区间，设备档位用于敏感性分析，尚未用实机测量标定。<br>
<a href="numa-device.md">实验说明</a><a href="numa-device-apps.csv">应用数据</a><a href="numa-device-probes.csv">CPU 探针</a><a href="numa-device-media.csv">端点探针</a></footer>
<script>
const {profiles,extra}=__DATA__;
const el=id=>document.getElementById(id);
const names=['受限','均衡','高速'];
const metrics=[
 ['运行时间','单位为模拟微秒。1,000 个核时钟周期折合 1 µs，数值越低越快。'],
 ['BI 响应','计时区间内 Snoop Filter 收到的 BIRspData 和 BIRspI 合计次数，排除 Retry。'],
 ['写突发','计时区间内设备 DDR5 的写突发次数。主机写回确认与介质写入可能发生在不同时间。'],
 ['请求背压','控制器因队列或在途槽位已满而暂拒上游请求的次数。上游会重试，拒绝次数不代表丢包数。']
];
const decimal=n=>n.toFixed(2);
const label=i=>'<span style="background:var(--p'+i+')"></span>'+names[i];
const workloads=['Black–Scholes','LU','Radix','Jacobi'];
let selected=0;
function render(){
 const mode=el('mode').value;
 el('definition').textContent=metrics[selected][1];
 Array.from(el('controls').children).forEach((btn,i)=>btn.setAttribute('aria-pressed',i===selected));
 el('charts').innerHTML=workloads.map((title,k)=>{
   const values=profiles.map(p=>p.series[mode][k][selected]);
   const top=Math.max(1,...values), ref=values[1];
   return '<article><h3>'+title+'</h3>'+values.map((n,i)=>{
      const pct=ref?(n/ref-1)*100:0;
      const delta=i===1?'基准':!ref?'—':(pct>0?'+':'')+pct.toFixed(Math.abs(pct)>9999?0:2)+'%';
      const display=selected?n.toLocaleString('en-US'):(n/1000).toFixed(3);
      return `<div class="bar">${names[i]}<div class="track"><i style="width:${100*n/top}%;background:var(--p${i})"></i></div><b>${display}</b><small>${delta}</small></div>`;
   }).join('')+'</article>';
 }).join('');
}
metrics.forEach(([title],i)=>{
 const button=document.createElement('button');
 button.textContent=title;
 button.onclick=()=>{selected=i;render()};
 el('controls').append(button);
});
el('mode').onchange=render;
render();
function table(id,head,fields){
 const labels=['设备',...head].map(h=>'<th scope="col">'+h+'</th>').join('');
 const rows=profiles.map((p,i)=>'<tr><th scope="row">'+label(i)+'</th>'+fields(p).map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('');
 el(id).innerHTML='<table><thead><tr>'+labels+'</tr></thead><tbody>'+rows+'</tbody></table>';
}
table('probes',['近端 CXL · ns','跨路 CXL · ns','近端 DRAM · ns','纯读 · GB/s','纯写 · GB/s','混合 · GB/s'],p=>[...p.cold,...p.rates].map(decimal));
table('configs',['配置文件','容量 · MiB','在途上限','读 / 写队列','单向延迟 · ns','读 / 写上限 · GB/s','调度'],p=>{
 const [cap,n,r,w,flight,rd,wr]=p.cfg;
 return [p.name+'.json',cap,n,r+' / '+w,flight,rd+' / '+wr,p.scheduler];
});
if(extra){
 const p=profiles[0];
 el('slots').hidden=false;
 el('slots').textContent=`只将受限档的在途槽位从 ${p.cfg[1]} 个增加到 ${extra[0]} 个，端点纯读吞吐量从 ${decimal(p.rates[0])} 升至 ${decimal(extra[1])} GB/s。并发能力会限制实际可达带宽。`;
}
</script></html>
"""


def main():
    if not __debug__:
        raise SystemExit("Run without -O")
    data = json.dumps(collect(), separators=(",", ":"), allow_nan=False)
    (RESULTS / "numa-device.html").write_text(
        PAGE.replace("__DATA__", data), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
