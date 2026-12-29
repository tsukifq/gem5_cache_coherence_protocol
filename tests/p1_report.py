"""Render the CZ120 measurements and simulation CSVs as a standalone report."""

import argparse
import csv
import json
import math
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "results"


def number(r, key, optional=False):
    value = r[key].strip()
    if optional and not value:
        return None
    n = float(value)
    signed = key.endswith("_pct") or key == "mix_diff_pp"
    if not math.isfinite(n) or (not signed and n < 0):
        raise ValueError(f"Invalid {key}: {value}")
    return n


def choice(r, key, options):
    if r[key] not in options:
        raise ValueError(f"Unknown {key}: {r[key]}")
    return r[key]


def collect(folder):
    def read(name):
        with (folder / f"cz120-{name}.csv").open(
            newline="", encoding="utf-8"
        ) as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            raise ValueError(f"Empty {name} input")
        return rows

    groups = {}
    for r in read("reference"):
        if r["benchmark"] != "mlc":
            continue
        ratio = choice(r, "read_write", ("0:1", "1:1", "2:1"))
        nt = int(choice(r, "non_temporal", ("0", "1")))
        g = groups.setdefault(
            (ratio, nt), {"ratio": ratio, "nt": nt, "ref": [], "sim": []}
        )
        g["ref"].append(
            [
                number(r, "gbps"),
                number(r, "ns"),
                r["region"] == "saturation",
                r["uncertain"] == "1",
            ]
        )

    offsets = set()
    for r in read("curve"):
        if "host_offset_ns" in r:
            offsets.add(number(r, "host_offset_ns"))
        g = groups[r["read_write"], int(r["non_temporal"])]
        g["sim"].append(
            [
                number(r, "gbps"),
                number(r, "ns"),
                choice(r, "split", ("train", "holdout")),
                number(r, "error_pct", True),
                number(r, "target_gbps"),
                number(r, "target_ns"),
                number(r, "interpolated_ns", True) if "interpolated_ns" in r else None,
                number(r, "raw_error_pct", True),
            ]
        )
    for g in groups.values():
        g["sim"].sort(key=lambda v: v[0])

    if len(offsets) > 1:
        raise ValueError("The report requires a common MLC timing offset")
    latency = []
    for r in read("latency"):
        pool = choice(r, "pool", ("cxl", "dram1"))
        side = choice(r, "side", ("near", "far"))
        latency.append(
            [
                pool,
                side,
                number(r, "reference_ns"),
                number(r, "chase_ns"),
                number(r, "error_pct", True),
                choice(r, "split", ("train", "holdout")),
                int(r.get("lines", 0)),
            ]
        )

    cpu = []
    for r in read("cpu"):
        if r.get("probe", "p1") != "p1":
            continue
        cpu.append(
            [
                int(r["threads"]),
                int(r["read_pct"]),
                choice(r, "pattern", ("seq", "rand")),
                number(r, "useful_GBs"),
                number(r, "wire_GBs"),
                number(r, "mean_read_first_word_ns", True),
                int(r.get("bytes_per_line", 0)),
                int(r.get("compact", 0)),
                int(r.get("lines", 0)),
            ]
        )
    if not cpu:
        raise ValueError("Missing O3 measurements")
    cpu.sort()
    return {
        "groups": list(groups.values()),
        "plateau": [
            [
                choice(r, "read_write", ("0:1", "1:1", "2:1")),
                int(choice(r, "non_temporal", ("0", "1"))),
                choice(r, "split", ("train", "holdout")),
                number(r, "target_gbps"),
                number(r, "gbps"),
                number(r, "error_pct"),
            ]
            for r in read("peak")
        ],
        "loaded": [
            [
                int(r["bytes_per_line"]),
                int(r["read_pct"]),
                int(r["threads"]),
                choice(r, "pattern", ("seq", "rand")),
                number(r, "loaded_wire_GBs"),
                number(r, "loaded_ns"),
                number(r, "mlc_GBs"),
                number(r, "mlc_reference_ns", True),
                number(r, "proxy_error_pct", True),
                number(r, "mix_diff_pp"),
            ]
            for r in read("loaded")
        ],
        "stream": [
            [
                choice(r, "kernel", ("Copy", "Scale", "Add", "Triad")),
                number(r, "reference_gbps"),
                number(r, "useful_GBs"),
                number(r, "platform_difference_pct"),
            ]
            for r in read("stream")
        ],
        "latency": latency,
        "cpu": cpu,
        "offset": next(iter(offsets), None),
    }


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Micron CZ120 · CXL.mem 实测校准与验证</title>
<style>
:root{--ink:#172d41;--faint:#55697a;--edge:#dce4e8;--panel:#fff;--paper:#f3f6f7;--teal:#00766d;--amber:#b35318;--blue:#465e96;--tint:#e9f5f2}
*{box-sizing:border-box}
body{margin:0 auto;padding:30px 24px 44px;max-width:1200px;color:var(--ink);background:var(--paper);font:15px/1.66 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
h1,h2,h3,p{margin:0}h1{font-size:clamp(24px,3.6vw,38px);line-height:1.28;margin:8px 0}h2{font-size:20px;line-height:1.4}h3{font-size:15px}
p,small,footer,summary{color:var(--faint);font-size:13px}p{margin-top:7px}
header{border-top:4px solid var(--teal);padding:16px 0}
.tag{color:var(--teal);letter-spacing:1.7px;font-weight:700;font-size:12px}
.flex{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.card{background:var(--panel);border:1px solid var(--edge);border-radius:12px;padding:22px;margin-top:15px;min-width:0}
.layout{display:grid;grid-template-columns:minmax(0,1.95fr) minmax(325px,1fr);gap:20px;margin:18px 0 6px;align-items:start}
.split{display:grid;grid-template-columns:1fr 1fr;gap:15px}
.filters,.legend{display:flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:13px}
.filters{margin:12px 0 4px}.legend{gap:6px 16px;color:var(--faint);margin-bottom:6px}
.legend i{display:inline-block;width:10px;height:10px;margin-right:6px;background:var(--ink);border-radius:100%}
.legend i.muted{opacity:.34}.legend i.train{background:var(--amber);border-radius:1px}.legend i.test{background:var(--teal);border-radius:1px;transform:rotate(45deg)}
button,select{cursor:pointer;border:1px solid var(--edge);padding:6px 11px;border-radius:6px;background:var(--panel);color:var(--ink);font:inherit}
button:hover,select:hover{border-color:var(--teal)}button[aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:white}
label{font-size:13px;color:var(--faint)}select{margin-left:5px}button:focus-visible,select:focus-visible,summary:focus-visible{outline:3px solid var(--amber);outline-offset:3px}
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.kpis article{border-left:2px solid var(--teal);padding-left:12px}
.kpis strong{display:block;font-size:clamp(21px,3vw,30px);font-weight:650;line-height:1.4}.kpis small{display:block}
svg{display:block;width:100%;overflow:visible;font:12px system-ui;fill:var(--faint)}
text{font-variant-numeric:tabular-nums}.axis{stroke:var(--edge);stroke-width:1px}svg [tabindex]:focus{stroke:var(--amber);stroke-width:3}
.chart{min-width:0;position:relative}.tip{position:absolute;background:var(--ink);color:white;padding:7px 12px;font-size:12px;border-radius:6px;pointer-events:none;max-width:240px;z-index:2}
.scroll{overflow:auto}table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px;white-space:nowrap}
th,td{padding:8px 6px;border-bottom:1px solid var(--edge);text-align:right}th:first-child,td:first-child{text-align:left}th{font-size:12px;font-weight:550;color:var(--faint)}
.active{background:var(--tint)}.notice{padding:9px 13px;background:var(--tint);color:var(--teal);font-size:13px;border-radius:6px}
summary{cursor:pointer;color:var(--teal);margin-top:14px}
footer{margin-top:18px}a{color:var(--teal);margin-right:12px}strong{color:var(--ink)}
@media(max-width:960px){.layout,.split{grid-template-columns:1fr}.split{gap:0}.layout{gap:10px}}
@media(max-width:590px){body{padding:14px 10px}.card{padding:15px 12px}.kpis{gap:5px}.kpis article{padding-left:7px}.kpis small{font-size:11px}.kpis strong{font-size:19px}select{padding:6px}h2{font-size:18px}}
</style></head>
<body><header>
<div class="tag">P1　/　GEM5 V23.1　/　CXL.MEM</div>
<h1>Micron CZ120 实测校准与验证</h1>
<p>实机为 CERN 的双路 AMD EPYC 9454 与 256 GB Type-3 扩展卡。分别检查端点负载曲线和双路 RISC-V 的 CPU 访问结果。</p>
</header>
<div class="kpis" id="kpis"></div>
<section class="card"><h2>01　负载下的读延迟</h2>
<p>参考点取自 CERN 图 4。模拟用独立流量源驱动双通道 DDR4，前景串行读的测量结果加上统一的 MLC 时间偏移<span id="offset"></span>。此图不经过 O3 内核。写入方式沿用实测分组，模拟端按读写比例注入缓存行请求，未区分主机写指令。</p>
<div class="filters" id="mix" role="group" aria-label="背景读写比例与写入方式"></div>
<div class="layout"><div>
<div class="legend"><span><i></i>公开读数</span><span><i class="muted"></i>饱和读数</span><span><i class="train"></i>模拟训练点</span><span><i class="test"></i>模拟留出点</span></div>
<div class="chart" id="load"></div><label><input type="checkbox" id="zoom">隐藏饱和区参考点以放大非饱和区</label>
<p>横轴使用各次模拟达到的吞吐量。连线仅引导读图。悬停、点按或聚焦标记可查数值。饱和区同一吞吐可能有多种延迟。</p>
</div><div><h3>各读写比例的留出误差</h3>
<div class="scroll" id="summary"></div>
<p>平均绝对百分比误差（MAPE）按可比较点等权计算。误差基于模拟达到的同一吞吐量处的实测插值。“可比 / 留出”显示有误差值的留出点数及全部留出点数。空值不计为零。</p>
<p>校正前后都使用相同的双通道、服务速率和计时偏移。校正只改变读响应的负载相关延迟。</p>
<p class="notice" id="current" aria-live="polite"></p></div></div>
<details><summary>查看所选比例的逐点数据</summary><div class="scroll" id="detail"></div>
<p>目标值用于匹配负载。误差相对同吞吐量的实测插值，正值表示模拟读延迟更长。</p></details>
</section>
<div class="split">
<section class="card"><h2>02　O3 冷读</h2>
<p>双 Socket，每路 4 个 RiscvO3CPU。单核通过依赖读测量从 CPU 到内存的完整访问路径。近端与远端按物理 Home 所在路区分。</p>
<div class="scroll" id="latency"></div>
<p>实测 CXL 取自表 1b 的 NUMA 节点 2。冷读与 MLC 的前景线程采用不同测量方法，误差分别报告。</p>
</section>
<section class="card"><h2>03　O3 访问并发度</h2>
<div class="filters"><label>读比例<select id="pct"></select></label><label>指标<select id="metric">
<option value="3">有效带宽</option><option value="4">链路数据带宽</option><option value="5">读首字延迟</option></select></label>
<label id="batchLabel">探针<select id="batch"></select></label></div>
<div class="legend"><span><i style="background:var(--teal)"></i>顺序访问</span><span><i style="background:var(--blue);border-radius:1px"></i>随机访问</span></div>
<div class="chart" id="o3"></div>
<div class="scroll" id="cpu"></div>
<p id="cpuNote"></p>
<p>有效带宽计程序实际访问字节，链路带宽计缓存行数据，含写分配读。纯写没有读首字延迟。图中线程数只对应当前 O3 模型，公开 MLC 图未披露相同线程配置。</p>
</section>
</div>
<div class="split">
<section class="card"><h2>04　端点饱和带宽</h2>
<p>独立压力测试，单位 GB/s。实测取每组饱和区的横轴中位数。相同读写比例共用一次模拟。</p>
<div class="scroll" id="plateau"></div></section>
<section class="card"><h2>05　顺序内核的整机差异</h2>
<p>有效带宽，单位 GB/s。8 核 RV64 标量冷遍历与 CERN 图 5 的 NUMA 结果。实机线程数未知。</p>
<div class="scroll" id="stream"></div></section></div>
<section class="card"><h2>06　O3 并发负载下的读延迟</h2>
<p>近端一个核串行追指针，其余核产生背景流量。常规写按一次写分配和一次写回估算 MLC 带宽，同时列出链路实际流量。读占比偏差以百分点计。实测插值仅用于跨平台对照，横轴超出范围时留空。</p>
<div class="scroll" id="loaded"></div></section>
<footer><a href="cz120-source.md">数字化方法</a><a href="https://doi.org/10.5281/zenodo.14629426">CERN 原报告</a>
<a href="cz120-reference.csv">实测读数</a><a href="cz120-curve.csv">负载曲线</a><a href="cz120-latency.csv">冷读</a><a href="cz120-cpu.csv">O3 访问</a>
<p>实机与仿真平台的处理器、缓存、软件和地址规模存在差异。留出误差只描述所列观测范围。</p>
</footer>
<script>
'use strict';
const {groups,latency,cpu,offset,plateau,loaded,stream}=__DATA__;
const el=id=>document.getElementById(id);
if(offset!=null)el("offset").textContent="（"+offset.toFixed(2)+" ns）";
const fmt=(x,d=2)=>x==null?'—':x.toFixed(d);
const pct=(v,signed=false)=>v==null?'—':(signed&&v>0?'+':'')+fmt(v)+'%';
const mix=g=>g.ratio+' '+(g.nt?'非临时写':'常规写');
const split=s=>s==='train'?'训练':'留出';
const unique=arr=>[...new Set(arr)];
const errors=rows=>rows.filter(r=>r[2]==='holdout'&&r[3]!=null).map(r=>Math.abs(r[3]));
const mean=arr=>arr.length?arr.reduce((a,b)=>a+b,0)/arr.length:null;
function table(id,titles,rows,active=-1){
 el(id).innerHTML='<table><thead><tr>'+titles.map(v=>'<th scope="col">'+v+'</th>').join('')+'</tr></thead><tbody>'+
 rows.map((r,i)=>'<tr'+(active===i?' class="active"':'')+'>'+r.map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
}
const all=groups.flatMap(g=>g.sim),valid=errors(all),hold=all.filter(r=>r[2]==='holdout').length;
const kpis=[[pct(mean(valid)),'曲线留出 MAPE'],[valid.length+' / '+hold,'可比 / 全部留出点'],[cpu.length+' 组','O3 并发测试']];
el('kpis').innerHTML=kpis.map(([v,n])=>'<article><small>'+n+'</small><strong>'+v+'</strong></article>').join('');
function graph(id,series,xName,yName,xticks){
 const node=el(id),width=Math.max(255,node.clientWidth),height=id==='load'?335:248;
 const left=45,right=width-17,top=26,bottom=height-43;
 const dots=series.flatMap(s=>s.points).filter(p=>p.y!=null);
 if(!dots.length){node.innerHTML='<p class="notice">该组没有可用读数。</p>';return;}
 const ymax=Math.max(...dots.map(p=>p.y),0.01),span=10**Math.floor(Math.log10(ymax));
 const step=[.2,.25,.4,.5,1,2,2.5].map(f=>f*span).find(v=>v*5>=ymax),ytop=step*Math.ceil(ymax/step);
 const xmax=Math.max(...dots.map(p=>p.x)),xstep=width<420?10:5;
 const xlimit=xticks?Math.max(...xticks):Math.ceil(xmax/xstep)*xstep;
 const X=x=>left+(right-left)*x/xlimit,Y=y=>bottom-(bottom-top)*y/ytop;
 const line=(x,y,x2,y2)=>'<line class="axis" x1="'+x+'" y1="'+y+'" x2="'+x2+'" y2="'+y2+'"/>';
 const label=(x,y,t,anchor='middle')=>'<text text-anchor="'+anchor+'" x="'+x+'" y="'+y+'">'+t+'</text>';
 let svg='<svg role="group" aria-label="'+xName+'与'+yName+'" viewBox="0 0 '+width+' '+height+'">'+label(left,13,yName,'start')+label((right+left)/2,height-3,xName);
 for(let i=0;i<=Math.round(ytop/step);i++){
  const y=Y(step*i);svg+=line(left,y,right,y)+label(left-7,y+4,+fmt(step*i,3),'end');
 }
 const ticks=xticks||Array.from({length:1+xlimit/xstep},(_,i)=>xstep*i);
 for(const v of ticks)svg+=line(X(v),top,X(v),bottom)+label(X(v),bottom+17,v);
 for(const s of series){
  const pts=s.points.filter(p=>p.y!=null);
  if(s.connect&&pts.length>1)svg+='<polyline stroke="'+s.color+'" stroke-width="2" fill="none" points="'+pts.map(p=>X(p.x)+','+Y(p.y)).join(' ')+'"/>';
  for(const p of pts){
   const a='fill="'+(p.color||s.color)+'" opacity="'+(p.alpha||1)+'" stroke="white" stroke-width="1"';
   svg+='<g tabindex="0" data-tip="'+p.tip+'" aria-label="'+p.tip+'" transform="translate('+X(p.x)+' '+Y(p.y)+')">';
   svg+=p.shape?'<rect x="-4" y="-4" width="8" height="8" transform="rotate('+(p.shape==='diamond'?45:0)+')" '+a+'/>':'<circle r="5" '+a+'/>';
   svg+='</g>';
  }
 }
 node.innerHTML=svg+'</svg><div hidden class="tip" role="tooltip"></div>';
 const tooltip=node.querySelector('.tip');
 for(const mark of node.querySelectorAll('[data-tip]')){
  function show(){
   tooltip.textContent=mark.dataset.tip;tooltip.hidden=false;
   const a=mark.getBoundingClientRect(),b=node.getBoundingClientRect();
   tooltip.style.left=Math.max(0,Math.min(width-tooltip.offsetWidth,a.left-b.left+10))+'px';
   tooltip.style.top=Math.max(0,a.top-b.top-tooltip.offsetHeight-5)+'px';
  }
  mark.onpointerenter=mark.onfocus=mark.onclick=show;
  mark.onpointerleave=mark.onblur=()=>{tooltip.hidden=true};
 }
}
let selected=groups.findIndex(g=>errors(g.sim).length>0);
if(selected<0)selected=0;
function drawLoad(){
 const g=groups[selected];
 Array.from(el('mix').children).forEach((b,i)=>b.setAttribute('aria-pressed',i===selected));
 const reference=g.ref.filter(r=>!el('zoom').checked||!r[2]).map(([x,y,s,u])=>({x,y,alpha:s ? .32 : 1,
   tip:(s?'饱和区':u?'实测 · 标记重叠':'实测')+'　'+fmt(x)+' GB/s　'+y+' ns'}));
 const model=g.sim.map(([x,y,k,e])=>({x,y,color:k==='train'?'var(--amber)':'var(--teal)',shape:k==='train'?'square':'diamond',
   tip:split(k)+'　'+fmt(x)+' GB/s　'+fmt(y,1)+' ns　误差 '+pct(e,true)}));
 graph('load',[{points:reference,color:'var(--ink)'},{points:model,color:'var(--teal)',connect:true}],'带宽（GB/s）','读延迟（ns）');
 table('summary',['背景读写比','可比 / 留出','校正前 MAPE','校正后 MAPE'],groups.map(z=>{
  const a=errors(z.sim),base=z.sim.filter(r=>r[2]==='holdout'&&r[3]!=null&&r[7]!=null).map(r=>Math.abs(r[7]));
  return [mix(z),a.length+' / '+z.sim.filter(r=>r[2]==='holdout').length,pct(mean(base)),pct(mean(a))];
 }),selected);
 const n=errors(g.sim).length;
 el('current').textContent=mix(g)+'，公开读数 '+g.ref.length+' 个，模拟 '+g.sim.length+' 个。其中有 '+n+' 个可比留出点。';
 table('detail',['分组','目标 GB/s','目标 ns','模拟 GB/s','模拟 ns','同吞吐参考 ns','相对误差'],g.sim.map(([x,y,k,e,tx,ty,iy])=>[split(k),fmt(tx),fmt(ty,1),fmt(x),fmt(y,1),fmt(iy,1),pct(e,true)]));
}
groups.forEach((g,i)=>{
 const b=document.createElement('button');b.textContent=mix(g);b.onclick=()=>{selected=i;drawLoad()};el('mix').append(b);
});
el('zoom').onchange=drawLoad;
table('plateau',['背景读写比','分组','实测','模拟','误差'],plateau.map(([ratio,nt,k,a,b,e])=>[mix({ratio,nt}),split(k),fmt(a),fmt(b),pct(e,true)]));
table('stream',['内核','实测','模拟','差异'],stream.map(([k,a,b,e])=>[k,fmt(a),fmt(b),pct(e,true)]));
table('loaded',['字节/行','逻辑读','背景核','模式','链路 GB/s','估算 GB/s','读占比偏差','模拟 ns','参考 ns','差异'],
 loaded.map(([w,p,t,pat,v,l,g,r,e,d])=>[w,p+'%',t,pat==='seq'?'顺序':'随机',fmt(v),fmt(g),fmt(d),fmt(l),fmt(r),pct(e,true)]));
table('latency',['路径','行数','分组','实测 ns','模拟 ns','误差'],latency.map(([pool,side,r,t,e,k,n])=>[
 (pool==='cxl'?'CXL':'DRAM')+(side==='near'?' 近端':' 跨路'),n||'—',split(k),fmt(r,1),fmt(t),pct(e,true)]));
const batch=r=>[r[6],r[7],r[8]].join('-'),specs=unique(cpu.map(batch));
function describe(key){
 const [w,c,n]=key.split('-').map(Number);
 return [w?w+' B/行':'',c?'紧凑缓存':'标准缓存',n?n.toLocaleString('en-US')+' 行':''].filter(Boolean).join(' · ');
}
function options(id,values,label){
 const sel=el(id),prior=sel.value;sel.innerHTML=values.map(v=>'<option value="'+v+'">'+label(v)+'</option>').join('');
 if(values.map(String).includes(prior))sel.value=prior;
}
options('batch',specs,describe);el('batchLabel').hidden=specs.length===1;
function drawCpu(){
 const rows=cpu.filter(r=>batch(r)===el('batch').value);
 options('pct',unique(rows.map(r=>r[1])).sort((a,b)=>b-a),p=>p+'%');
 const selected=rows.filter(r=>r[1]===+el('pct').value),k=+el('metric').value;
 const workers=unique(selected.map(r=>r[0])),unit=k===5?'ns':'GB/s';
 const plots=['seq','rand'].map((name,i)=>({connect:true,color:i?'var(--blue)':'var(--teal)',
  points:selected.filter(r=>r[2]===name).map(r=>({x:r[0],y:r[k],shape:i?'square':'',
    tip:(i?'随机':'顺序')+'　'+r[0]+' 线程　'+fmt(r[k])+' '+unit}))}));
 graph('o3',plots,'活跃线程数',k===5?'读首字延迟（ns）':'带宽（GB/s）',workers);
 table('cpu',['线程','顺序 '+unit,'随机 '+unit,'随机相对顺序'],workers.map(t=>{
   const [a,b]=plots.map(s=>s.points.find(p=>p.x===t)?.y);
   return [t,fmt(a),fmt(b),a&&b!=null?pct((b/a-1)*100,true):'—'];
 }));
 el('cpuNote').textContent=describe(el('batch').value);
}
for(const id of ['metric','pct','batch'])el(id).onchange=drawCpu;
function redraw(){drawLoad();drawCpu()}
window.addEventListener('resize',redraw);redraw();
</script></body></html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    args = parser.parse_args()
    payload = json.dumps(collect(args.results), separators=(",", ":"), allow_nan=False)
    output = args.results / "cz120.html"
    output.write_text(PAGE.replace("__DATA__", payload), encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
