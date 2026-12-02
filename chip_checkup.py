# -*- coding: utf-8 -*-
"""
chip_checkup.py —— WK_C180 系列芯片一键体检工具（2026-10-21）
================================================================
目的：定期探测芯片量子比特/耦合边好坏（❌失效/🟡存疑/✅正常），
     ①作为向本源官方反馈问题的证据 ②帮实验挑靠谱比特/边、省机时。
探针：单档浅深度（读出 |0>/|1> 直测、单门 m=2、双门 CZ m=2），
     只判好坏，不算精确错误率。
判定（沿用交叉验证报告阈值）：
     超物理范围 [-1,1] / 读出 0-1 极端值      → ❌ 失效
     范围内但显著偏低（单门<0.85、双门<0.7）  → 🟡 存疑
     单门 F>=0.85、双门 F>=0.7、读出 e_q<=0.25 → ✅ 正常
产出三件套：CSV 明细 / 拓扑健康图 PNG / 终端摘要 + 机时统计；
     历史追加 health_log.csv（自动对比上次，抓间歇翻转）。

用法：
  python3 chip_checkup.py                       # dry-run：本地自检，0 机时
  python3 chip_checkup.py --go                  # 真机体检（默认 WK_C180_1）
  python3 chip_checkup.py --go --chip WK_C180_3 # 3 号机
  python3 chip_checkup.py --offline <目录>      # 离线：喂旧标定数据跑判定+图
"""
import argparse
import csv
import json
import math
import os
import random
import sys
import time

import numpy as np

if getattr(sys, 'frozen', False):    # PyInstaller exe：输出到 exe 所在文件夹
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:                                # 脚本模式：.py 所在文件夹
    HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)

if not os.environ.get('ORIGINQ_API_KEY'):
    try:
        os.environ['ORIGINQ_API_KEY'] = open(os.path.expanduser('~/.originq_key')).read().strip()
    except OSError:
        pass

# ============================================================
# 配置：芯片 → 实验区布局（体检范围默认值）
# ============================================================
CHIPS = {
    'WK_C180_1': {'backend': 'originq:WK_C180'},
    'WK_C180_2': {'backend': 'originq:WK_C180_2'},
    'WK_C180_3': {'backend': 'originq:WK_C180_3'},
}
SHOTS = 2000
SEEDS = 1            # 每对象每档 seed 数
DEPTHS = (2, 6, 10)  # 探针三档深度：健康边 F≈0.95/0.90/0.55~0.8、失效边≈0；三档互证+单调衰减检验
STAMP = time.strftime('%Y%m%d_%H%M')

# 判定阈值
TH = {'1q_good': 0.85, '1q_mid': 0.60,      # 单门 m=2 的 F
      'cz_good': 0.70, 'cz_mid': 0.40,      # 双门 m=2 的 F
      'ro_eq_bad': 0.35, 'ro_eq_mid': 0.25}  # 读出 e_q


# ============================================================
# A. 范围发现：拉取芯片当前全部耦合拓扑（唯一模式，无本地文件依赖）
# ============================================================
def discover_scope(chip):
    from uniqc.backend_adapter import find_backend
    be = CHIPS[chip]['backend']
    bi = find_backend(be)
    d = bi.to_dict()
    edges, qs = [], set()
    for e in d.get('topology') or []:
        u, v = (e.get('u'), e.get('v')) if isinstance(e, dict) else (e.u, e.v)
        edges.append((u, v)); qs.add(u); qs.add(v)
    qubits = sorted(qs)
    rng = {'chip': chip, 'backend': be, 'source': 'backend topology',
           'time': time.strftime('%F %T'),
           'qubits': qubits, 'edges': [list(e) for e in edges]}
    json.dump(rng, open(f'checkup_scope_{STAMP}.json', 'w'), indent=1)
    return bi, qubits, edges


