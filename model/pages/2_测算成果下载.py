from pathlib import Path
import json
import streamlit as st

st.set_page_config(page_title='测算成果下载', layout='centered')
st.title('测算成果下载')
st.write('点击下方按钮，通过浏览器将压缩包保存到当前使用的电脑。')
root = Path(__file__).resolve().parents[2]
from streamlit.runtime import get_instance
def direct_download(file, mime, download_name):
    return get_instance().media_file_mgr.add(
        str(file), mime, coordinates=f'personal-results-direct/{download_name}',
        file_name=download_name, is_for_static_download=True)

jiangwei_archive = (
    root / '批量测算/江西江维高科_新电价定容_20261110/资本金6%达标版'
    / '江西江维高科_资本金6%达标推荐_四文件.zip'
)
if jiangwei_archive.is_file():
    st.subheader('江西江维高科｜新电价定容成果')
    st.link_button('下载江维高科四文件 ZIP',
                   direct_download(jiangwei_archive, 'application/zip', 'jiangwei_results_6pct_20261110.zip'),
                   type='primary', use_container_width=True)
    st.caption('含更新后的总报告、测算底表和两份标准输入。')
    st.divider()

project_archive = root / '个人光储工程_project_20261110.zip'
headers = st.context.headers
host = headers.get('Host', '')
is_local = host in {'127.0.0.1:18888', 'localhost:18888'} and not any(
    name.lower().startswith(('cf-', 'x-forwarded-')) for name in headers)
if is_local and project_archive.is_file():
    st.subheader('个人光储工程')
    st.link_button('下载个人工程 project 文件夹 ZIP',
                   direct_download(project_archive, 'application/zip', 'personal_pv_storage_project.zip'),
                   type='primary', use_container_width=True)
    st.caption(f'约 {project_archive.stat().st_size / 1024**2:.0f} MiB，包含工程代码、数据和文档。')
    st.divider()

latest_reports = root / '批量测算/尧都100MW_报价简版与内部详版_20261109/尧都100MW_速查简版与内部详版.zip'
if latest_reports.is_file():
    st.subheader('尧都100MW｜简版、内部详版及测算底稿')
    st.link_button('下载更新后的两版报告及配套底稿 ZIP',
                   direct_download(latest_reports, 'application/zip', 'yaodu_reports_20261109.zip'),
                   type='primary', use_container_width=True)
    st.divider()

batch6 = root / '批量测算/尧都100MW_逐容量报告重整_20261105'
try:
    v6 = (batch6 / '核验完成.json').is_file() and json.loads((batch6 / '核验完成.json').read_text()).get('完成') is True
except (OSError, ValueError):
    v6 = False
batch5 = root / '批量测算/尧都100MW_配储40至80_四档造价_20261105'
try:
    v5 = (batch5 / '核验完成.json').is_file() and json.loads((batch5 / '核验完成.json').read_text()).get('完成') is True
except (OSError, ValueError):
    v5 = False
ready4 = root / '批量测算/尧都100MW_两小时_三机制_25年_20261105/核验完成.json'
try:
    v4 = ready4.is_file() and json.loads(ready4.read_text()).get('完成') is True
except (OSError, ValueError):
    v4 = False
ready = root / '批量测算/尧都100MW_租金53.61_期满三档_20261104/核验完成.json'
try:
    latest = ready.is_file() and json.loads(ready.read_text()).get('完成') is True
except (OSError, ValueError):
    latest = False
filename = 'yaodu_results_20261105_v5.zip' if v5 else ('yaodu_results_20261105_v4.zip' if v4 else ('yaodu_results_20261104_v3.zip' if latest else 'yaodu_results_20261104_v2.zip'))
if v6:
    filename = 'yaodu_results_20261105_v6.zip'
