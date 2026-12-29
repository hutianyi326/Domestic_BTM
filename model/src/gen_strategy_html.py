# -*- coding: utf-8 -*-
"""
光储一体优化定容模型 — 8760h 策略时序 HTML
融和元储

4 个面板：
  1) 电价（节点 + 结算）
  2) 光伏理论 / 实发 / 弃电
  3) 充放电策略（弃电充 + 转移充 + 放电）
  4) SOC
下拉框：选储能容量场景 + 选周。

用法:
    python gen_strategy_html.py
    python gen_strategy_html.py --dur 4
    python gen_strategy_html.py --xlsx <path>
"""
import argparse, json, os, sys
from pathlib import Path
from datetime import datetime
import pandas as pd
import openpyxl


def _read_log(xlsx_path: Path, sheet_name: str):
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb[sheet_name]
    headers = [ws.cell(3, c).value for c in range(1, ws.max_column + 1)]
    rows = []
    for r in range(4, ws.max_row + 1):
        rows.append([ws.cell(r, c).value for c in range(1, ws.max_column + 1)])
    df = pd.DataFrame(rows, columns=headers)
    df['日期'] = pd.to_datetime(df['日期'])
    df['时']   = pd.to_numeric(df['时'], errors='coerce').fillna(0).astype(int)
    return df.sort_values(['日期', '时']).reset_index(drop=True)


def _prep(df: pd.DataFrame, label: str):
    df = df.copy()
    df['月'] = df['日期'].dt.month
    n = len(df)
    labels = (df['月'].astype(str) + '/' + df['日期'].dt.day.astype(str) +
              ' ' + df['时'].astype(str).str.zfill(2) + ':00').tolist()
    boundaries = []
    prev = None
    for i, m in enumerate(df['月']):
        if m != prev:
            boundaries.append({'idx': i, 'month': int(m)})
            prev = m
    weeks = []
    for ws in range(0, n, 168):
        we = min(ws + 168, n)
        a = labels[ws].split(' ')[0]; b = labels[we - 1].split(' ')[0]
        weeks.append({'start': ws, 'end': we, 'label': f'{a} ~ {b}'})

    return {
        'label': label, 'n': n, 'x_labels': labels,
        'price_node':    df['节点电价(元/kWh)'].astype(float).round(4).tolist(),
        'price_settled': df['结算电价(元/kWh)'].astype(float).round(4).tolist(),
        'pv_theo':       df['光伏理论(kW)'].astype(float).clip(lower=0).round(0).astype(int).tolist(),
        'pv_actual':     df['光伏实发(kW)'].astype(float).clip(lower=0).round(0).astype(int).tolist(),
        'curtail':       df['弃电量(kW)'].astype(float).clip(lower=0).round(0).astype(int).tolist(),
        'chg_curt':      df['弃电充电(kW)'].astype(float).round(0).astype(int).tolist(),
        'chg_nonc':      df['转移充电(kW)'].astype(float).round(0).astype(int).tolist(),
        'discharge':     (-df['放电(kW)'].astype(float)).round(0).astype(int).tolist(),
        'soc':           df['SOC(kWh)'].astype(float).round(0).astype(int).tolist(),
        'boundaries': boundaries, 'weeks': weeks,
    }