# ============================================================
# B. 探针构建（读出 2 条/比特 + 单门 m=2×seed + 双门 m=2×seed）
# ============================================================
def build_probes(bi, qubits, edges, adj):
    import checkup_utils as CU
    from uniqc import Circuit, compile
    progs, meta = [], []
    seed0 = int(time.strftime('%y%m%d')) * 1000
    for q in qubits:                                   # 读出
        nbr = adj[q][0]
        for kind in ('g0', 'g1'):
            c = Circuit(2)
            if kind == 'g1':
                c.rphi(0, theta=math.pi, phi=0.0)
            c.measure(0)
            comp = compile(c, backend_info=bi, available_qubits=sorted([q, nbr]), level=0)
            comp, _ = CU.fix_placement(comp, {0: q})
            progs.append(comp); meta.append({'kind': 'ro', 'q': q, 'g': kind})
    for q in qubits:                                   # 单门双档（退化重抽 + 落点断言）
        for s in range(SEEDS):
            for m in DEPTHS:
                sd = seed0 + q * 100 + m * 10 + s
                while True:
                    rng_ = random.Random(sd)
                    seq = CU.draw_seq(m, rng_)
                    p_exp = CU.ideal_1q(seq)
                    # 偏置度筛选：理想分布集中度不足时 XEB 类打分不可比，换 seed
                    if max(p_exp) >= 0.85:
                        break
                    sd += 1
                c = Circuit(2)
                for th, ph, _g in seq:
                    c.rphi(0, theta=th, phi=ph)
                c.measure(0)
                comp = compile(c, backend_info=bi, available_qubits=sorted([q, adj[q][0]]), level=0)
                comp, _ = CU.fix_placement(comp, {0: q})
                meas, n_sx, n_cz = CU.parse_compiled(comp)
                assert set(meas) == {q} and n_cz == 0 and n_sx == 2 * m, \
                    f'q{q} m={m} 单门预检失败 SX={n_sx} 落点={meas}'
                progs.append(comp)
                meta.append({'kind': '1q', 'q': q, 'm': m, 'seed': s, 'p_exp': p_exp})
    for a, b in edges:                                 # 双门双档（退化重抽）
        for s in range(SEEDS):
            for m in DEPTHS:
                sd = seed0 + 500000 + a * 1000 + b * 100 + m * 10 + s
                while True:
                    rng_ = random.Random(sd)
                    s0_, s1_ = CU.draw_seq(m, rng_), CU.draw_seq(m, rng_)
                    p_exp = CU.ideal_2q(s0_, s1_)
                    if max(p_exp) >= 0.5:
                        break
                    sd += 1
                c = Circuit(2)
                for i in range(m):
                    c.rphi(0, theta=s0_[i][0], phi=s0_[i][1])
                    c.rphi(1, theta=s1_[i][0], phi=s1_[i][1])
                    c.cz(0, 1)
                c.measure(0); c.measure(1)
                from uniqc import compile as _c
                comp = _c(c, backend_info=bi, available_qubits=[a, b])
                comp, _ = CU.fix_placement(comp, {0: a, 1: b})
                meas, n_sx, n_cz = CU.parse_compiled(comp)
                assert n_cz == m and n_sx == 2 * m and set(meas) == {a, b}, \
                    f'边 {a}-{b} m={m} 预检失败 CZ={n_cz} SX={n_sx} 落点={meas}'
                progs.append(comp)
                meta.append({'kind': 'cz', 'edge': [a, b], 'm': m, 'seed': s,
                             'p_exp': p_exp,
                             'cbit': {str(meas[a]): a, str(meas[b]): b}})
    return progs, meta


# ============================================================
# D. 打分 + 判定引擎（纯函数，离线/在线共用）
# ============================================================
# 双档判定阈值：{m: (good, mid)}——m=6 健康边 F 天然低于 m=2，门槛相应下调
TH2 = {'1q': {2: (0.85, 0.60), 6: (0.80, 0.55), 10: (0.75, 0.50)},
       'cz': {2: (0.70, 0.40), 6: (0.62, 0.35), 10: (0.55, 0.30)}}