path = root / filename
if path.is_file():
    if v6:
        st.write('最新报告：逐容量完整版（v6），沿用v5已核验测算结果，仅重新整理展示，未重新测算。')
        st.write('第六章列出20～160兆瓦时各固定容量的1080组6%门槛报价；第八章列出全部7560个逐容量造价—收益率—机制报价敏感性点。最终推荐仍限定在80～160兆瓦时。')
        label = '下载逐容量完整版报告及测算成果 ZIP（v6）'
    elif v5:
        st.write('最新测算：两小时系统，20～160兆瓦时按10递增，完整保留15个容量；最终推荐限定80～160兆瓦时，即光伏交流100兆瓦的40%～80%配储功率比例。')
        st.write('储能造价0.55/0.60/0.65/0.70元/瓦时，基准0.65；三种机制参与方式、三档期满市场收入，均运营25年，第13年更换整个直流侧。')
        st.caption('1620组基准收益、7560组报价敏感性点；造价—收益率—机制报价以表格展示，结论包含推荐配储方案。')
        label = '下载全容量测算·40%～80%配储推荐 ZIP（v5）'
    elif v4:
        st.write('最新测算：仅两小时系统，三种机制参与方式；光伏和储能均运营25年，第13年更换整个直流侧。')
        st.write('光伏造价2.20/2.35/2.50元/瓦、储能造价0.55/0.60/0.65元/瓦时；租金53.61万元/年，期满市场收入100%/90%/80%。')
        st.caption('567组基准收益、2646组机制报价敏感性、6%门槛报价及对应资本金收益率，含三维敏感性分析。')
        label = '下载两小时·三机制·25年测算成果 ZIP（v4）'
    elif latest:
        st.write('最新测算：土地租金53.61万元/年，机制期满后市场收入100%、90%、80%三档；两小时/四小时、拿/不拿补差，共756组组合。')
        label = '下载租金53.61及期满三档测算成果 ZIP（v3）'
    else:
        st.write('综合对比版：拿与不拿补差在同一表格中分析，全部测算结果后统一给出结论。')
        label = '下载综合对比版测算成果 ZIP（v2）'
    st.caption(f'含总报告、分类报告、Excel、标准输入和核验记录；约 {path.stat().st_size / 1024**2:.1f} MB。')
    st.download_button(label, data=path.read_bytes(), file_name=filename, mime='application/zip',
                       on_click='ignore', use_container_width=True)
    # A native link avoids the download widget's frontend event handling.
    # Use the existing same-origin media route so forwarded preview ports work.
    direct_zip = direct_download(path, 'application/zip', filename)
    st.link_button('直接下载压缩包（原按钮无反应时使用）', direct_zip,
                   type='primary', use_container_width=True)
    st.caption('直接下载将在新标签页发起文件请求；保存到当前电脑的位置由浏览器决定。')
    if v5 or v6:
        summary_folder = (batch6 if v6 else batch5) / '交付文件/00_总报告与汇总'
        st.write('也可单独下载报告及汇总表：')
        separate_files = [
            ('Word综合总报告', '尧都100MW_全容量测算与配储区间推荐_综合总报告.docx',
             'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'yaodu_report_v5.docx'),
            ('PDF综合总报告', '尧都100MW_全容量测算与配储区间推荐_综合总报告.pdf',
             'application/pdf', 'yaodu_report_v5.pdf'),
            ('Excel全情景测算汇总', '全情景测算汇总.xlsx',
             'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'yaodu_results_summary_v5.xlsx'),
            ('Excel推荐配储方案', '推荐配储方案.xlsx',
             'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'yaodu_recommended_storage_v5.xlsx'),
        ]
        if v6:
            separate_files = [(text, local_name, mime, download_name.replace('_v5.', '_v6.'))
                              for text, local_name, mime, download_name in separate_files]
            separate_files.append(('Excel逐容量底价与造价收益报价联动表', '逐容量机制底价与造价收益报价联动表.xlsx',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'yaodu_all_capacity_tables_v6.xlsx'))
        for text, local_name, mime, download_name in separate_files:
            file = summary_folder / local_name
            if file.is_file():
                st.link_button(f'{text}（{file.stat().st_size / 1024**2:.2f} MB）',
                               direct_download(file, mime, download_name), use_container_width=True)
    st.info('如果内置预览仍无下载提示，可在系统浏览器中打开同一页面，使用“直接下载压缩包”；也可先下载上面的单个报告。')
    if v5 or v6:
        st.divider()
        st.subheader('机制报价与收益率交互曲线')
        st.caption('曲线只在80～160兆瓦时推荐区间内择优；完整20～160兆瓦时结果见压缩包。原报价表保留在图下。')
        data_path = (batch6 if v6 else batch5) / '交付文件/00_总报告与汇总/汇总结果.json'
        @st.cache_data(show_spinner=False)
        def load_result(path, modified):
            return json.loads(Path(path).read_text())
        result = load_result(str(data_path), data_path.stat().st_mtime_ns)
        factor = st.selectbox('第11至25个运营年市场收入系数', [1.0, .9, .8], format_func=lambda x: f'{x:.0%}')
        pc = st.selectbox('光伏造价（元/瓦，直流容量口径）', [2.5, 2.35, 2.2])
        sc = st.selectbox('储能造价（元/瓦时）', [.65, .55, .60, .70])
        import pandas as pd
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
        names = ['光伏储能均不拿机制补差', '光伏拿储能不拿机制补差', '光伏储能均拿机制补差']
        def selected(rows, mode):
            return [r for r in rows if r['factor'] == factor and r['mode'] == mode and r['pv_cost'] == pc and r['storage_cost'] == sc and 80 <= r['capacity'] <= 160]
        market = max(selected(result['baseline'], 0), key=lambda r: r['npv'])
        prices = [.10, .15, .20, .25, .30, .35, .40]
        fig = make_subplots(rows=2, cols=1, subplot_titles=['全投资税后内部收益率', '资本金内部收益率'], vertical_spacing=.15)
        table_rows = []
        for mode, color in [(0, '#777777'), (1, '#315d86'), (2, '#b37e25')]:
            rows = selected(result['curves'], mode) if mode else []
            chosen = [max([r for r in rows if r['price'] == p], key=lambda r: r['npv']) for p in prices] if mode else [market] * len(prices)
            for j, metric in enumerate(['total_irr', 'equity_irr'], 1):
                fig.add_trace(go.Scatter(x=prices, y=[r[metric] * 100 if r[metric] is not None else None for r in chosen],
                    name=names[mode] + ('（固定零报价参照）' if mode == 0 else ''), mode='lines+markers',
                    line=dict(color=color, dash='dot' if mode == 0 else 'solid'), showlegend=j == 1,
                    customdata=[[r['capacity'], r['capacity'] / 2] for r in chosen],
                    hovertemplate='报价：%{x:.4f}元/千瓦时<br>内部收益率：%{y:.3f}%<br>容量：%{customdata[0]}兆瓦时<br>功率：%{customdata[1]}兆瓦<extra>%{fullData.name}</extra>'), row=j, col=1)
            for price, r in zip(prices, chosen):
                table_rows.append({'机制参与方式': names[mode], '实际机制报价（元/千瓦时）': 0 if mode == 0 else price,
                    '曲线横轴报价（元/千瓦时）': price, '储能容量（兆瓦时）': r['capacity'],
                    '全投资税后内部收益率（%）': None if r['total_irr'] is None else r['total_irr'] * 100,
                    '资本金内部收益率（%）': None if r['equity_irr'] is None else r['equity_irr'] * 100})
        fig.add_hline(y=6, row=1, col=1, line_dash='dash', line_color='#444444')
        fig.update_xaxes(title='机制报价（元/千瓦时）', tickvals=prices)
        fig.update_yaxes(title='内部收益率（%）')
        fig.update_layout(height=780, legend=dict(orientation='h', y=-.15), margin=dict(t=65, b=130))
        st.plotly_chart(fig, use_container_width=True)
        st.caption('连线来自实际计算点；均不拿补差为固定零报价参照。逐报价按净现值择优，容量可能变化。')
        st.dataframe(pd.DataFrame(table_rows), hide_index=True, use_container_width=True)
        quote_rows = []
        for r in [r for r in result['optimal_floors'] if r['factor'] == factor and r['mode'] in (1, 2) and r['pv_cost'] == pc and r['storage_cost'] == sc]:
            quote_rows.append({'机制参与方式': names[r['mode']], '6%门槛机制报价（元/千瓦时）': r.get('quote'),
                '对应容量（兆瓦时）': r.get('capacity'), '全投资税后内部收益率（%）': None if r.get('total_irr') is None else r['total_irr'] * 100,
                '资本金内部收益率（%）': None if r.get('equity_irr') is None else r['equity_irr'] * 100, '核验结论': r['message']})
        st.dataframe(pd.DataFrame(quote_rows), hide_index=True, use_container_width=True)
else:
    st.error('测算压缩包暂不可用。')
