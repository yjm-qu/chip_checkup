# -*- coding: utf-8 -*-
"""
checkup_utils.py —— 芯片体检工具库（无状态纯函数集，2026-11-30 定稿）
====================================================================
从 XEB 实验库抽出（calib_full_13.py 8 个 + calibrate_real.py 1 个），
只收录体检在用函数，使体检程序自足、不依赖实验代码库（打包边界清晰）。
全部无状态：同样输入必得同样输出，不依赖运行环境，离线/在线共用同一套。

三组：
  线路与分布  draw_seq / ideal_1q / ideal_2q / counts_to_dist
  打分        self_entropy / cross_entropy / fxeb_neill
  编译解析    parse_compiled / fix_placement
（内部辅助：rphi_matrix / parse_norm_used；fix_placement 内部惰性加载 uniqc）
"""
import math
import re

import numpy as np

# ------------------------------------------------------------
# 常量：π/2 门三件套（sqrtX/sqrtY/sqrtW 的方位角）
# ------------------------------------------------------------
THETA = math.pi / 2
PHI = {'sqrtX': 0.0, 'sqrtY': math.pi / 2, 'sqrtW': math.pi / 4}

_QRE = re.compile(r'q\[(\d+)\]')


# ============================================================
# 一、线路与分布
# ============================================================
def rphi_matrix(theta, phi):
    c, s = math.cos(theta / 2), math.sin(theta / 2)
    return np.array([[c, -1j * np.exp(-1j * phi) * s],
                     [-1j * np.exp(1j * phi) * s, c]])


def draw_seq(m, rng):
    """生成随机门序列：每步从三选一且与上一步不重复（同种子必可复现）"""
    seq, prev = [], None
    for _ in range(m):
        g = rng.choice([g for g in PHI if g != prev])
        prev = g
        seq.append((THETA, PHI[g], g))
    return seq


def ideal_1q(seq):
    """单门串的理想输出分布：态矢逐门左乘演化"""
    v = np.array([1, 0], dtype=complex)
    for theta, phi, _g in seq:
        v = rphi_matrix(theta, phi) @ v
        v = v / np.linalg.norm(v)
    return np.abs(v) ** 2


def ideal_2q(seq0, seq1):
    """双门串的理想输出分布：4 维态矢，每层两端各演化一门 + CZ 相位"""
    v = np.array([1, 0, 0, 0], dtype=complex)
    for k in range(len(seq0)):
        v2 = v.reshape(2, 2)
        v2 = rphi_matrix(*seq0[k][:2]) @ v2
        v2 = v2 @ rphi_matrix(*seq1[k][:2]).T
        v2[1, 1] *= -1
        v = v2.flatten()
        v = v / np.linalg.norm(v)
    return np.abs(v) ** 2


def counts_to_dist(counts, n_bits, cbit0, cbit1=None):
    """uniqc counts -> 概率分布；1 比特 idx=bit(cbit0)，2 比特 idx=q0+2*q1"""
    out = {}
    for k, c in counts.items():
        s = str(k).strip()
        if s[:2].lower() == '0b':
            v = int(s[2:], 2)
        else:
            try:
                v = int(s, 2)
            except ValueError:
                v = int(s)
        if n_bits == 1:
            idx = (v >> cbit0) & 1
        else:
            idx = ((v >> cbit0) & 1) + 2 * ((v >> cbit1) & 1)
        out[idx] = out.get(idx, 0) + c
    tot = sum(out.values())
    return np.array([out.get(i, 0) / tot for i in range(2 ** n_bits)])


# ============================================================
# 二、打分
# ============================================================
def self_entropy(p):
    p = np.asarray(p, float)
    m = p > 0
    return float(-np.sum(p[m] * np.log2(p[m])))


def cross_entropy(p, qv):
    p, qv = np.asarray(p, float), np.asarray(qv, float)
    m = (p > 0) & (qv > 0)
    return float(-np.sum(p[m] * np.log2(qv[m])))


def fxeb_neill(p_meas, p_exp, d):
    """Neill 相对熵保真度：完全吻合=1、完全随机=0；分母近 0 返回 None"""
    p_in = np.full(len(p_exp), 1.0 / d)
    num = cross_entropy(p_in, p_exp) - cross_entropy(p_meas, p_exp)
    den = cross_entropy(p_in, p_exp) - self_entropy(p_exp)
    if abs(den) < 1e-12:
        return None
    return num / den


# ============================================================
# 三、编译解析
# ============================================================
def parse_compiled(comp):
    """MEASURE 行 -> {物理号: cbit}；并数 SX/CZ 脉冲"""
    meas, n_sx, n_cz = {}, 0, 0
    for line in comp.originir.split('\n'):
        line = line.strip()
        if line.startswith('MEASURE'):
            parts = line[7:].strip().split(',')
            q = int(parts[0].split('[')[1].split(']')[0])
            cb = int(parts[1].split('[')[1].split(']')[0])
            meas[q] = cb
        else:
            up = line.upper()
            if 'SX' in up:
                n_sx += 1
            if up.startswith('CZ'):
                n_cz += 1
    return meas, n_sx, n_cz


def parse_norm_used(comp):
    """返回 (norm{cbit->物理q}, 使用的物理比特集合)"""
    norm, used = {}, set()
    for line in comp.originir.split('\n'):
        line = line.strip()
        for m in _QRE.finditer(line):
            used.add(int(m.group(1)))
        if line.startswith('MEASURE'):
            parts = line[7:].strip().split(',')
            q = int(parts[0].split('[')[1].split(']')[0])
            cb = int(parts[1].split('[')[1].split(']')[0])
            norm[cb] = q
    return norm, used


def fix_placement(comp, target):
    """核验编译放置; 退化则文本改号到目标比特。target: {cbit: 物理比特}。"""
    from uniqc import Circuit
    norm, used = parse_norm_used(comp)
    if set(used) == set(target.values()):
        return comp, norm
    mapping = {q: target[cb] for cb, q in norm.items()}
    lines = []
    for line in comp.originir.split('\n'):
        if line.strip().startswith('QINIT'):
            line = 'QINIT %d' % (max(mapping.values()) + 1)
        else:
            line = _QRE.sub(lambda m: 'q[%d]' % mapping.get(int(m.group(1)),
                                                            int(m.group(1))), line)
        lines.append(line)
    new_o = '\n'.join(lines)
    new_comp = Circuit.from_originir(new_o)
    norm2, used2 = parse_norm_used(new_comp)
    assert set(used2) == set(target.values()), '改号后仍越界: %s' % sorted(used2)
    return new_comp, norm2