def judge2(kind, fs):
    """双档判定：fs = {m: F}。任一档超范围→❌；两档均达标→✅；
    两档均深度失败→❌；一好一坏→🟡（单档不稳定，需双点互证）"""
    name = '单门' if kind == '1q' else '双门'
    for m, f in fs.items():
        if f < -0.30 or f > 1.15:      # 噪声余量后的真超界（2000 shots 方差约 ±0.1）
            return '❌', f'{name} m={m} F={f:.3f} 超物理范围'
    TOL = 0.05                          # 过线容差：阈值边缘 0.05 内仍视为达标
    oks, lows = 0, 0
    for m, f in fs.items():
        good, mid = TH2[kind][m]
        if f >= good - TOL:
            oks += 1
        if f < mid:
            lows += 1
    detail = ' '.join(f'm={m}:{f:.3f}' for m, f in sorted(fs.items()))
    # 单调衰减检验：健康对象应 F(m) 随 m 递减；非单调提示异常涨落
    ms = sorted(fs)
    mono = all(fs[ms[i]] >= fs[ms[i+1]] - 0.06 for i in range(len(ms) - 1))
    tag = '' if mono else ' ⚠非单调'
    if lows == len(fs):
        return '❌', f'{name} {detail}（各档均失效）{tag}'
    if oks == len(fs):
        return '✅', f'{name} {detail}{tag}'
    return '🟡', f'{name} {detail}（档间不一致）{tag}'


def judge(kind, val):
    """返回 ✅/🟡/❌ 与一句话。val：读出 e_q、单门/双门 F。"""
    if kind == 'ro':
        # 全错型失效：某一边错误率极端高（|0> 全读 1 或 |1> 全读 0）
        if val['e0'] > 0.9 or val['e1'] > 0.9:
            return '❌', '读出 0/1 极端值'
        eq = val['e_q']
        if eq >= TH['ro_eq_bad']:
            return '❌', f'e_q={eq:.3f} 超限'
        if eq >= TH['ro_eq_mid']:
            return '🟡', f'e_q={eq:.3f} 偏高'
        return '✅', f'e_q={eq:.3f}'
    good, mid = (TH['1q_good'], TH['1q_mid']) if kind == '1q' else (TH['cz_good'], TH['cz_mid'])
    name = '单门' if kind == '1q' else '双门'
    # 留 ±0.05 噪声余量：单档单 seed 的 F 统计涨落约 ±0.03
    if val < -0.1 or val > 1.05:
        return '❌', f'{name} F={val:.3f} 超物理范围'
    if val >= 0.95:
        return '✅', f'{name} F={val:.3f}'
    if val < mid:
        return '❌', f'{name} F={val:.3f} 输出随机化'
    if val < good:
        return '🟡', f'{name} F={val:.3f} 显著偏低'
    return '✅', f'{name} F={val:.3f}'


def score(meta, counts_list):
    """逐条打分，按对象聚合 → 记录行列表"""
    import checkup_utils as CU
    ro_acc, f_acc = {}, {}
    for m_, counts in zip(meta, counts_list):
        if m_['kind'] == 'ro':
            dist = CU.counts_to_dist(counts, 1, 0)
            d = ro_acc.setdefault(m_['q'], {})
            d['e0' if m_['g'] == 'g0' else 'e1'] = float(dist[1] if m_['g'] == 'g0' else dist[0])
        else:
            if m_['kind'] == '1q':
                dist = CU.counts_to_dist(counts, 1, 0)
                f = CU.fxeb_neill(dist, m_['p_exp'], 2)
            else:
                cb = {int(k): v for k, v in m_['cbit'].items()}
                c0 = [k for k, v in cb.items() if v == m_['edge'][0]][0]
                c1 = [k for k, v in cb.items() if v == m_['edge'][1]][0]
                dist = CU.counts_to_dist(counts, 2, c0, c1)
                f = CU.fxeb_neill(dist, m_['p_exp'], 4)
            if f is not None:
                key = ('1q', m_['q']) if m_['kind'] == '1q' else ('cz', tuple(m_['edge']))
                f_acc.setdefault(key, {})[m_.get('m', 2)] = f
    rows = []
    for q, d in ro_acc.items():
        eq = (d['e0'] + d['e1']) / 2
        mark, note = judge('ro', {'e0': d['e0'], 'e1': d['e1'], 'e_q': eq})
        rows.append({'对象': f'q{q}', '类型': '读出', '数值': round(eq, 4), '判定': mark, '备注': note})
    for (k, obj), fs in sorted(f_acc.items()):
        mark, note = judge2(k, fs)
        name = f'q{obj}' if k == '1q' else f'{obj[0]}-{obj[1]}'
        rows.append({'对象': name, '类型': '单门' if k == '1q' else '双门',
                     '数值': round(float(np.mean(list(fs.values()))), 4),
                     '判定': mark, '备注': note})
    return rows


