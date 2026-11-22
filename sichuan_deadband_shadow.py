#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""水电修正'死区 vs 全修正'影子评估（只读，一次性复核用）

背景(2026-11-22):
  日报 _hydro_bias_correction() 对 昨日实际/今日预测 比值设 0.85/1.15 死区,
  死区内 corr=1.0（按原始预测展示）。实测 147 天（2026-06-11~11-21）:
    净缺口 MAE  死区 3,597MW  vs 全修正 2,459MW
    DM=+7.01(全期,显著) / +3.91(近60天,显著) / +1.43(近30天,不显著)
  按"双窗口"规矩不当场改，先观察 2 周再复核。

判据(与用户约定的铁律一致):
  全期显著 且 近30天显著 且 方向一致(全修正更优) → 建议改
  否则 → 维持现状，继续观察

用法: python3 sichuan_deadband_shadow.py [--asof YYYY-MM-DD]
数据源: ~/sichuan_hydro_price/.price_history.json
  预测 F[D] = ph[D-1]['forecasts'][D]['hydro_96'] 均值（=日报 09:30 取用的那一版）
  实际 A[D] = ph[D]['actual_hydro_96'] 均值
  损失 = 净缺口(负荷-水电-新能源-非市场化) 绝对误差
注意: 审计/影子用价格库实际值近似日报口径(日报用API actual_hydro)，两者历史差异<1%，不影响结论方向。
"""
import json
import math
import sys
import argparse
import pathlib
from datetime import date, timedelta

PH = pathlib.Path.home() / 'sichuan_hydro_price' / '.price_history.json'


def _mean(v):
    xs = [x for x in (v or []) if isinstance(x, (int, float))]
    return sum(xs) / len(xs) if xs else None


def _gap(x, hyd):
    return (x['L'] - (hyd + x['RE'] + x['NIM'])) - (x['LA'] - (x['A'] + x['RA'] + x['NA']))


def _deadband(f, ap):
    r = ap / f
    return f * r if (r < 0.85 or r > 1.15) else f


def _dm(a, b):
    """Diebold-Mariano(h=1): 损失差分均值 / 标准误"""
    d = [x - y for x, y in zip(a, b)]
    n = len(d)
    mu = sum(d) / n
    var = sum((v - mu) ** 2 for v in d) / (n - 1)
    return (mu / math.sqrt(var / n) if var > 0 else 0.0), mu


def load_rows(asof=None):
    ph = json.loads(PH.read_text())
    R = {r['date']: r for r in ph.get('records', [])}
    rows = []
    for d, r in sorted(R.items()):
        if asof and d > asof:
            continue
        dt = date.fromisoformat(d)
        prev = R.get((dt - timedelta(days=1)).isoformat())
        if not prev:
            continue
        fc = (prev.get('forecasts') or {}).get(d) or {}
        F, L = _mean(fc.get('hydro_96')), _mean(fc.get('load_96'))
        RE, NIM = _mean(fc.get('re_96')), _mean(fc.get('nim_96'))
        A, LA = _mean(r.get('actual_hydro_96')), _mean(r.get('actual_load_96'))
        RA, NA = _mean(r.get('actual_re_96')), _mean(r.get('actual_nim_96'))
        Ap = _mean(prev.get('actual_hydro_96'))
        if None in (F, L, RE, NIM, A, LA, RA, NA, Ap):
            continue
        rows.append(dict(d=d, F=F, A=A, Ap=Ap, L=L, RE=RE, NIM=NIM,
                         LA=LA, RA=RA, NA=NA))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--asof', default=None, help='截至日期(含)，默认全部')
    args = ap.parse_args()
    rows = load_rows(args.asof)
    if len(rows) < 30:
        print(f'⚠️ 死区影子: 有效样本仅 {len(rows)} 天，不足以判断')
        return 1
    e_d = [abs(_gap(x, _deadband(x['F'], x['Ap']))) for x in rows]
    e_f = [abs(_gap(x, x['Ap'])) for x in rows]
    lines = [f'📐 死区影子评估 | 样本 {len(rows)} 天 ({rows[0]["d"]}~{rows[-1]["d"]})']
    verdict = {}
    for n, label in [(len(rows), '全期'), (60, '近60天'), (30, '近30天')]:
        mae_d = sum(e_d[-n:]) / n
        mae_f = sum(e_f[-n:]) / n
        z, mu = _dm(e_d[-n:], e_f[-n:])
        sig = '显著' if abs(z) > 1.96 else ('边际' if abs(z) > 1.645 else '不显著')
        lines.append(f'  {label:6s} MAE 死区{mae_d:6.0f} vs 全修正{mae_f:6.0f}MW | '
                     f'DM={z:+.2f} {sig} | 均差{mu:+.0f}MW/天')
        verdict[label] = (z, mae_d, mae_f)
    worse = sum(1 for a, b in zip(e_d, e_f) if a - b > 500)
    better = sum(1 for a, b in zip(e_d, e_f) if b - a > 500)
    lines.append(f'  逐日: 死区更差 {worse} 天 / 更好 {better} 天 (差>500MW)')
    zf, _, _ = verdict['全期']
    z30, _, _ = verdict['近30天']
    if zf > 1.96 and z30 > 1.96:
        lines.append('✅ 判定: 双窗口均显著且方向一致 → 建议去掉死区（改全修正），先出diff待批')
    elif zf > 1.96 and z30 > 1.645:
        lines.append('🟡 判定: 全期显著、近30天边际 → 再观察一周')
    elif zf > 1.96:
        lines.append('⏸ 判定: 仅全期显著(近30天不显著) → 维持现状，继续观察')
    else:
        lines.append('⏸ 判定: 全期亦不显著 → 维持现状，结论作废')
    print('\n'.join(lines))
    return 0


if __name__ == '__main__':
    sys.exit(main())
