"""Build an offline Ruby diagnosis report. Switching kernels needs only CSS."""

import argparse
import csv
import math
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "results"
KERNELS = ("Copy", "Scale", "Add", "Triad")
PROFILES = ("base", "sq", "ooo", "seq", "both", "wide")
RESOURCES = (
    "per_core_ruby_limit",
    "SQEntries",
    "LQEntries",
    "numIQEntries",
    "numROBEntries",
)


def load(path):
    # Keep all CSV strings out of the page. Only numeric values and the
    # constants above are rendered, including for table labels and CSS.
    rows = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            key = row["kernel"], row["experiment"]
            if key in rows:
                raise ValueError(f"Duplicate experiment {key}")
            data = {name: int(row[name]) for name in RESOURCES}
            if min(data.values()) <= 0:
                raise ValueError(f"Invalid resource count in {key}")
            for name in (
                "useful_GBs",
                "wire_GBs",
                "active_full_pct",
                "mean_active_distinct_lines",
                "q_service_pct",
            ):
                x = float(row[name])
                if not math.isfinite(x) or x < 0 or (name.endswith("_pct") and x > 100):
                    raise ValueError(f"Invalid {name} in {key}")
                data[name] = x
            if not data["useful_GBs"]:
                raise ValueError(f"Missing bandwidth in {key}")
            rows[key] = data
    expected = {
        (k, p)
        for k in KERNELS
        for p in (PROFILES if k in ("Copy", "Triad") else ("base", "seq"))
    }
    if rows.keys() != expected:
        raise ValueError(f"Unexpected experiment matrix {rows.keys() ^ expected}")
    return rows


def overview(rows):
    limits = []
    for p in ("base", "seq"):
        values = {rows[k, p]["per_core_ruby_limit"] for k in KERNELS}
        if len(values) != 1:
            raise ValueError(f"Inconsistent sequencer limits in {p}")
        limits.append(values.pop())
    peak = max(rows[k, p]["useful_GBs"] for k in KERNELS for p in ("base", "seq"))
    groups = []
    for k in KERNELS:
        a, b = (rows[k, p] for p in ("base", "seq"))
        if any(a[n] != b[n] for n in RESOURCES[1:]):
            raise ValueError(f"CPU resources changed in {k}")
        base, seq = a["useful_GBs"], b["useful_GBs"]
        groups.append(f"""
        <div class="pair">
          <b>{k}</b>
          <div class="bars">
            <div><i style="width:{100 * base / peak:.3f}%"></i>{base:.2f}</div>
            <div><i class="new" style="width:{100 * seq / peak:.3f}%"></i>{seq:.2f}</div>
          </div>
          <strong>{seq / base:.2f}×</strong>
        </div>""")
    return f"""
      <p class="legend"><i></i> 基线 · {limits[0]} 槽　<i class="new"></i> 仅扩大 Ruby 入口 · {limits[1]} 槽</p>
{"".join(groups)}"""


def comparison(rows, k):
    body = []
    for p in PROFILES:
        r = rows[k, p]
        params = " / ".join(str(r[n]) for n in RESOURCES[1:])
        body.append(f"""
        <tr><th scope="row">{p}</th><td>{r["per_core_ruby_limit"]}</td><td>{params}</td>
        <td><b>{r["useful_GBs"]:.2f}</b></td><td>{r["wire_GBs"]:.2f}</td>
        <td>{r["mean_active_distinct_lines"]:.2f}</td><td>{r["active_full_pct"]:.2f}%</td>
        <td>{r["q_service_pct"]:.2f}%</td></tr>""")
    return f"""
      <div id="{k}-panel" class="panel">
      <table aria-label="{k} 资源对照">
      <thead><tr><th>{k}</th><th>入口槽</th><th>SQ / LQ / IQ / ROB</th>
      <th>有效 GB/s</th><th>链路 GB/s</th><th>并发行数</th><th>满槽时间</th><th>设备忙时</th></tr></thead>
      <tbody>{"".join(body)}</tbody></table></div>"""