# ============================================================
# E. 机时统计（全分片求和！180=ms，180-3 也是 ms，单位已核实）
# ============================================================
def qpu_seconds(uniqc_tid):
    import sqlite3
    from pyqpanda3.qcloud import QCloudJob, QCloudService
    from uniqc.config import load_originq_config
    cfg = load_originq_config()
    key = cfg.get('api_key') or cfg.get('token')
    QCloudService(api_key=key)
    try:
        db = sqlite3.connect(os.path.expanduser('~/.uniqc/cache/tasks.sqlite'))
        pids = [r[0] for r in db.execute(
            'SELECT platform_task_id FROM task_shards WHERE uniqc_task_id=?', (uniqc_tid,)).fetchall()]
    except sqlite3.Error as e:
        print(f'[机时] 本地任务缓存缺失，机时按 0 计（{e}）；结果与判定不受影响')
        return 0.0
    return sum(float(QCloudJob(p).query().timing_info().get('qpuRunTime') or 0)
               for p in pids) / 1000.0


# ============================================================
# F. 可视化：拓扑健康图（节点=读出/单门，边=双门，三色）
# ============================================================
def _grid_pos(qubits):
    """180 系列网格坐标：物理编号 = 行×10 + 列（已对全部实验边验证）。
    画图取转置（x=行号 0~17 拉宽，y=列号 0~9），匹配芯片横向版图"""
    return {q: (q // 10, q % 10) for q in qubits}


def draw_health(chip, qubits, edges, rows, png_path, qpu_min=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    COLOR = {'✅': '#2ecc71', '🟡': '#f1c40f', '❌': '#e74c3c'}
    RANK = {'✅': 0, '🟡': 1, '❌': 2}
    MK = {0: '✅', 1: '🟡', 2: '❌'}
    worst = {}
    for r in rows:
        worst[r['对象']] = max(worst.get(r['对象'], -1), RANK[r['判定']])
    pos = _grid_pos(qubits)
    xs = [pos[q][0] for q in qubits]; ys = [pos[q][1] for q in qubits]
    W = max(xs) - min(xs) + 1; H = max(ys) - min(ys) + 1
    # 宽版：每格 1.05 英寸宽 × 0.95 高，整体随规模放大
    fig, ax = plt.subplots(figsize=(1.05 * W + 2, 0.95 * H + 1.6))
    e_rank = {}
    for (a, b) in edges:
        e_rank[f'{a}-{b}'] = worst.get(f'{a}-{b}', 0)
        ax.plot([pos[a][0], pos[b][0]], [-pos[a][1], -pos[b][1]],
                color=COLOR[MK[e_rank[f'{a}-{b}']]], lw=5, alpha=0.9,
                zorder=1, solid_capstyle='round')
    for q in qubits:
        c = COLOR[MK[worst.get(f'q{q}', 0)]]
        ax.scatter(pos[q][0], -pos[q][1], s=1500, color=c, zorder=2,
                   edgecolors='white', linewidths=2.5)
        ax.text(pos[q][0], -pos[q][1], str(q), ha='center', va='center',
                fontsize=11, fontweight='bold', color='#1a1a1a', zorder=3)
    n_ok = sum(1 for v in e_rank.values() if v == 0)
    q_ok = sum(1 for q in qubits if worst.get(f'q{q}', 0) == 0)
    t = f'{chip}  chip checkup  {time.strftime("%Y-%m-%d %H:%M")}'
    t += f'   qubits OK {q_ok}/{len(qubits)}   edges OK {n_ok}/{len(edges)}'
    if qpu_min is not None:
        t += f'   |   QPU {qpu_min:.1f} min'
    ax.set_title(t, fontsize=14)
    legend = [Line2D([0], [0], marker='o', color='none', markersize=13,
                     markerfacecolor=COLOR[k], markeredgecolor='white',
                     label=f'{k} 正常' if k == '✅' else (f'{k} 存疑' if k == '🟡' else f'{k} 失效'))
              for k in ('✅', '🟡', '❌')]
    ax.legend(handles=legend, loc='upper left', fontsize=12, framealpha=0.9)
    ax.set_xlim(min(xs) - 0.8, max(xs) + 0.8)
    ax.set_ylim(-(max(ys) + 0.8), -(min(ys) - 0.8))
    ax.set_aspect('equal')
    ax.set_axis_off()
    plt.tight_layout()
    plt.savefig(png_path, dpi=150, bbox_inches='tight', facecolor='white')
    print(f'[图] {png_path}')


# ============================================================
# G. 存档 + 与上次对比（health_log.csv）
# ============================================================
def save_and_diff(chip, rows, qpu_min):
    csv_path = f'chip_checkup_{STAMP}.csv'
    with open(csv_path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=['对象', '类型', '数值', '判定', '备注'])
        w.writeheader(); w.writerows(rows)
    print(f'[CSV] {csv_path}（{len(rows)} 行）')

    log_path = 'health_log.csv'
    prev = {}
    if os.path.exists(log_path):
        with open(log_path, encoding='utf-8-sig') as f:
            rd = csv.reader(f)
            for row in rd:
                # 容错：按位置解析（time, chip, n, qpu, snapshot），跳过表头/残行
                if len(row) >= 5 and row[1] == chip:
                    try:
                        prev = json.loads(row[4])
                    except Exception:
                        pass
    snap = {r['对象']: r['判定'] for r in rows}
    flips, newbad, recovered = [], [], []
    for k, v in snap.items():
        p = prev.get(k)
        if p and p != v:
            flips.append(f'{k}: {p}→{v}')
            if v == '✅':
                recovered.append(k)
            elif p == '✅':
                newbad.append(k)
    if newbad:
        print(f'[对比上次] ⚠️ 新失效: {", ".join(newbad)}')
    if recovered:
        print(f'[对比上次] ✨ 恢复: {", ".join(recovered)}')
    with open(log_path, 'a', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow([time.strftime('%F %T'), chip, len(rows), qpu_min or '',
                    json.dumps(snap, ensure_ascii=False)])
    if prev:
        print(f'[对比上次] 翻转 {len(flips)} 处: {"; ".join(flips) if flips else "无"}')
    else:
        print('[对比上次] 首次记录，已建立 health_log.csv 基线')


# ============================================================
# 离线模式：喂旧标定数据（readout/single/cz_all.json）跑判定+图
# ============================================================
def offline(dirpath, chip):
    ro = json.load(open(os.path.join(dirpath, 'readout_all.json')))
    sg = json.load(open(os.path.join(dirpath, 'single_all.json')))
    cz = json.load(open(os.path.join(dirpath, 'cz_all.json')))
    rows = []
    for q, d in ro['detail'].items():
        mark, note = judge('ro', {'e0': d['e0'], 'e1': d['e1'], 'e_q': d['e_q']})
        rows.append({'对象': f'q{q}', '类型': '读出', '数值': round(d['e_q'], 4),
                     '判定': mark, '备注': note})
    for q, e1 in sg['per_qubit'].items():
        # 单门离线：per_qubit 只有 eps1，无 F 首值 → 用 eps1 近似判定并标注
        mark = '✅' if e1 <= 0.03 else ('🟡' if e1 <= 0.06 else '❌')
        rows.append({'对象': f'q{q}', '类型': '单门(ε₁口径)', '数值': round(e1, 4),
                     '判定': mark, '备注': f'eps1={e1:.4f}（离线近似判定）'})
    for e, v in cz['eps2c'].items():
        mark = '✅' if v <= 0.08 else ('🟡' if v <= 0.15 else '❌')
        rows.append({'对象': e, '类型': '双门(ε₂ᶜ口径)', '数值': round(v, 4),
                     '判定': mark, '备注': f'eps2c={v:.4f}' + ('（93.75% 纯随机标志）' if v > 0.9 else '')})
    qubits = sorted(int(q) for q in ro['per_qubit'])
    edges = [tuple(int(x) for x in e.split('-')) for e in cz['eps2c']]
    draw_health(chip + '(离线)', qubits, edges, rows,
                f'chip_checkup_{STAMP}_offline.png')
    csv_path = f'chip_checkup_{STAMP}_offline.csv'
    with open(csv_path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=['对象', '类型', '数值', '判定', '备注'])
        w.writeheader(); w.writerows(rows)
    print(f'[CSV] {csv_path}')
    ok1 = sum(1 for r in rows if r['判定'] == '✅')
    print(f'[摘要] 共 {len(rows)} 项：✅ {ok1} ｜ ' +
          f"🟡 {sum(1 for r in rows if r['判定'] == '🟡')} ｜ " +
          f"❌ {sum(1 for r in rows if r['判定'] == '❌')}")


# ============================================================
# 主流程
# ============================================================
def run_full(chip, progress=lambda s: None):
    """GUI 一键入口：构建探针→分批提交→等待云端执行→取回判定出图。
    返回 fetch 的结果 dict（n/ok/mid/bad/qpu/png/csv/failed_batches）。"""
    bi, qubits, edges = discover_scope(chip)
    adj = {}
    for x, y in edges:
        adj.setdefault(x, []).append(y); adj.setdefault(y, []).append(x)
    for q in [q for q in qubits if q not in adj]:
        nb = [q + 1 if q + 1 in set(qubits) else q - 1]
        adj[q] = nb
    progress('构建探针（本地编译预检）')
    progs, meta = build_probes(bi, qubits, edges, adj)
    progress(f'提交 {len(progs)} 条探针上真机')
    submit_all(progs, chip, qubits, edges, meta, progress)
    progress('云端执行中（每批最长等 30 分钟），可断网等待')
    res = fetch(progress)
    progress('完成')
    return res


def main():
    ap = argparse.ArgumentParser(description='WK_C180 芯片一键体检')
    ap.add_argument('--chip', default='WK_C180_1', choices=list(CHIPS))
    ap.add_argument('--go', action='store_true', help='真机体检（默认 dry-run 自检）')
    ap.add_argument('--fetch', action='store_true', help='取回断网免疫档案并出结果')
    ap.add_argument('--offline', metavar='旧数据目录', help='离线模式：喂旧标定数据')
    a = ap.parse_args()

    if a.fetch:
        fetch()
        return
    if a.offline:
        offline(a.offline, a.chip)
        return

    bi, qubits, edges = discover_scope(a.chip)
    adj = {}
    for x, y in edges:
        adj.setdefault(x, []).append(y); adj.setdefault(y, []).append(x)
    missing = [q for q in qubits if q not in adj]
    for q in missing:                       # 孤立比特（全芯片模式可能有）
        nb = [q + 1 if q + 1 in set(qubits) else q - 1]
        adj[q] = nb
    print(f'[范围] {a.chip}: {len(qubits)} 比特 / {len(edges)} 边'
          f'（全芯片，已存证 checkup_scope_{STAMP}.json）')

    progs, meta = build_probes(bi, qubits, edges, adj)
    n_ro = sum(1 for m in meta if m['kind'] == 'ro')
    n_1q = sum(1 for m in meta if m['kind'] == '1q')
    n_cz = sum(1 for m in meta if m['kind'] == 'cz')
    print(f'[构建] 探针 {len(progs)} 条 = 读出 {n_ro} + 单门 {n_1q} + 双门 {n_cz}（预检全过）')

    if not a.go:
        print('[dry-run] 自检通过，未提交。加 --go 才真机体检（烧机时）。')
        return

    submit_all(progs, a.chip, qubits, edges, meta)
    print('回来后跑: python3 chip_checkup.py --fetch')
    return


def submit_all(progs, chip, qubits, edges, meta, progress=lambda s: None):
    """分批提交（20 条/批，绕开平台单任务规模上限）并落盘断网免疫档案。
    main --go 与 GUI run_full 共用。progress: 阶段回调（GUI 进度条用）。"""
    from uniqc import submit_batch
    BATCH = 20
    batches = []
    nb = (len(progs) + BATCH - 1) // BATCH
    for i in range(0, len(progs), BATCH):
        seg = progs[i:i + BATCH]
        tid = submit_batch(seg, backend=CHIPS[chip]['backend'], shots=SHOTS,
                           local_compile=0, cloud_compile=0)
        batches.append({'task_id': tid, 'n': len(seg)})
        progress(f'提交探针 {len(batches)}/{nb} 批')
        print(f'[提交] 批 {len(batches)}: task={tid}（{len(seg)} 条）', flush=True)
    pend = {'chip': chip, 'batches': batches, 'shots': SHOTS,
            'time': time.strftime('%F %T'),
            'qubits': qubits, 'edges': [list(e) for e in edges],
            'meta': [{k: v for k, v in m.items() if k != 'p_exp'} or m for m in meta]}
    # p_exp 必须随档（fetch 打分要用）——单独存（numpy 转 list；读出类无此键）
    for m, m0 in zip(pend['meta'], meta):
        if 'p_exp' in m0:
            m['p_exp'] = list(np.asarray(m0['p_exp'], float))
    json.dump(pend, open('pending_checkup.json', 'w'), ensure_ascii=False)
    print('[断网免疫] 任务档案 pending_checkup.json 已落盘，现在可以断网。')
    return batches


def fetch(progress=lambda s: None):
    from uniqc import wait_for_result
    p = json.load(open('pending_checkup.json'))
    counts_list = []
    tids, failed, off = [], [], 0
    bs = p.get('batches')
    if not bs:
        bs = [{'task_id': p['task_id'], 'n': p['n']}]
    for bi_, b in enumerate(bs, 1):
        progress(f'云端执行中，取回 {bi_}/{len(bs)} 批')
        try:
            print(f"[fetch] {p['chip']} 批 task={b['task_id']} 取回中...", flush=True)
            res = wait_for_result(b['task_id'], timeout=1800)
            items = res if isinstance(res, list) else (res.results if hasattr(res, 'results') else res.get('results'))
            seg = [(it.counts if hasattr(it, 'counts') else it.get('counts')) for it in items]
            assert len(seg) == b['n'], f"批 {b['task_id']} 返回 {len(seg)} != {b['n']}"
            counts_list += seg
            tids.append(b['task_id'])
        except Exception as e:
            print(f"[fetch] 批 {b['task_id']} 失败跳过: {str(e)[:80]}", flush=True)
            failed.append(b['task_id'])
        off += b['n']
    # 失败批对应的 meta 段要剔除（保持 zip 对齐）
    if failed:
        drop_off, keep_meta = 0, []
        fb = {b['task_id']: b for b in bs}
        for b in bs:
            if b['task_id'] in failed:
                drop_off += 0  # 该段被剔除
                keep_meta += [None] * b['n']
            else:
                keep_meta += p['meta'][drop_off:drop_off + b['n']] if False else []
            drop_off += b['n']
        # 重算：直接按批拼接保留段
        counts2, meta2 = [], []
        off2 = 0
        for b in bs:
            if b['task_id'] not in failed:
                meta2 += p['meta'][off2:off2 + b['n']]
            off2 += b['n']
        # counts_list 是按成功批顺序拼的，与 meta2 对齐
        p['meta'] = meta2
        print(f"[fetch] 失败 {len(failed)} 批已剔除，剩余 {len(meta2)} 条参与判定")
    rows = score(p['meta'], counts_list)
    qpu = sum(qpu_seconds(t) for t in tids)
    png_path = os.path.abspath(f'chip_checkup_{STAMP}.png')
    csv_path = os.path.abspath(f'chip_checkup_{STAMP}.csv')
    draw_health(p['chip'], p['qubits'], [tuple(e) for e in p['edges']],
                rows, png_path, qpu)
    save_and_diff(p['chip'], rows, qpu)
    ok = sum(1 for r in rows if r['判定'] == '✅')
    mid = sum(1 for r in rows if r['判定'] == '🟡')
    bad = sum(1 for r in rows if r['判定'] == '❌')
    print(f'[摘要] 共 {len(rows)} 项：✅ {ok} ｜ 🟡 {mid} ｜ ❌ {bad}')
    print(f'[机时] 本次消耗 {qpu:.1f} 秒（计费口径，全分片求和）')
    print('ALL DONE')
    # 收档完成，归档任务档案（解除 GUI 对新体检的拦截，档案留底可查）
    if os.path.exists('pending_checkup.json'):
        os.replace('pending_checkup.json',
                   f'pending_done_{time.strftime("%Y%m%d_%H%M%S")}.json')
    return {'n': len(rows), 'ok': ok, 'mid': mid, 'bad': bad, 'qpu': qpu,
            'png': png_path, 'csv': csv_path, 'failed_batches': failed}


if __name__ == '__main__':
    main()