def _stats(df: pd.DataFrame):
    chg_curt = df['弃电充电(kW)'].astype(float).values
    chg_nonc = df['转移充电(kW)'].astype(float).values
    dis      = df['放电(kW)'].astype(float).values
    p_settled= df['结算电价(元/kWh)'].astype(float).values
    pv_theo  = df['光伏理论(kW)'].astype(float).values
    pv_act   = df['光伏实发(kW)'].astype(float).values
    curt     = df['弃电量(kW)'].astype(float).values
    chg_total = chg_curt + chg_nonc
    return {
        '总充电时数(h)': int((chg_total > 1).sum()),
        '放电时数(h)':   int((dis > 1).sum()),
        '弃电充(GWh)':   chg_curt.sum() / 1e6,
        '转移充(GWh)':   chg_nonc.sum() / 1e6,
        '放电(GWh)':     dis.sum() / 1e6,
        '弃电充比例':    f'{(chg_curt.sum() / chg_total.sum() if chg_total.sum() > 0 else 0):.1%}',
        '光伏理论(GWh)': pv_theo.sum() / 1e6,
        '光伏实发(GWh)': pv_act.sum()  / 1e6,
        '原始弃电(GWh)': curt.sum()    / 1e6,
        '弃电率':        f'{(curt.sum() / pv_theo.sum() if pv_theo.sum() > 0 else 0):.1%}',
        '年套利收益(万元)': (dis * p_settled).sum() / 1e4 - (chg_nonc * p_settled).sum() / 1e4,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dur', type=int, default=2, choices=[2, 4])
    parser.add_argument('--xlsx', default=None)
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    out_dir = root / 'output'
    out_dir.mkdir(exist_ok=True)

    if args.xlsx:
        xlsx_path = Path(args.xlsx)
    else:
        cands = sorted(out_dir.glob(f'光储优化结果_{args.dur}h_*.xlsx'),
                       key=lambda p: p.stat().st_mtime)
        if not cands:
            print(f'✗ 未找到 output/光储优化结果_{args.dur}h_*.xlsx')
            sys.exit(1)
        xlsx_path = cands[-1]

    print(f'[读取] {xlsx_path.name}')
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    log_sheets = [s for s in wb.sheetnames if s.startswith('log_')]
    print(f'  log sheets: {log_sheets}')

    scenarios  = []
    stats_rows = []
    for sn in log_sheets:
        df = _read_log(xlsx_path, sn)
        if len(df) != 8760:
            print(f'  ⚠ {sn}: {len(df)} 行')
        label = sn.replace('log_', '').replace('★最优', ' ★最优').replace('MWh', ' MWh')
        scenarios.append(_prep(df, label))
        stats_rows.append((label, _stats(df)))
        print(f'  ✓ {sn}: {len(df)} 行 → {label}')

    out_html = out_dir / f'光储策略时序_8760h_{args.dur}h_{datetime.now().strftime("%m%d")}.html'

    H = []
    H.append("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<title>光储一体优化定容模型 策略时序 (8760h)</title>
<script src="https://cdn.plot.ly/plotly-2.27.0.min.js"></script>
<style>
body { font-family:'Microsoft YaHei',sans-serif; max-width:1800px; margin:0 auto; padding:20px; background:#f5f5f5 }
h1 { color:#1a5276; border-bottom:3px solid #2e86c1; padding-bottom:10px }
h2 { color:#2e86c1; margin-top:24px }
.note { color:#666; font-size:13px }
.chart-box { background:#fff; border-radius:8px; padding:14px; margin:16px 0; box-shadow:0 2px 8px rgba(0,0,0,0.08) }
select { padding:6px 12px; font-size:14px; border-radius:4px; border:1px solid #ccc; margin:4px }
</style></head><body>
""")
    H.append(f'<h1>光储一体优化定容模型 — 策略时序（dur={args.dur}h, 8760h）</h1>')
    H.append(f'<p class="note">融和元储 &nbsp;|&nbsp; 生成: {datetime.now().strftime("%Y-%m-%d %H:%M")}'
             f'&nbsp;|&nbsp; 数据源: {xlsx_path.name}</p>')

    # 全年统计表
    H.append('<table style="border-collapse:collapse;margin:8px 0;font-size:13px;width:100%">'
             '<tr style="background:#2e86c1;color:#fff">'
             '<th style="padding:7px 9px">场景</th>'
             '<th style="padding:7px 9px">充电时数</th><th style="padding:7px 9px">放电时数</th>'
             '<th style="padding:7px 9px">弃电充 GWh</th><th style="padding:7px 9px">转移充 GWh</th>'
             '<th style="padding:7px 9px">放电 GWh</th><th style="padding:7px 9px">弃电充占比</th>'
             '<th style="padding:7px 9px">光伏理论 GWh</th><th style="padding:7px 9px">光伏实发 GWh</th>'
             '<th style="padding:7px 9px">原始弃电 GWh</th><th style="padding:7px 9px">弃电率</th>'
             '<th style="padding:7px 9px">年套利收益(万元)</th></tr>')
    for i, (label, s) in enumerate(stats_rows):
        bg = '#f9f9f9' if i % 2 else '#ffffff'
        H.append(f'<tr style="background:{bg}">')
        H.append(f'<td style="padding:6px 9px;font-weight:bold">{label}</td>')
        H.append(f'<td style="padding:6px 9px;text-align:right">{s["总充电时数(h)"]:,}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["放电时数(h)"]:,}</td>')
        H.append(f'<td style="padding:6px 9px;text-align:right">{s["弃电充(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["转移充(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["放电(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["弃电充比例"]}</td>')
        H.append(f'<td style="padding:6px 9px;text-align:right">{s["光伏理论(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["光伏实发(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["原始弃电(GWh)"]:.2f}</td>'
                 f'<td style="padding:6px 9px;text-align:right">{s["弃电率"]}</td>')
        H.append(f'<td style="padding:6px 9px;text-align:right">{s["年套利收益(万元)"]:,.1f}</td>')
        H.append('</tr>')
    H.append('</table>')

    H.append('<div>')
    H.append('储能容量：<select id="scenarioSelect" onchange="updateChart()">')
    for i, d in enumerate(scenarios):
        H.append(f'<option value="{i}">{d["label"]}</option>')
    H.append('</select>')
    H.append('&nbsp;&nbsp; 时段：<select id="weekSelect" onchange="updateChart()">')
    H.append('<option value="-1">全部时段（全年 8760h）</option>')
    H.append('</select>')
    H.append('</div>')
    H.append('<div id="chart" class="chart-box"></div>')

    H.append('<script>')
    H.append(f'var chartData = {json.dumps(scenarios, ensure_ascii=False)};')
    H.append(r"""
var lastIdx = -1;
function updateChart() {
    var idx = parseInt(document.getElementById('scenarioSelect').value);
    var wk  = parseInt(document.getElementById('weekSelect').value);
    var d   = chartData[idx];
    if (idx !== lastIdx) {
        lastIdx = idx;
        var ws = document.getElementById('weekSelect');
        ws.innerHTML = '<option value="-1">全部时段（全年 8760h）</option>';
        for (var w = 0; w < d.weeks.length; w++) {
            var opt = document.createElement('option');
            opt.value = w; opt.text = '第'+(w+1)+'周: '+d.weeks[w].label;
            ws.appendChild(opt);
        }
    }
    var xs = 0, xe = d.x_labels.length;
    if (wk >= 0 && wk < d.weeks.length) {
        xs = d.weeks[wk].start; xe = d.weeks[wk].end;
    }
    var N = xe - xs;
    var xIdx = Array.from({length:N}, function(_, i){return i});
    var sl = function(a){ return a.slice(xs, xe) };
    var lbl = sl(d.x_labels);

    var traces = [
        {x:xIdx, y:sl(d.price_node), type:'scatter', mode:'lines',
         name:'节点电价', line:{color:'#85c1e9', width:1, dash:'dot'}, yaxis:'y1',
         text:lbl, hovertemplate:'%{text}<br>节点价: %{y:.4f}<extra></extra>'},
        {x:xIdx, y:sl(d.price_settled), type:'scatter', mode:'lines',
         name:'结算电价', line:{color:'#2e86c1', width:1.5}, yaxis:'y1',
         text:lbl, hovertemplate:'%{text}<br>结算价: %{y:.4f}<extra></extra>'},
        {x:xIdx, y:sl(d.pv_theo), type:'scatter', mode:'lines',
         name:'光伏理论(应发)', line:{color:'#f5b041', width:1, dash:'dot'}, yaxis:'y2',
         text:lbl, hovertemplate:'%{text}<br>理论: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.pv_actual), type:'scatter', mode:'lines',
         name:'光伏实发', line:{color:'#e67e22', width:1.2}, fill:'tozeroy',
         fillcolor:'rgba(230,126,34,0.10)', yaxis:'y2',
         text:lbl, hovertemplate:'%{text}<br>实发: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.curtail), type:'scatter', mode:'lines',
         name:'弃电量', line:{color:'#8e44ad', width:1.2}, fill:'tozeroy',
         fillcolor:'rgba(142,68,173,0.18)', yaxis:'y2',
         text:lbl, hovertemplate:'%{text}<br>弃电: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.chg_curt), type:'bar',
         name:'弃电充', marker:{color:'rgba(243,156,18,0.78)'}, yaxis:'y3',
         text:lbl, hovertemplate:'%{text}<br>弃电充: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.chg_nonc), type:'bar',
         name:'转移充', marker:{color:'rgba(52,152,219,0.78)'}, yaxis:'y3',
         text:lbl, hovertemplate:'%{text}<br>转移充: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.discharge), type:'bar',
         name:'放电', marker:{color:'rgba(231,76,60,0.78)'}, yaxis:'y3',
         text:lbl, hovertemplate:'%{text}<br>放电: %{y:,.0f} kW<extra></extra>'},
        {x:xIdx, y:sl(d.soc), type:'scatter', mode:'lines',
         name:'SOC', line:{color:'#27ae60', width:1.5}, fill:'tozeroy',
         fillcolor:'rgba(39,174,96,0.15)', yaxis:'y4',
         text:lbl, hovertemplate:'%{text}<br>SOC: %{y:,.0f} kWh<extra></extra>'},
    ];

    var shapes = [], tickv = [], tickt = [];
    for (var i = 0; i < d.boundaries.length; i++) {
        var bIdx = d.boundaries[i].idx - xs;
        if (bIdx < 0 || bIdx >= N) continue;
        if (bIdx > 0) {
            shapes.push({type:'line', xref:'x', yref:'paper',
                x0:bIdx, x1:bIdx, y0:0, y1:1,
                line:{color:'rgba(0,0,0,0.18)', width:1, dash:'dot'}});
        }
        tickv.push(bIdx); tickt.push(d.boundaries[i].month + '月');
    }

    var layout = {
        title: {text: d.label + (wk>=0 ? '  ['+d.weeks[wk].label+']' : '  [全年 8760h]'), font:{size:14}},
        height: 920,
        margin: {l:65, r:65, t:55, b:50},
        xaxis:  {tickvals:tickv, ticktext:tickt, tickangle:0, showgrid:false, range:[0, N-1]},
        yaxis:  {domain:[0.78, 1.00], title:'电价 (元/kWh)',         titlefont:{size:11}, zeroline:true},
        yaxis2: {domain:[0.52, 0.74], title:'光伏出力 / 弃电 (kW)',  titlefont:{size:11}, rangemode:'tozero'},
        yaxis3: {domain:[0.26, 0.48], title:'充/放电 (kW)',          titlefont:{size:11}, zeroline:true},
        yaxis4: {domain:[0.00, 0.22], title:'SOC (kWh)',             titlefont:{size:11}, rangemode:'tozero'},
        shapes: shapes,
        barmode: 'relative',
        legend: {orientation:'h', y:1.10, x:0.5, xanchor:'center'},
        hovermode: 'closest',
    };
    Plotly.react('chart', traces, layout, {responsive:true});
}
document.addEventListener('DOMContentLoaded', function(){ updateChart(); });
</script>
""")
    H.append('</body></html>')

    out_html.write_text('\n'.join(H), encoding='utf-8')
    print(f'\n✓ 已生成: {out_html} ({out_html.stat().st_size//1024} KB)')


if __name__ == '__main__':
    main()