PAGE = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ruby 入口与访存并行度 · MESI_Ex</title>
<style>
:root{--ink:#182e43;--muted:#52677c;--accent:#00766d;--line:#dce5e8}
*{box-sizing:border-box}
body{margin:auto;max-width:1080px;padding:32px 22px;background:#f2f6f7;color:var(--ink);
font:15px/1.65 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
header{border-top:4px solid var(--accent);padding-top:16px}
h1,h2,p{margin:0}h1{font-size:clamp(24px,4vw,35px);margin:3px 0}h2{font-size:19px}
small{font-weight:700;color:var(--accent);letter-spacing:1px}
p,footer{font-size:14px;color:var(--muted);margin-top:9px}
section{margin-top:18px;background:white;border:1px solid var(--line);border-radius:12px;padding:20px 24px}
i{display:inline-block;background:#637b99;height:10px;width:10px;border-radius:2px}
i.new{background:var(--accent)}.legend{margin:14px 0}
.pair{display:grid;grid-template-columns:60px minmax(0,1fr) 60px;gap:12px;align-items:center;border-top:1px solid var(--line);padding:9px 0}
.bars{font-size:13px;padding-right:48px}.bars>div{display:flex;align-items:center;gap:10px}
.bars i{flex:none;height:11px}.pair strong{color:var(--accent);text-align:right;font-size:17px}
input{accent-color:var(--accent);margin:18px 4px 18px 0}label{cursor:pointer;padding:4px 10px;margin-right:10px;border-radius:5px}
input:checked+label{background:#def2ee;color:#005a54;font-weight:650}input:focus-visible+label{outline:2px solid var(--accent)}
.panel{display:none;overflow-x:auto}
#Copy:checked~#Copy-panel,#Triad:checked~#Triad-panel{display:block}
table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:14px}
th,td{text-align:right;padding:9px 8px;border-bottom:1px solid var(--line)}
th:first-child{text-align:left;position:sticky;left:0;background:white}
thead th{font-size:13px;color:var(--muted)}td b{color:var(--accent)}
details{margin-top:14px;border-top:1px solid var(--line);padding-top:12px}summary,a{color:var(--accent);cursor:pointer}
footer{padding:6px 0 20px}
@media(max-width:600px){body{padding:14px 10px}section{padding:14px 12px}.pair{gap:5px;grid-template-columns:46px minmax(0,1fr) 53px}.pair strong{font-size:15px}table,.legend{font-size:12px}}
@media print{body{background:white}input,label{display:none}.panel{display:block;margin-top:14px}table{font-size:11px}}
</style></head><body>
<header><small>GEM5 V23.1　/　MESI_Ex　/　P1 追加实验</small>
<h1>Ruby 入口与访存并行度</h1>
<p>双路，每路 4 个 1 GHz RiscvO3CPU。8 线程执行 3 MiB 标量冷遍历，使用紧凑缓存和 CZ120 配置。关闭预取与设备主动访问。</p>
</header>
<section><h2>单独提高每核请求上限</h2>
<p>四个顺序内核的程序有效带宽，单位 GB/s。每组右侧给出相对 P1 基线的倍数。缓存容量、处理器资源和设备参数保持一致。</p>
__OVERVIEW__
</section>
<section><h2>分别扩大 Ruby 入口和 O3 内部资源</h2>
<p>切换计算内核，查看六种资源组合。每个普通标量请求独立占槽，同一行的多个请求可在下游合并。</p>
<input type="radio" name="kernel" id="Copy" aria-controls="Copy-panel" checked><label for="Copy">Copy</label>
<input type="radio" name="kernel" id="Triad" aria-controls="Triad-panel"><label for="Triad">Triad</label>
__TABLES__
<p>入口槽为每核 Ruby Sequencer 的请求上限。其后依次为存储队列、加载队列、指令队列和重排序缓冲区的条目数。</p>
<details><summary>如何理解满槽率、并发行数和带宽</summary>
<p>活跃窗口从每核第一笔数组请求进入 Sequencer 到最后一次返回。满槽时间是仅数组请求就占满该核入口的时间比例，按各核活跃时长加权。并发行数是在相同窗口内对每核尚未返回的不同数组缓存行数取时间平均。同一行的多个标量请求只算一行。</p>
<p>有效带宽按程序访问的数组字节计算，链路带宽统计计时区间内的缓存行数据，含写分配读。设备忙时是控制器读写服务时隙占计时区间的比例。所有带宽均使用仿真时间。</p>
</details></section>
<footer>复用 P1 的四组基线，新增十二组对照。扩大资源仅用于定位瓶颈，P1 默认配置保持不变。此处比较仿真配置，未对真实 CPU 做性能标定。　<a href="ruby-diagnosis.csv">逐组 CSV</a></footer>
</body></html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    folder = parser.parse_args().results
    rows = load(folder / "ruby-diagnosis.csv")
    page = PAGE.replace("__OVERVIEW__", overview(rows)).replace(
        "__TABLES__", "".join(comparison(rows, k) for k in ("Copy", "Triad"))
    )
    (folder / "ruby-diagnosis.html").write_text(page, encoding="utf-8")


if __name__ == "__main__":
    main()
