#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数值与计算审计 — 售电/发电两日报关键数值独立重算（纯只读）

v1 (2026-09-23): 由来=当日两日报数值终审的53项固化为每日自动审计,
                 挂 audit_cron_guard.sh 第13项(每日16:00)。检查原理:
                 从原始数据源(快照/趋势库/价格库/月内档案/水情缓存/因子历史)
                 独立重算, 与报告"显示值"逐项比对。不核上游源数据自身正确性。
v1.1 (2026-09-23): +H组PDF层抽查(存在/新鲜/关键值锚点) + 历史模式FAIL自动降级
                   + 适配gen"瀑布沟"站名修复后的蓄水行格式
v1.3 (2026-10-09): +I组水情链新鲜度(防静默断供); G4a对齐展示截断口径(满库>100%不再误报);
                   G4b/G4c适配占比>100%省略项/蓄放水措辞/水位微变
v1.4 (2026-11-08): 修9条误报(B5/E4/G4a/G4c/G9正则; 德宝/省间全零行; F5s/G14无成交→N/A);
                   G4b/G4c按xsl百万m³换算, 补上单位100x漏检

用法: python3 audit_daily_values.py [--date YYYY-MM-DD]     # 默认今天
退出码: 0=无❌(可含⚠️); 1=存在❌数值不一致或产物缺失
判定三级: ❌不一致(致命) / ⚠️无法核验(源缺/解析不到/已刷新, 仅列出) / ✅通过

说明:
- 报告解析失败→⚠️(可能格式变更), 不误报为数值错误
- 报告显式"未取得"的项自动跳过
- 水情类比对若缓存文件的mtime晚于报告mtime→⚠️跳过(数据已换批)
- 覆盖范围: 产物新鲜度/供需口径/⑥偏差表/趋势9行/价格与预测/月内交易/发电交叉
  (PDF内嵌值、上游源数据本身不在本层)
"""
import sys
sys.dont_write_bytecode = True  # 保持"零写IO"审计承诺

import argparse
import json
import os
import re
import subprocess
from datetime import date as _date, datetime, timedelta
from pathlib import Path

SH = Path('/home/ubuntu/sichuan_hydro_price')
RP = Path('/var/www/reports')

RES = []  # (tag, level, disp, calc, note)


def s(tag, disp, calc, note=''):
    RES.append(('OK', tag, disp, calc, note))


def w(tag, msg, note=''):
    RES.append(('WARN', tag, msg, '', note))


def na(tag, msg, note=''):
    RES.append(('NA', tag, msg, '', note))


def f(tag, disp, calc, note=''):
    RES.append(('FAIL', tag, disp, calc, note))


def sec(name):
    RES.append(('SEC', name, '', '', ''))


def _i(tok):
    """'39,550' -> 39550"""
    return int(str(tok).replace(',', '').replace(' ', ''))


def _load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _ratio_interval(a, fo):
    """显示整数±0.5 下可得偏差率区间(%) — 用于"显示四舍五入"数值的兼容判定"""
    lo = (a - 0.5 - (fo + 0.5)) / (fo + 0.5) * 100
    hi = (a + 0.5 - (fo - 0.5)) / (fo - 0.5) * 100
    return min(lo, hi), max(lo, hi)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default=None)
    args = ap.parse_args()
    D = args.date or _date.today().isoformat()
    dt = datetime.strptime(D, '%Y-%m-%d').date()
    Dm1 = (dt - timedelta(days=1)).isoformat()
    win_end = dt - timedelta(days=1)
    win_start = dt - timedelta(days=7)
    exp_hdr = (win_start.strftime('%m-%d'), win_end.strftime('%m-%d'))
    is_today = (dt == _date.today())

    sell_p = RP / f'daily_{dt.strftime("%Y%m%d")}.txt'
    gen_p = RP / 'gen_side_latest.txt'
    sell = sell_p.read_text(encoding='utf-8') if sell_p.exists() else None
    gen = gen_p.read_text(encoding='utf-8') if gen_p.exists() else None

    # ── 数据源(逐个安全加载) ──
    def safe(fn, tag):
        try:
            return fn()
        except Exception as e:
            w(tag, f'数据源不可用: {type(e).__name__} {e}')
            return None

    snap = safe(lambda: _load(SH / '.daily_fc_snapshot.json'), 'SRC fc快照')
    trends = safe(lambda: _load(SH / '.daily_trends.json'), 'SRC 趋势库')
    thermal = safe(lambda: _load(SH / '.thermal_trend.json'), 'SRC 火电库')
    ph = safe(lambda: _load(SH / '.price_history.json'), 'SRC 价格库')
    arch = safe(lambda: _load(SH / '.monthly_trade_archive.json'), 'SRC 月内档案')
    resv = safe(lambda: _load(SH / '.reservoir_cache.json'), 'SRC 水情缓存')
    rhist_meta = safe(lambda: _load(SH / '.reservoir_history.json')['_meta'], 'SRC 水库meta')

    try:
        sys.path.insert(0, str(SH))
        import factor_engine as fe
        import sichuan_hydro_api as shapi
        HAVE_FE = True
    except Exception as e:
        fe = shapi = None
        HAVE_FE = False
        w('SRC 因子引擎', f'导入失败: {type(e).__name__} {e}')

    # 水情缓存新鲜度闸门(缓存晚于报告=new批数据, 跳过比对)
    resv_fresh = True
    if resv is not None and sell_p.exists():
        try:
            if (SH / '.reservoir_cache.json').stat().st_mtime > sell_p.stat().st_mtime + 120:
                resv_fresh = False
        except Exception:
            pass

    def ph_rec(d):
        if not ph:
            return None
        return next((r for r in ph.get('records', []) if r.get('date') == d), None)

    def ph_valid(d):
        r = ph_rec(d)
        if not r:
            return None
        pts = r.get('price_96') or r.get('type_1_96') or []
        v = [(i, x) for i, x in enumerate(pts) if x is not None]
        return v or None

    def arch_latest():
        if not arch:
            return None
        ks = sorted(k for k in arch if re.match(r'^\d{4}-\d{2}-\d{2}$', k))
        return arch[ks[-1]] if ks else None

    gap_disp = None  # 供发电侧G9横比使用
    m74 = None       # 售电侧未解析时G9需可判空

    def roll_slots(target):
        a = arch_latest()
        if not a:
            return None
        return a.get('滚动', {}).get(target)

    def cont_slots():
        a = arch_latest()
        if not a:
            return None
        c = a.get('连续', {})
        return c.get('时段') if isinstance(c, dict) else None

    # ════════ A 产物 ════════
    sec('A 产物新鲜度')
    for tag, p, txt in [('A1 售电日报', sell_p, sell), ('A2 发电日报', gen_p, gen)]:
        if txt is None:
            f(tag, '文件不存在', str(p))
        else:
            mt = datetime.fromtimestamp(p.stat().st_mtime)
            if is_today and mt.date() != dt:
                f(tag, f'未当日更新(mtime {mt:%m-%d %H:%M})', '应为当日')
            else:
                s(tag, f'存在({mt:%m-%d %H:%M}, {len(txt)}B)', '新鲜')
    if not is_today:
        w('A0 历史日期模式', '数据源为当前态(非当日快照), 比对结果仅供参考')

    if sell:
        # ════════ B 供需口径 ════════
        sec('B 供需口径(售电)')
        m72 = re.search(r'负荷预测:\s*([\d,]+)MW \| 总可用:\s*([\d,]+)MW', sell)
        m73 = re.search(r'水电([\d,]+) \+ 新能源([\d,]+) \+ 非市场化([\d,]+)', sell)
        m74 = re.search(r'净负荷缺口:\s*(-?[\d,]+)MW', sell)
        m4s = re.search(r'净缺口(-?[\d,]+)MW\(过剩\)', sell)
        tot_disp = _i(m72.group(2)) if m72 else None
        parts = [_i(x) for x in m73.groups()] if m73 else None
        gap_disp = _i(m74.group(1)) if m74 else None
        # B1 分项和=总可用(显示自洽)
        if parts and tot_disp is not None:
            if sum(parts) == tot_disp:
                s('B1 总可用=分项取整和', f'{tot_disp:,}', f'{"+".join(map(lambda x: f"{x:,}", parts))}={sum(parts):,}')
            else:
                f('B1 总可用=分项取整和', f'{tot_disp:,}', f'分项和={sum(parts):,}', '分项与总数不符')
        else:
            w('B1 总可用', '解析不到(格式变更?)')
        # B1b 分项=源快照取整
        # 2026-10-29 修复误报：10-26起日报对水电施加偏差修正系数=昨实际/今预测，
        # 报告里的水电=快照hydro×系数。旧版拿原始快照比 → 每日必报假❌。
        # 注意：不能用报告显示的"修正系数0.80"（两位小数四舍五入，误差可达50MW），
        # 必须用价格库昨日实际水电均值 独立重算。
        _corr = 1.0
        _ratio_raw = None   # 未判死区的原始比值(审计自算), 用于边界±0.01降级
        if ph and D in (snap or {}):
            _r0 = next((r for r in ph.get('records', []) if r.get('date') == Dm1), None)
            if _r0:
                _xs = [x for x in (_r0.get('actual_hydro_96') or []) if isinstance(x, (int, float))]
                if _xs and snap[D]['hydro'] > 0:
                    _ratio_raw = (sum(_xs) / len(_xs)) / snap[D]['hydro']
                    _corr = _ratio_raw
        m_corr = re.search(r'修正系数([\d.]+)', sell)
        if m_corr and abs(_corr - 1.0) < 1e-9:
            _corr = float(m_corr.group(1))   # 价格库缺昨日实际时，退回显示值（精度差，仅兜底）
        # 2026-11-22 修复误报：日报 _hydro_bias_correction() 有 0.85/1.15 死区，
        # 比值在死区内 corr=1.0（按原始预测展示）。原版无条件用比值重算 →
        # 死区日必然误报 B1b/B2/B4（11-18 0.8835 / 11-19 0.8535 / 11-22 0.8972）。
        if 0.85 <= _corr <= 1.15:
            _corr = 1.0
        # 比值贴近阈值±0.01：日报用API实际值、审计用价格库均值，微差即可跨界 →
        # 判定失败降级为⚠️，避免边界日（历史5/147天）再出假❌
        _border = bool(_ratio_raw and (0.84 <= _ratio_raw <= 0.86 or 1.14 <= _ratio_raw <= 1.16))

        def _fail(tag, disp, calc, note=''):
            if _border:
                w(tag, f'{disp} | 期望{calc}', '比值贴近0.85/1.15阈值±0.01, 不判❌')
            else:
                f(tag, disp, calc, note)
        if parts and snap and D in snap:
            expect = [round(snap[D]['hydro'] * _corr), round(snap[D]['re']), round(snap[D]['nim'])]
            if parts == expect:
                s('B1b 分项=源取整', f'{parts}', f'{expect}'
                  + (f' (水电×修正{_corr:.2f})' if _corr != 1.0 else ''))
            else:
                _fail('B1b 分项=源取整', f'{parts}', f'{expect}'
                      + (f' (水电×修正{_corr:.2f})' if _corr != 1.0 else ''))
        elif parts:
            w('B1b 分项源比对', 'fc快照缺当日')
        # B2 净缺口=浮点差（同口径：水电含修正系数）
        if gap_disp is not None and snap and D in snap:
            gapf = snap[D]['load'] - (snap[D]['hydro'] * _corr + snap[D]['re'] + snap[D]['nim'])
            if round(gapf) == gap_disp:
                s('B2 净缺口=浮点差', f'{gap_disp:,}', f'{gapf:,.2f}→{round(gapf):,}')
            else:
                _fail('B2 净缺口=浮点差', f'{gap_disp:,}', f'{gapf:,.2f}→{round(gapf):,}')
        elif gap_disp is not None:
            w('B2 净缺口', 'fc快照缺当日')
        # B2b 负荷=源 + 三数±1MW自洽
        if m72 and snap and D in snap:
            ld = _i(m72.group(1))
            if round(snap[D]['load']) == ld:
                s('B2b 负荷=源取整', f'{ld:,}', f'{snap[D]["load"]:.2f}')
            else:
                f('B2b 负荷=源取整', f'{ld:,}', f'{round(snap[D]["load"]):,}')
        if tot_disp is not None and gap_disp is not None and m72:
            d1 = (_i(m72.group(1)) - tot_disp) - gap_disp
            # 2026-09-27：容差放宽到±2——三数均为取整显示值+源浮点差本身约1.04（09-26案例 差=2
            # 为纯取整路径复合误差）；真错误（取错字段）会差到几十上百MW
            if abs(d1) <= 2:
                s('B2c 三数自洽(±2MW)', f'负荷-总可用-缺口差={d1}', '取整路径复合误差, 允许±2')
            else:
                f('B2c 三数自洽(±2MW)', f'差={d1}', '偏差超过2MW')
        # B3 摘要净缺口=正文净缺口
        if m4s and gap_disp is not None:
            if _i(m4s.group(1)) == gap_disp:
                s('B3 摘要净缺口', f'{_i(m4s.group(1)):,}', f'正文{gap_disp:,}')
            else:
                f('B3 摘要净缺口', f'{_i(m4s.group(1)):,}', f'正文{gap_disp:,}')
        # B4 水电占比(水情行一位小数 + 摘要整数；含修正系数，见B1b)
        mw_h = re.search(r'水电([\d,]+)MW\s*\(([\d.]+)%\)', sell)
        if mw_h and snap and D in snap:
            _hyd = snap[D]['hydro'] * _corr
            hp = _hyd / snap[D]['load'] * 100
            ok_mw = (_i(mw_h.group(1)) == round(_hyd))
            ok_pct = abs(float(mw_h.group(2)) - hp) < 0.05
            s_abs = re.search(r'水电(\d+)%', sell)
            ok_abs = bool(s_abs and int(s_abs.group(1)) == round(hp))
            if ok_mw and ok_pct and ok_abs:
                s('B4 水电%', f'{mw_h.group(1)}MW/{mw_h.group(2)}%, 摘要{s_abs.group(1)}%', f'{hp:.2f}%→摘要{round(hp)}%')
            else:
                _fail('B4 水电%', f'mw={ok_mw} pct={ok_pct} 摘要={ok_abs}', f'重算{hp:.2f}%')
        else:
            w('B4 水电%', '水情行未解析到')
        # B5 周预测行
        m78 = re.search(r'周预测（D\+1-D\+4）：(?:过剩|今日净缺口[+-])([\d,]+)MW', sell)
        pairs = re.findall(r'(负荷|水电|光伏[（(]光照时段[）)]|风电)(\d+)→(\d+)([↑↓])(\d+)%', sell)
        if m78 and len(pairs) == 4:
            bad_ = []
            for lab, a, b, ar, pc in pairs:
                calc = abs(int(b) - int(a)) / int(a) * 100
                if abs(calc - int(pc)) > 1:
                    bad_.append(f'{lab}:显示{ar}{pc}% 算{calc:.1f}%')
            gapok = (abs(_i(m78.group(1))) == abs(gap_disp)) if gap_disp is not None else None
            if not bad_ and gapok:
                s('B5 周预测行', f'过剩{_i(m78.group(1)):,} + 4组%', '逐项复算一致(±1%容差)')
            else:
                f('B5 周预测行', f'{bad_ or ""} 过剩ok={gapok}', '存在不一致')
        else:
            w('B5 周预测行', '解析不到')
        # B6 火电负载率(两处一致 + 应=火电实际/开机)
        m5 = re.search(r'火电负载率([\d.]+)%', sell)
        m76 = re.findall(r'火电负载率([\d.]+)%', sell)
        m_hf = re.search(r'火电: 实际([\d,]+)MW', sell)
        if m5 and m_hf:
            rates = set(m76)
            hf = _i(m_hf.group(1))
            if thermal and Dm1 in thermal:
                thr = thermal[Dm1].get('running') or thermal[Dm1].get('running_capacity')
                if thr:
                    lo, hi = (hf - 0.5) / thr * 100, (hf + 0.5) / thr * 100
                    disp = float(m5.group(1))
                    okc = (lo - 0.05) <= disp <= (hi + 0.05)
                    if len(rates) == 1 and okc:
                        s('B6 火电负载率', f'{disp}%', f'{hf}/{thr:.0f}={hf/thr*100:.2f}%')
                    else:
                        f('B6 火电负载率', f'{disp}% 两处{rates}', f'{hf}/{thr:.0f}→{hf/thr*100:.2f}%')
                else:
                    w('B6 火电负载率', '火电库无开机容量')
            else:
                w('B6 火电负载率', '火电库缺昨日')
        else:
            w('B6 火电负载率', '解析不到')

        # ════════ C ⑥偏差表 ════════
        sec('C ⑥偏差表(售电)')
        c2disp = None
        c2exact = None
        for tag, lab in [('C1 负荷', '负荷'), ('C2 水电', '水电'), ('C3 光伏', '光伏'), ('C4 风电', '风电')]:
            m = re.search(re.escape(lab) + r': 实际([\d,]+)MW 预测([\d,]+) 偏差([+-][\d.]+)%', sell)
            if not m:
                w(tag, '解析不到')
                continue
            a_, f_, pc = _i(m.group(1)), _i(m.group(2)), float(m.group(3))
            lo, hi = _ratio_interval(a_, f_)
            if (lo - 0.05) <= pc <= (hi + 0.05):
                s(tag, f'{pc:+.1f}%', f'区间[{lo:+.2f},{hi:+.2f}]% (A={a_} F={f_})')
            else:
                f(tag, f'{pc:+.1f}%', f'区间[{lo:+.2f},{hi:+.2f}]% (A={a_} F={f_})')
            if lab == '水电':
                c2disp = pc
                c2exact = (a_ - f_) / f_ * 100 if f else None
        m_c5 = re.search(r'水电偏差([+-]?\d+)%', sell)
        if m_c5 and c2disp is not None:
            # 2026-11-20 修复双重取整误报：c2disp 已是 1 位小数(-17.5)，再 round() 会走银行家
            # 舍入得 -18，而报告用 {hydro_err:+.0f} 直接格式化 -17.464 得 -17。
            # 改用偏差表原始 MW 重算的精确偏差（与报告同公式），两处都走 round-half-even。
            _c5_ref = round(c2exact) if c2exact is not None else round(c2disp)
            _c5_src = f'{c2exact:.2f}' if c2exact is not None else f'{c2disp}'
            if int(m_c5.group(1)) == _c5_ref:
                s('C5 告警行', f'{m_c5.group(1)}%', f'round({_c5_src})={_c5_ref}')
            else:
                f('C5 告警行', f'{m_c5.group(1)}%', f'round({_c5_src})={_c5_ref}')
        else:
            w('C5 告警行', '解析不到')

        # ════════ D 趋势仪表盘 ════════
        sec('D 趋势仪表盘(售电)')
        # 2026-10-29 修复误报：10-25 起日报回顾面板改用实际值（水电占比=实际水电/实际负荷；
        # 滚动均价取自 .price_history，daily_trends 该列历史滞后1天）。旧版仍拿 trends 预测值比 → 每日假❌。
        _ph_act = {}
        if ph:
            def _a96(v):
                xs = [x for x in (v or []) if isinstance(x, (int, float))]
                return sum(xs) / len(xs) if xs else None
            for _r in ph.get('records', []):
                _d = _r.get('date')
                if not _d:
                    continue
                _l = _a96(_r.get('actual_load_96'))
                _h = _a96(_r.get('actual_hydro_96'))
                _re = _a96(_r.get('actual_re_96'))
                if _l and _h:
                    _ph_act.setdefault('hydro_ratio', {})[_d] = _h / _l * 100
                if _l:
                    _ph_act.setdefault('load_avg', {})[_d] = _l
                if _re:
                    _ph_act.setdefault('re_avg', {})[_d] = _re
                if isinstance(_r.get('trade_roll_price'), (int, float)):
                    _ph_act.setdefault('trade_roll_price', {})[_d] = _r['trade_roll_price']
        m_hdr = re.search(r'趋势仪表盘（(\d{2}-\d{2})~(\d{2}-\d{2}) 近7日）', sell)
        _win = []
        if m_hdr:
            # 2026-10-29 方案A：报告已改为"表头=数据实际窗口"，审计按表头窗口逐日核对，
            # 不再各自取"最后7个有值日"（那样表头与数据错位时反而验证不出来）
            try:
                _y = dt.year
                _d1 = datetime.strptime(f'{_y}-{m_hdr.group(1)}', '%Y-%m-%d').date()
                _d2 = datetime.strptime(f'{_y}-{m_hdr.group(2)}', '%Y-%m-%d').date()
                if _d2 < _d1:
                    _d2 = _d2.replace(year=_y + 1)
                _win = [(_d1 + timedelta(days=i)).isoformat()
                        for i in range((_d2 - _d1).days + 1)]
            except Exception:
                _win = []
            _exp1 = (dt - timedelta(days=7)).strftime('%m-%d')
            _exp2 = (dt - timedelta(days=1)).strftime('%m-%d')
            _late1 = (dt - timedelta(days=8)).strftime('%m-%d')
            _late2 = (dt - timedelta(days=2)).strftime('%m-%d')
            if (m_hdr.group(1), m_hdr.group(2)) == (_exp1, _exp2):
                s('D0 窗口头', f'{m_hdr.group(1)}~{m_hdr.group(2)}', f'{_exp1}~{_exp2}')
            elif (m_hdr.group(1), m_hdr.group(2)) == (_late1, _late2):
                w('D0 窗口头', f'{m_hdr.group(1)}~{m_hdr.group(2)} 整体退至D-2',
                  '昨日实际未回填，报告应已标注"数据截至"')
            else:
                f('D0 窗口头', f'{m_hdr.group(1)}~{m_hdr.group(2)}', f'{_exp1}~{_exp2}')
        else:
            w('D0 窗口头', '解析不到')
        row_src = {
            '电价': ('avg_price', 'int'), '水电占比': ('hydro_ratio', 'int'),
            '来水指数': ('inflow_idx', '2f'), '负荷（预测）': ('load_avg', 'int'),
            '新能源（预测）': ('re_avg', 'int'), '德宝受入': ('debao_flow', 'int'),
            '滚动均价': ('trade_roll_price', 'int'), '省间受入(不含送出)': ('net_import', 'int'),
            '火电开机': ('__thermal__', 'int'),
        }
        for lab, (key, fmt) in row_src.items():
            # 2026-10-29: 10-25起"负荷（预测）/新能源（预测）"标签已改为"负荷/新能源"（改实际口径），
            # 两种标签都认，否则这两行会被静默跳过（漏审）
            _pat = re.escape(lab.replace('（预测）', '')) + r'(?:（预测）)?'
            m = re.search(r'^  ' + _pat + r': ([\d.]+(?:→[\d.]+)*) (?:([↑↓])(\d+)%|(持平))', sell, re.M)
            if not m:
                if lab in ('德宝受入', '省间受入(不含送出)'):
                    _d0 = (trends or {}).get(key, {})
                    try:
                        _last7 = [v for _k, v in sorted(_d0.items())[-7:]]
                        _allzero = bool(_last7) and all(abs(float(v or 0)) < 1e-9 for v in _last7)
                    except Exception:
                        _allzero = False
                    if _allzero:
                        s(f'D {lab}', '全零未展示', '近7日源值全0，展示端省略')
                        continue
                w(f'D {lab}', '行未解析到')
                continue
            toks = m.group(1).split('→')
            if m.group(4) == '持平':
                arrow, pctd = '→', 0
            else:
                arrow, pctd = m.group(2), int(m.group(3))
            src = None
            if key == '__thermal__':
                _dict = {k: (v.get('running') if isinstance(v, dict) else None)
                         for k, v in (thermal or {}).items()}
            elif key in _ph_act:
                _dict = _ph_act[key]
            else:
                _dict = (trends or {}).get(key, {})
            if _win and _dict:
                src = [_dict.get(_d) for _d in _win]
                if any(v is None for v in src):
                    w(f'D {lab}', '源缺窗口内日期(表头与数据可能不一致)')
                    continue
                src = [float(v) for v in src]
            if not src or len(src) != len(toks):
                w(f'D {lab}', f'源窗口异常(toks={len(toks)},src={len(src or [])})')
                continue
            vbad = []
            for tok, v in zip(toks, src):
                if fmt == '2f':
                    if abs(float(tok) - v) > 0.005:
                        vbad.append(f'{tok}≠{v:.2f}')
                else:
                    if int(round(v)) != int(float(tok)):
                        vbad.append(f'{tok}≠{round(v)}')
            pct = (src[-1] - src[0]) / abs(src[0]) * 100 if src[0] else None
            if pct is None:
                w(f'D {lab}', '首值=0无法算%')
                continue
            if src[0] == src[-1]:
                calc_arrow, calc_pct = '→', '0'
            else:
                calc_arrow = '↑' if pct > 0 else '↓'
                calc_pct = f'{abs(pct):.0f}'
            _disp = '持平' if arrow == '→' else f'{arrow}{pctd}%'
            _calc_disp = '持平' if calc_arrow == '→' else f'{calc_arrow}{calc_pct}%'
            _flat = (src[0] == src[-1])
            _ok_chg = (calc_arrow == arrow and calc_pct == f'{pctd}') if not _flat else (pctd == 0 and abs(pct) < 0.5)
            if not vbad and _ok_chg:
                s(f'D {lab}', m.group(1) + f' {_disp}', f'{src[0]:.2f}→{src[-1]:.2f} {_calc_disp}')
            else:
                f(f'D {lab}', m.group(1) + f' {_disp}', f'{src[0]:.2f}→{src[-1]:.2f} {_calc_disp}',
                  ('值差异: ' + ','.join(vbad[:3])) if vbad else '变化%不符')

        # ════════ E 价格与预测 ════════
        sec('E 价格与预测(售电)')
        v = ph_valid(Dm1)
        avg22 = sum(x for _, x in v) / len(v) if v else None
        if v:
            mx = max(v, key=lambda t: t[1]); mn = min(v, key=lambda t: t[1])
        # E1 96点极值
        m131 = re.search(r'均价(\d+)元/MWh 高(\d+) 低(-?\d+)', sell)
        if m131 and v:
            da, dh, dl = int(m131.group(1)), int(m131.group(2)), int(m131.group(3))
            ca, ch, cl = round(avg22), round(mx[1]), round(mn[1])
            if (da, dh, dl) == (ca, ch, cl):
                s('E1 96点极值', f'均价{da} 高{dh} 低{dl}', f'{avg22:.2f} | {mx[1]:.2f} | {mn[1]:.2f}')
            else:
                f('E1 96点极值', f'均价{da} 高{dh} 低{dl}', f'{ca} | {ch} | {cl}')
        else:
            w('E1 96点极值', '解析不到或价格库缺昨日')
        # E2 昨日均价
        m3 = re.search(r'昨日均价(\d+)元', sell)
        if m3 and avg22 is not None:
            if int(m3.group(1)) == round(avg22):
                s('E2 昨日均价', f'{m3.group(1)}元', f'{avg22:.2f}')
            else:
                f('E2 昨日均价', f'{m3.group(1)}元', f'{round(avg22)}元')
        else:
            w('E2 昨日均价', '解析不到')
        # E3 相似日回测
        m82 = re.search(r'相似日回测: (\d+)日 \| 次日电价([↑↓])([\d.]+)% \| 准确率([\d.]+)% \(共(\d+)条历史\)', sell)
        if not HAVE_FE:
            w('E3 相似日回测', '因子引擎不可用')
        elif m82:
            try:
                fh = fe.load_history()
                rD = next((r for r in fh['records'] if r['date'] == D), None)
                if not rD:
                    w('E3 相似日回测', '因子历史缺当日')
                else:
                    bt = fe.get_similar_days_backtest(
                        D, current_score=rD['score'], current_hydro_ratio=rD.get('hydro_ratio'),
                        current_inflow=rD.get('inflow_idx'),
                        current_factors_full={k: rD.get(k) for k in
                            ['hydro_ratio', 'inflow_idx', 'thermal_util', 're_deviation', 'load_deviation', 'temp_anomaly']})
                    # 2026-10-16 修复：bt 返回带符号值、显示为"↑/↓+无符号数"，改为"幅度+方向"分开比对（含 0 值边界）
                    _bt_avg = float(bt['avg_price_change'])
                    _ok_mag = abs(abs(_bt_avg) - float(m82.group(3))) < 0.05
                    _ok_dir = (abs(_bt_avg) < 0.05) or ((_bt_avg < 0) == (m82.group(2) == '↓'))
                    # 2026-10-29 修复误报：报告09:31生成、审计16:00重算，因子历史当日仍在变动
                    # （实测 152→151 条），计数差≤2 属数据churn，不是报告错误。
                    _cnt_disp = int(m82.group(5))
                    _cnt_now = bt['history_count']
                    _ok_cnt = abs(_cnt_now - _cnt_disp) <= 2
                    okk = (_ok_mag and _ok_dir and
                           abs(bt['win_rate'] - float(m82.group(4))) < 0.05 and
                           _ok_cnt and len(bt['similar_dates']) == int(m82.group(1)))
                    disp = f'{m82.group(1)}日 | {m82.group(2)}{m82.group(3)}% | {m82.group(4)}% | {m82.group(5)}条'
                    calc = f'{len(bt["similar_dates"])}日 | {bt["avg_price_change"]}% | {bt["win_rate"]}% | {bt["history_count"]}条'
                    _note = (f'历史库当日{_cnt_now - _cnt_disp:+d}条(数据churn)' if _cnt_now != _cnt_disp else '')
                    (s if okk else f)('E3 相似日回测', disp, calc, _note)
            except Exception as e:
                w('E3 相似日回测', f'重算异常: {type(e).__name__} {e}')
        else:
            w('E3 相似日回测', '解析不到')
        # E4 因子评分
        m163 = re.search(r'因子评分: (\S+)\(([+\-][\d.]+)(?:，强度加权)?\) 多(\d+)/空(\d+)', sell)
        if not HAVE_FE:
            w('E4 因子评分', '因子引擎不可用')
        elif m163:
            try:
                fh = fe.load_history()
                rD = next((r for r in fh['records'] if r['date'] == D), None)
                if not rD:
                    w('E4 因子评分', '因子历史缺当日')
                else:
                    fr = fe.compute_factors(
                        hydro_ratio=rD.get('hydro_ratio'), inflow_idx=rD.get('inflow_idx'),
                        thermal_utilization=rD.get('thermal_util'), re_deviation=rD.get('re_deviation'),
                        load_deviation=rD.get('load_deviation'), temp_anomaly=rD.get('temp_anomaly'), as_of=D)
                    dmap = {'bull': '偏多', 'bear': '偏空', 'neutral': '中性'}
                    sc = fr.get('score', 0)
                    calc = f'{dmap.get(fr.get("direction"), "中性")}({"+" if sc > 0 else ""}{sc}) 多{fr.get("bull_count", 0)}/空{fr.get("bear_count", 0)}'
                    full_calc = f'因子评分: {calc}'
                    disp = f'{m163.group(1)}({m163.group(2)}) 多{m163.group(3)}/空{m163.group(4)}'
                    if disp == calc:
                        s('E4 因子评分', m163.group(0), calc)
                    else:
                        f('E4 因子评分', m163.group(0), full_calc)
            except Exception as e:
                w('E4 因子评分', f'重算异常: {type(e).__name__} {e}')
        else:
            w('E4 因子评分', '解析不到')
        # E5 KNN近3日
        m91 = re.search(r'近3日D\+2均价:\s*(\d+)元 \| 偏空比例\s*(\d+)%', sell)
        try:
            rows = [json.loads(l) for l in open(SH / 'hermes_generated/daily_samples.json', encoding='utf-8') if l.strip()]
            r3 = [x for x in rows if x.get('d2_avg_price') is not None][-3:]
        except Exception as e:
            r3 = None
        if m91 and r3 and len(r3) == 3:
            ka = sum(x['d2_avg_price'] for x in r3) / 3
            kb = sum(x.get('d2_bear_ratio') or 0 for x in r3) / 3 * 100
            if round(ka) == int(m91.group(1)) and round(kb) == int(m91.group(2)):
                s('E5 KNN近3日D+2', f'{m91.group(1)}元 | {m91.group(2)}%', f'{ka:.1f}元 | {kb:.0f}% (截至{r3[-1]["date"]})')
            else:
                f('E5 KNN近3日D+2', f'{m91.group(1)}元 | {m91.group(2)}%', f'{round(ka)}元 | {round(kb)}%')
        else:
            w('E5 KNN近3日', '解析不到或样本不足')
        # E6 prediction_log 交叉
        try:
            pls = [json.loads(l) for l in open(SH / '.prediction_log.jsonl', encoding='utf-8') if l.strip()]
            ent = [j for j in pls if j.get('d') == Dm1 and j.get('aa') is not None]
            if ent and avg22 is not None:
                aa = ent[-1]['aa']
                if abs(aa - avg22) < 0.01:
                    s('E6 prediction_log', f'{aa:.4f}', f'价格库均价{avg22:.4f}')
                else:
                    f('E6 prediction_log', f'{aa:.4f}', f'价格库均价{avg22:.4f}')
            else:
                w('E6 prediction_log', f'无{Dm1}的aa值(未填/待填)')
        except Exception as e:
            w('E6 prediction_log', f'读取异常: {type(e).__name__}')
        # E7 因子历史新鲜度
        if HAVE_FE:
            try:
                fh = fe.load_history()
                recs = {r['date']: r for r in fh['records']}
                miss = [d for d in (D, Dm1) if d not in recs or recs[d].get('score') is None]
                if miss:
                    w('E7 因子历史新鲜度', f'缺记录: {miss}')
                else:
                    s('E7 因子历史新鲜度', f'{D} & {Dm1} score在', 'OK')
            except Exception as e:
                w('E7 因子历史新鲜度', f'{type(e).__name__}')
        else:
            w('E7 因子历史新鲜度', '因子引擎不可用')

        # ════════ F 月内交易(售电) ════════
        sec('F 月内交易')
        for m in re.finditer(r'(\d+)/(\d+): 均价(\d+) \| 成交(\d+)MW \| 买卖比([\d.]+) \| 范围([\d-]+)', sell):
            mo, da, pavg, vol, ratio, rng = m.groups()
            target = f'{dt.year}-{int(mo):02d}-{int(da):02d}'
            slots = roll_slots(target)
            if slots is None:
                w(f'F {target[5:]}', '月内档案缺该目标')
                continue
            vol_c = sum(sl['成交量'] for sl in slots)
            buy = sum(sl['买量'] for sl in slots); sellq = sum(sl['卖量'] for sl in slots)
            wavg = sum(sl['均价'] * sl['成交量'] for sl in slots) / vol_c
            prices = [sl['均价'] for sl in slots]
            calc = f'{wavg:.1f} | {vol_c:.0f} | {buy/sellq:.2f} | {min(prices):.0f}-{max(prices):.0f}'
            disp = f'{pavg} | {vol} | {ratio} | {rng}'
            if round(wavg) == int(pavg) and round(vol_c) == int(vol) and f'{buy/sellq:.2f}' == ratio \
               and f'{min(prices):.0f}-{max(prices):.0f}' == rng:
                s(f'F {target[5:]} 月内', disp, calc)
            else:
                f(f'F {target[5:]} 月内', disp, calc)
        # F5s 连续交易(售电行)
        mcont = re.search(r'^\s+均价(\d+) \| 成交(\d+)MW \| 买卖比([\d.]+) \| 范围([\d-]+)', sell, re.M)
        cslots = cont_slots()
        if mcont and cslots:
            pairs = [(float(x['均价']), float(x['成交量'])) for x in cslots
                     if x.get('均价') and x.get('成交量')]
            wavg = sum(p * v for p, v in pairs) / sum(v for _, v in pairs)
            vol = sum(v for _, v in pairs)
            buy = sum(float(x['买量']) for x in cslots if x.get('买量'))
            sellq = sum(float(x['卖量']) for x in cslots if x.get('卖量'))
            prices = [float(x['均价']) for x in cslots if x.get('均价')]
            calc = f'{wavg:.2f} | {vol:.0f} | {buy/sellq:.2f} | {min(prices):.0f}-{max(prices):.0f}'
            disp = f'{mcont.group(1)} | {mcont.group(2)} | {mcont.group(3)} | {mcont.group(4)}'
            if round(wavg) == int(mcont.group(1)) and round(vol) == int(mcont.group(2)) \
               and f'{buy/sellq:.2f}' == mcont.group(3) and f'{min(prices):.0f}-{max(prices):.0f}' == mcont.group(4):
                s('F5s 连续交易(售电)', disp, calc)
            else:
                f('F5s 连续交易(售电)', disp, calc)
        elif mcont:
            w('F5s 连续交易', '月内档案缺连续')
        elif not cslots:
            na('F5s 连续交易', '11月连续未成交', '原始档案无连续记录')
        else:
            w('F5s 连续交易', '解析不到')

    if gen:
        # ════════ G 发电交叉 ════════
        sec('G 发电日报')
        # G1 出清偏差(重算 + 横比售电)
        mg1 = re.search(r'日前出清([\d,]+) MW vs 日内出清([\d,]+) MW，日内较日前([↑↓])(\d+)MW\(([+-][\d.]+)%\)', gen)
        if mg1:
            g_da, g_id = _i(mg1.group(1)), _i(mg1.group(2))
            diff = g_id - g_da
            pct = diff / g_da * 100
            calc_arrow = '↑' if pct > 0 else '↓'
            if calc_arrow == mg1.group(3) and abs(diff) == int(mg1.group(4)) and abs(pct - float(mg1.group(5))) < 0.05:
                s('G1 出清偏差', mg1.group(0)[-30:].strip(), f'{diff}MW({pct:+.1f}%)')
            else:
                f('G1 出清偏差', f'{mg1.group(3)}{mg1.group(4)}MW({mg1.group(5)}%)', f'{diff}MW({pct:+.1f}%)')
        else:
            w('G1 出清偏差', '解析不到')
        # G1b 横比售电出清偏差
        ms1 = re.search(r'日前([\d,]+)MW vs 日内([\d,]+)MW', sell) if sell else None
        if ms1 and mg1:
            if (int(ms1.group(1)), int(ms1.group(2))) == (_i(mg1.group(1)), _i(mg1.group(2))):
                s('G1b 出清横比', f'售电{ms1.group(1)}/{ms1.group(2)}', f'发电{mg1.group(1)}/{mg1.group(2)}')
            else:
                f('G1b 出清横比', f'售电{ms1.group(1)}/{ms1.group(2)}', f'发电{mg1.group(1)}/{mg1.group(2)}')
        # G2 综合来水指数
        mg2 = re.search(r'综合来水指数[:：]\s*(0\.\d+)', gen)
        if HAVE_FE and resv is not None and mg2 and resv_fresh:
            try:
                overall, basins_c, nn = shapi.compute_hydro_output_index(resv)
                if abs(float(mg2.group(1)) - overall) < 0.0005:
                    s('G2 综合来水指数', mg2.group(1), f'{overall} (n={nn})')
                else:
                    f('G2 综合来水指数', mg2.group(1), f'{overall}')
            except Exception as e:
                w('G2 综合来水指数', f'重算异常: {type(e).__name__} {e}')
        elif mg2 and not resv_fresh:
            w('G2 综合来水指数', '水情缓存晚于报告, 跳过')
        else:
            w('G2 综合来水指数', '解析不到或引擎不可用')
        # G3 流域行(重算 + 横比)
        mg3 = re.search(r'^\s*流域: (.+)$', gen, re.M)
        if HAVE_FE and resv is not None and mg3 and resv_fresh:
            try:
                _ov, basins_c, _nn = shapi.compute_hydro_output_index(resv)
                got = dict((nm, float(vv)) for nm, vv in re.findall(r'([\u4e00-\u9fa5]{2,4})(\d\.\d+)', mg3.group(1)))
                bads = [(nm, vv, basins_c.get(nm)) for nm, vv in got.items()
                        if nm in basins_c and abs(vv - basins_c[nm]) > 0.006]
                cross_ok = None
                if sell:
                    ms3 = re.search(r'^\s*流域: (.+)$', sell, re.M)
                    cross_ok = bool(ms3 and ms3.group(1).strip() == mg3.group(1).strip())
                if not bads and cross_ok is not False:
                    s('G3 流域行', mg3.group(1)[:38] + '…', '6流域复算一致' + ('' if cross_ok else ' (横比异常)'))
                else:
                    f('G3 流域行', str(bads[:2]), f'横比={cross_ok}')
            except Exception as e:
                w('G3 流域行', f'重算异常: {type(e).__name__} {e}')
        else:
            w('G3 流域行', '解析不到/缓存已刷新/引擎不可用')
        # G4 瀑布沟/紫坪铺 水位与蓄放水
        if resv is not None and rhist_meta and resv_fresh:
            try:
                cache_by = {x.get('站名') or x.get('name') or x.get('display_name'): x for x in resv}
                # 上一日缓存(取 .daily_trends.reservoir_daily? 用reservoir_history? 取cache中不具备 -> 用trends)
                prev = None
                if trends and 'reservoir_daily' in trends:
                    ks_ = sorted(k for k in trends['reservoir_daily'] if k <= Dm1)
                    if ks_:
                        prev = trends['reservoir_daily'][ks_[-1]]
            except Exception:
                cache_by, prev = {}, None
            # G4a 瀑布沟 水位+占比(2.1节行)
            # 2026-10-09: 展示端"占调节库容"为≤100%截断口径(daily_report.py L1321, 2026-06起),
            # 重算必须同口径取 min(...,100), 否则满库(原始>100%)时误报 ❌
            mb = re.search(r'瀑布沟\([^)）]+\)\s*水位([\d.]+)[^\n]*?(占调节库容|蓄满率)(\d+)%', gen)
            bf = (cache_by or {}).get('瀑布沟')
            if mb and bf and '瀑布沟' in rhist_meta:
                _lbl = mb.group(2)
                _capkey = 'total_cap' if _lbl == '蓄满率' else 'reg_cap'
                lvl = float(bf.get('库水位')); cap = float(rhist_meta['瀑布沟'][_capkey])
                xsl = float(bf.get('蓄水量', 0))
                calc_lvl = f'{lvl:.1f}'
                calc_cap_raw = round(xsl / (cap * 100) * 100)
                calc_cap = calc_cap_raw if _lbl == '蓄满率' else min(calc_cap_raw, 100)
                _note = f'{_lbl}分母={"总库容" if _lbl == "蓄满率" else "调节库容"}'
                if calc_lvl == mb.group(1) and str(calc_cap) == mb.group(3):
                    s('G4a 瀑布沟(水位/库容)', f'{mb.group(1)}m / {mb.group(3)}%', f'{calc_lvl}m / {calc_cap}%', _note)
                else:
                    f('G4a 瀑布沟(水位/库容)', f'{mb.group(1)}m / {mb.group(3)}%', f'{calc_lvl}m / {calc_cap}%', _note)
            else:
                w('G4a 瀑布沟', '解析不到或缓存缺站')
            # G4b 瀑布沟 蓄水行(delta) — 2026-09-23起gen已修复站名, 按带名格式匹配
            # 2026-10-09 正则适配: ①占比>100%时"占调节库容"被展示端省略→改可选组;
            #                    ②状态含"蓄水/放水"两种措辞; ③水位无变化时展示"水位微变"
            mbs = re.search(r'^瀑布沟\s+→\s*[蓄放]水(?:\(入[<>]出\))?\s+([+-][\d.]+)(万m³|亿m³)\s*(?:（以蓄水量为准）)?\s*(?:占调节库容(\d+)%)?\s*水位(([+-][\d.]+)m|微变)', gen, re.M)
            if mbs and bf and prev and '瀑布沟' in prev:
                pv = prev['瀑布沟']
                d_xsl = float(bf['蓄水量']) - float(pv['蓄水量'])
                d_lvl = float(bf['库水位']) - float(pv['库水位'])
                if mbs.group(4) == '微变':
                    _lvl_ok, _lvl_disp = abs(d_lvl) < 0.01, '微变'
                else:
                    _lvl_ok, _lvl_disp = abs(d_lvl - float(mbs.group(5))) < 0.005, mbs.group(5)
                _du = mbs.group(2); _draw = float(mbs.group(1))
                _disp_mm = _draw / 100 if _du == '万m³' else _draw * 100
                if abs(d_xsl - _disp_mm) < 0.005 and _lvl_ok:
                    s('G4b 瀑布沟蓄水行', f'{mbs.group(1)}{_du} / 水位{_lvl_disp}', f'{d_xsl:+.2f}百万m³ / {d_lvl:+.2f}')
                else:
                    f('G4b 瀑布沟蓄水行', f'{mbs.group(1)}{_du} / 水位{_lvl_disp}', f'{d_xsl:+.2f}百万m³ / {d_lvl:+.2f}')
            else:
                w('G4b 瀑布沟蓄水行', '解析不到或缺上日值')
            # G4c 紫坪铺 — 2026-10-09 同 G4b 适配（占比>100%省略项/蓄放水措辞/水位微变）
            mzp = re.search(r'紫坪铺\s+→\s*[蓄放]水(?:\(入[<>]出\))?\s+([+-][\d.]+)(万m³|亿m³)\s*(?:（以蓄水量为准）)?\s*(?:占调节库容(\d+)%)?\s*水位(([+-][\d.]+)m|微变)', gen)
            zp = (cache_by or {}).get('紫坪铺')
            if mzp and zp and prev and '紫坪铺' in prev and '紫坪铺' in rhist_meta:
                pv = prev['紫坪铺']
                d_xsl = float(zp['蓄水量']) - float(pv['蓄水量'])
                d_lvl = float(zp['库水位']) - float(pv['库水位'])
                cap = float(rhist_meta['紫坪铺']['reg_cap'])
                calc_cap = min(round(float(zp['蓄水量']) / (cap * 100) * 100), 100)
                if mzp.group(3) is not None:
                    _cap_ok = (str(calc_cap) == mzp.group(3))
                else:
                    _cap_ok = True  # 占比>100%被展示端省略(2026-10起)
                if mzp.group(4) == '微变':
                    _lvl_ok, _lvl_disp = abs(d_lvl) < 0.01, '微变'
                else:
                    _lvl_ok, _lvl_disp = abs(d_lvl - float(mzp.group(5))) < 0.005, mzp.group(5)
                _du = mzp.group(2); _draw = float(mzp.group(1))
                _disp_mm = _draw / 100 if _du == '万m³' else _draw * 100
                okk = (abs(d_xsl - _disp_mm) < 0.005 and _cap_ok and _lvl_ok)
                calc = f'{d_xsl:+.2f}百万m³/{calc_cap}%/{d_lvl:+.2f}'
                if mzp.group(3) is not None:
                    disp = f'{mzp.group(1)}{_du}/{mzp.group(3)}%/{mzp.group(4)}'
                else:
                    disp = f'{mzp.group(1)}{_du}/[占比>100%省略]/{mzp.group(4)}'
                (s if okk else f)('G4c 紫坪铺', disp, calc)
            else:
                w('G4c 紫坪铺', '解析不到或缺上日值')
        else:
            w('G4 水情块', '缓存已刷新或缺meta')
        # G5 火电利用率
        mg5 = re.search(r'火电利用率(\d+)%', gen)
        mg_hf = re.search(r'火电开机参考\s*([\d,]+) MW（\d+台）\| 停机 (\d+)台/([\d,]+) MW', gen)
        if mg5 and mg_hf:
            on, off = _i(mg_hf.group(1)), _i(mg_hf.group(3))
            util = round(on / (on + off) * 100)
            if util == int(mg5.group(1)):
                s('G5 火电利用率', f'{mg5.group(1)}%', f'{on}/({on}+{off})={on/(on+off)*100:.1f}%')
            else:
                f('G5 火电利用率', f'{mg5.group(1)}%', f'{util}%')
        else:
            w('G5 火电利用率', '解析不到')
        # G6 升水(现货/滚动/月度)
        v22 = ph_valid(Dm1)
        spot = sum(x for _, x in v22) / len(v22) if v22 else None
        roll_f = None
        if trends and 'trade_roll_price' in trends:
            roll_f = trends['trade_roll_price'].get(D)
        monthly_f = None
        try:
            mp = _load(SH / '.monthly_platform_prices.json')
            month_key = dt.strftime('%Y-%m')
            prices = [p.get('platform_price') for p in mp.get(month_key, {}).get('prices', {}).values() if p.get('platform_price')]
            monthly_f = sum(prices) / len(prices) if prices else None
        except Exception:
            pass
        # 2026-09-27 v1.2.1：兼容"贴水N元"/零值"持平"（旧版只认"升水"=盲区）；价差比较±1；
        # 空白改[ \t]+防跨行桥接（自审实测：\s+ 可跨行误配；生成端单行成文，属加固）
        mg6 = re.search(r'滚动D\+2~D\+4[ \t]+(\d+)[ \t]元/MWh[ \t]+(?:升水|贴水)([+-]\d+)元', gen)
        mg6m = re.search(r'月度交易价格[ \t]+(\d+)[ \t]元/MWh[ \t]+(?:升水|贴水)([+-]\d+)元', gen)
        mg6f = re.search(r'滚动D\+2~D\+4[ \t]+(\d+)[ \t]元/MWh[ \t]+持平', gen)
        mg6mf = re.search(r'月度交易价格[ \t]+(\d+)[ \t]元/MWh[ \t]+持平', gen)
        mg6s = re.search(r'现货（昨日）[ \t]+(\d+)[ \t]元/MWh', gen)
        items_ok, items_bad = [], []
        if mg6 and roll_f is not None and spot is not None:
            okk = (abs(int(mg6.group(1)) - round(roll_f)) <= 1 and abs(int(mg6.group(2)) - round(roll_f - spot)) <= 1)
            (items_ok if okk else items_bad).append(f'滚动{mg6.group(1)}/{mg6.group(2)}')
        elif mg6f and roll_f is not None and spot is not None:
            okk = (abs(int(mg6f.group(1)) - round(roll_f)) <= 1 and abs(round(roll_f - spot)) <= 1)
            (items_ok if okk else items_bad).append(f'滚动{mg6f.group(1)}/持平')
        if mg6m and monthly_f is not None and spot is not None:
            okk = (abs(int(mg6m.group(1)) - round(monthly_f)) <= 1 and abs(int(mg6m.group(2)) - round(monthly_f - spot)) <= 1)
            (items_ok if okk else items_bad).append(f'月度{mg6m.group(1)}/{mg6m.group(2)}')
        elif mg6mf and monthly_f is not None and spot is not None:
            okk = (abs(int(mg6mf.group(1)) - round(monthly_f)) <= 1 and abs(round(monthly_f - spot)) <= 1)
            (items_ok if okk else items_bad).append(f'月度{mg6mf.group(1)}/持平')
        if mg6s and spot is not None:
            okk = int(mg6s.group(1)) == round(spot)
            (items_ok if okk else items_bad).append(f'现货{mg6s.group(1)}')
        if items_ok or items_bad:
            calc = f'现货{spot:.2f} 滚动{roll_f and f"{roll_f:.2f}"} 月度{monthly_f and f"{monthly_f:.2f}"}'
            if items_bad:
                f('G6 升水三项', f'坏:{items_bad}', calc)
            else:
                s('G6 升水三项', ' '.join(items_ok), calc)
        else:
            w('G6 升水三项', '解析不到')
        # G7 月内D+2~4 横比售电
        g7 = re.findall(r'D\+([234])\((\d+)/(\d+)\)\s+(\d+)\s+([\d-]+)', gen)
        if g7 and sell:
            bads = []
            for _n, mo, da, pavg, rng in g7:
                ms = re.search(rf'{int(mo)}/{int(da)}: 均价(\d+) \| 成交(\d+)MW \| 买卖比[\d.]+ \| 范围([\d-]+)', sell)
                if not ms or ms.group(1) != pavg or ms.group(3) != rng:
                    bads.append(f'{mo}/{da}: 发电{pavg}/{rng} 售电{ms.groups() if ms else None}')
            if not bads:
                s('G7 月内横比', f'{len(g7)}个目标一致', '发电D+2~4=售电9/x')
            else:
                f('G7 月内横比', str(bads[:2]), '')
        else:
            w('G7 月内横比', '解析不到')
        # G8 火电开机参考
        mg8 = re.search(r'火电开机参考\s*([\d,]+) MW', gen)
        thr = None
        if thermal:
            ks_ = sorted(k for k in thermal if k <= D)
            if ks_:
                thr = thermal[ks_[-1]].get('running')
        if mg8 and thr is not None:
            if _i(mg8.group(1)) == round(thr):
                s('G8 火电开机', f'{mg8.group(1)}MW', f'火电库{thr:.0f}MW')
            else:
                f('G8 火电开机', f'{mg8.group(1)}MW', f'{round(thr)}MW')
        else:
            w('G8 火电开机', '解析不到')
        # G9 净缺口横比
        mg9 = re.search(r'净缺口[：:]?\s*\+?(-?\d+)MW', gen)
        if mg9 and m74:
            if int(mg9.group(1)) == gap_disp:
                s('G9 净缺口横比', f'{mg9.group(1)}MW', f'售电{0 if gap_disp is None else gap_disp}MW')
            else:
                f('G9 净缺口横比', f'{mg9.group(1)}MW', f'售电{gap_disp}MW')
        elif mg9:
            w('G9 净缺口横比', '售电侧未解析')
        else:
            w('G9 净缺口横比', '解析不到')
        # G10 水电占比横比
        mg10 = re.search(r'水电(?:占比|占负荷)(\d+)%', gen)
        ms10 = re.search(r'水电(\d+)%', sell) if sell else None
        if mg10 and ms10:
            if mg10.group(1) == ms10.group(1):
                s('G10 水电占比横比', f'{mg10.group(1)}%', f'售电{ms10.group(1)}%')
            else:
                f('G10 水电占比横比', f'{mg10.group(1)}%', f'售电{ms10.group(1)}%')
        else:
            w('G10 水电占比横比', '解析不到')
        # G11 火电开机近7日趋势行
        mg11 = re.search(r'趋势：近7日(\d+)→(\d+)MW', gen)
        if mg11 and thermal:
            ks_ = sorted(k for k in thermal if k <= Dm1)[-7:]
            if len(ks_) == 7:
                a_, b_ = thermal[ks_[0]].get('running'), thermal[ks_[-1]].get('running')
                if int(mg11.group(1)) == round(a_) and int(mg11.group(2)) == round(b_):
                    s('G11 开机近7日', f'{mg11.group(1)}→{mg11.group(2)}MW', f'{a_:.0f}→{b_:.0f}')
                else:
                    f('G11 开机近7日', f'{mg11.group(1)}→{mg11.group(2)}', f'{a_:.0f}→{b_:.0f}')
            else:
                w('G11 开机近7日', '火电库窗口不足')
        else:
            w('G11 开机近7日', '解析不到')
        # G12 六板块7行横比
        # 2026-10-29 修复误报：10-25起售电面板标签由"负荷（预测）"改为"负荷"（改实际口径），
        # 旧正则只认带（预测）的标签 → 解析不到被判不一致。改为两种标签都认。
        _opt = lambda x: re.escape(x) + r'(?:（预测）)?'
        gpairs = [('电价', _opt('电价')), ('水电占比', _opt('水电占比')), ('来水指数', _opt('来水指数')),
                  ('负荷', _opt('负荷')), ('新能源', _opt('新能源')), ('滚动均价', _opt('滚动均价')),
                  ('火电开机', _opt('火电开机'))]
        bads = []
        for gl, sl in gpairs:
            mg = re.search(r'^  ' + re.escape(gl) + r': ([\d.]+(?:→[\d.]+)*) (?:([↑↓])(\d+)%|(持平))', gen, re.M)
            ms = re.search(r'^  ' + sl + r': ([\d.]+(?:→[\d.]+)*) (?:([↑↓])(\d+)%|(持平))', sell, re.M) if sell else None
            if not mg or not ms or mg.groups() != ms.groups():
                bads.append(gl)
        if not bads and gpairs:
            s('G12 六板块横比', '7行与售电一致', '')
        elif bads:
            f('G12 六板块横比', f'不一致: {bads}', '')
        else:
            w('G12 六板块横比', '解析不到')
        # G13 gen趋势窗口头
        mg13 = re.search(r'趋势仪表盘（近7日 (\d{2}-\d{2})~(\d{2}-\d{2})）', gen)
        if mg13:
            if (mg13.group(1), mg13.group(2)) == exp_hdr:
                s('G13 发电窗口头', f'{mg13.group(1)}~{mg13.group(2)}', f'{exp_hdr[0]}~{exp_hdr[1]}')
            else:
                # 2026-11-03: 售电侧显式降级(昨日实际未回填)且窗口终点==数据截止日 → 口径自洽, 判WARN
                _mcut = re.search(r'实际数据截至\s*(\d{2}-\d{2})', sell or '')
                if _mcut and mg13.group(2) == _mcut.group(1):
                    w('G13 发电窗口头', f'{mg13.group(1)}~{mg13.group(2)}(昨日实际未回填,已降级)')
                else:
                    f('G13 发电窗口头', f'{mg13.group(1)}~{mg13.group(2)}', f'{exp_hdr[0]}~{exp_hdr[1]}')
        else:
            w('G13 发电窗口头', '解析不到')
        # G14 发电连续交易行
        mg14 = re.search(r'^(\d+)/(\d+)\s+(\d+)\s+-\s*$', gen, re.M)
        cslots2 = cont_slots()
        if mg14 and cslots2:
            pairs = [(float(x['均价']), float(x['成交量'])) for x in cslots2 if x.get('均价') and x.get('成交量')]
            wavg = sum(p * v for p, v in pairs) / sum(v for _, v in pairs)
            if round(wavg) == int(mg14.group(3)):
                s('G14 发电连续行', f'{mg14.group(1)}/{mg14.group(2)} 均价{mg14.group(3)}', f'档案加权{wavg:.2f}')
            else:
                f('G14 发电连续行', f'{mg14.group(3)}', f'{round(wavg)}')
        elif not cslots2:
            na('G14 发电连续行', '11月连续未成交', '原始档案无连续记录')
        else:
            w('G14 发电连续行', '解析不到')
        # G15 滚动加权均价
        mg15 = re.search(r'滚动加权均价：(\d+)', gen)
        if mg15 and g7:
            allpv = []
            for _n, mo, da, _p, _r in g7:
                slots = roll_slots(f'{dt.year}-{int(mo):02d}-{int(da):02d}')
                if slots:
                    allpv += [(sl['均价'], sl['成交量']) for sl in slots]
            if allpv:
                wavg = sum(p * v for p, v in allpv) / sum(v for _, v in allpv)
                if round(wavg) == int(mg15.group(1)):
                    s('G15 滚动加权均价', f'{mg15.group(1)}', f'档案{wavg:.2f}')
                else:
                    f('G15 滚动加权均价', f'{mg15.group(1)}', f'{round(wavg)}')
        else:
            w('G15 滚动加权均价', '解析不到')

    # ════════ H PDF层抽查 ════════
    sec('H PDF层抽查')
    sell_pdf = RP / 'pdf' / f'daily_{dt.strftime("%Y%m%d")}.pdf'
    gen_pdf = RP / 'gen_side' / f'gen_side_{dt.strftime("%Y%m%d")}.pdf'
    for tag, pp in [('H1 售电PDF', sell_pdf), ('H2 发电PDF', gen_pdf)]:
        if not pp.exists():
            f(tag, '文件不存在', str(pp))
        else:
            st_ = pp.stat()
            mt = datetime.fromtimestamp(st_.st_mtime)
            if is_today and mt.date() != dt:
                f(tag, f'未当日更新(mtime {mt:%m-%d %H:%M})', '应为当日')
            elif st_.st_size < 100_000:
                f(tag, f'体积异常({st_.st_size}B)', '应>100KB')
            else:
                s(tag, f'存在({mt:%m-%d %H:%M}, {st_.st_size}B)', '新鲜')

    def _h_norm(x):
        x = (x or '').replace('−', '-').replace('–', '-').replace('—', '-').replace('％', '%')
        return re.sub(r'[\s,，]', '', x)

    def _h_pdftext(pp):
        try:
            r_ = subprocess.run(['pdftotext', '-layout', str(pp), '-'],
                                capture_output=True, text=True, timeout=120)
            return r_.stdout if r_.returncode == 0 else None
        except Exception:
            return None

    def _h_anchors(src_text):
        """从报告文本抽当日关键值(自包含重解析, 不依赖前文状态)"""
        out = []

        def put(v):
            if v is None:
                return
            v = str(v)
            if len(v) >= 3 and v not in out:
                out.append(v)
        if src_text:
            mm = re.search(r'总可用[:：]?\s*([\d,]+)MW', src_text); put(mm and mm.group(1))
            mm = re.search(r'净缺口[:：]?\s*(-?[\d,]+)MW', src_text); put(mm and mm.group(1).lstrip('-').strip())
            for mm in re.finditer(r'成交(\d+)MW', src_text): put(mm.group(1))
            mm = re.search(r'水电[\d,]+MW\s*\(([\d.]+)%\)', src_text); put(mm and mm.group(1))
            mm = re.search(r'次日电价[↑↓]([\d.]+)%', src_text); put(mm and mm.group(1))
            mm = re.search(r'偏空比例\s*(\d+)%', src_text); put(mm and (mm.group(1) + '%'))
            mm = re.search(r'高(\d+) 低(-?\d+)', src_text); put(mm and mm.group(1)); put(mm and mm.group(2))
            mm = re.search(r'综合来水指数[:：]\s*(0\.\d+)', src_text); put(mm and mm.group(1))
            mm = re.search(r'水位([\d.]+)\s+距汛限', src_text); put(mm and mm.group(1))
            for mm in re.finditer(r'蓄水 \+([\d.]+)万m³', src_text): put(mm.group(1))
            mm = re.search(r'火电开机参考\s*([\d,]+) MW', src_text); put(mm and mm.group(1))
            mm = re.search(r'停机 \d+台/([\d,]+) MW', src_text); put(mm and mm.group(1))
            mm = re.search(r'火电利用率(\d+)%', src_text); put(mm and (mm.group(1) + '%'))
            # 2026-09-27 v1.2.2：兼容"贴水-"（旧版只认"升水+"，贴水日少抽锚点）；空白[ \t]+防跨行
            mm = re.search(r'月度交易价格[ \t]+(\d+)[ \t]元/MWh[ \t]+(?:升水\+|贴水-)(\d+)元', src_text)
            if mm:
                put(mm.group(1)); put(mm.group(2))
        return out

    for tag, pp, txt_src in [('H3 售电PDF锚点', sell_pdf, sell), ('H4 发电PDF锚点', gen_pdf, gen)]:
        anchors = _h_anchors(txt_src)
        if not anchors:
            w(tag, '无锚点(报告文本缺失)')
            continue
        if not pp.exists():
            w(tag, 'PDF缺失, 跳过锚点')
            continue
        body = _h_pdftext(pp)
        if body is None:
            w(tag, 'pdftotext不可用/失败')
            continue
        nb = _h_norm(body)
        miss = [a for a in anchors if _h_norm(a) not in nb]
        if not miss:
            s(tag, f'{len(anchors)}/{len(anchors)} 命中', ' '.join(anchors)[:80])
        elif len(miss) == 1:
            w(tag, f'疑似抽取缺漏: {miss[0]}', f'命中 {len(anchors)-1}/{len(anchors)}')
        else:
            f(tag, f'缺{len(miss)}项: {miss[:5]}', f'命中 {len(anchors)-len(miss)}/{len(anchors)}')

    # ════════ H5-H7 周报PDF体检（2026-12-29 C3，只读；失败只⚠️不❌） ════════
    _wp = RP / 'weekly_latest.pdf'
    _wtp = RP / 'weekly_latest.txt'
    _wtxt = _wtp.read_text(encoding='utf-8') if _wtp.exists() else None
    _wbody = None
    if not _wp.exists():
        w('H5 周报PDF', '文件不存在', str(_wp))
    else:
        _wst = _wp.stat()
        _wmt = datetime.fromtimestamp(_wst.st_mtime)
        _wage = (dt - _wmt.date()).days
        if _wage > 8 or _wage < 0:
            w('H5 周报PDF', f'不新鲜(mtime {_wmt:%m-%d %H:%M}, age {_wage}d)', '周报每周六更新，阈值≤8天')
        elif _wst.st_size < 100_000:
            w('H5 周报PDF', f'体积异常({_wst.st_size}B)', '应>100KB')
        else:
            _wwant = []
            if _wtxt:
                for _pat in (r'周均价\s*([\d.]+)\s*元/MWh',
                             r'水电占比均值\s*([\d.]+)%',
                             r'火电日均开机\s*([\d,]+)MW'):
                    _mm = re.search(_pat, _wtxt)
                    if _mm:
                        _wwant.append(_mm.group(1).replace(',', ''))
            _wbody = _h_pdftext(_wp)
            if _wbody is None:
                w('H5 周报PDF', 'pdftotext失败/不可用', '')
            elif not _wwant:
                w('H5 周报PDF', 'weekly_latest.txt缺失或锚点未解析', '')
            else:
                _wn = _h_norm(_wbody)
                _wmiss = [a for a in _wwant if _h_norm(a) not in _wn]
                if _wmiss:
                    w('H5 周报PDF', f'锚点缺{len(_wmiss)}/{len(_wwant)}: {_wmiss[:3]}', '')
                else:
                    s('H5 周报PDF', f'存在({_wmt:%m-%d %H:%M}, {_wst.st_size}B) 锚点{len(_wwant)}/{len(_wwant)}', f'age {_wage}d')

    if _wp.exists() and _wbody is not None:
        try:
            _pi = subprocess.run(['pdfinfo', str(_wp)], capture_output=True, text=True, timeout=60)
            _mpg = re.search(r'^Pages:\s+(\d+)', _pi.stdout, re.M)
            if not _mpg:
                w('H6 周报PDF页数表数', 'pdfinfo无页数', '')
            else:
                _npg = int(_mpg.group(1))
                _tabs = sorted(set(re.findall(r'(?m)^\s*表\s*(\d+[a-z]?)\b', _wbody)))
                _disp6 = f'{_npg}页 | {len(_tabs)}表'
                if _npg < 12 or len(_tabs) < 16:
                    w('H6 周报PDF页数表数', _disp6, '低于基线 12页/16表')
                else:
                    s('H6 周报PDF页数表数', _disp6, '基线 W52=14页/16表')
        except Exception as _e6:
            w('H6 周报PDF页数表数', f'异常 {type(_e6).__name__}', '')
    else:
        w('H6 周报PDF页数表数', 'PDF不可读，跳过', '')

    try:
        def _h_envv(_name, _default):
            _v = os.environ.get(_name)
            if _v:
                return _v
            try:
                for _ln in open(os.path.expanduser('~/.hermes/.env'), encoding='utf-8'):
                    if _ln.startswith(_name + '='):
                        return _ln.split('=', 1)[1].strip().strip('"').strip("'")
            except Exception:
                pass
            return _default
        _wfs = sorted(RP.glob('weekly_W*.pdf'), key=lambda p: p.stat().st_mtime)
        _wobj = _wfs[-1].name if _wfs else (_wp.name if _wp.exists() else '')
        if not _wobj:
            w('H7 周报OSS HEAD', '无周报PDF文件', '')
        else:
            _bk = _h_envv('OSS_BUCKET', 'sc-power-trade')
            _ep = _h_envv('OSS_ENDPOINT', 'oss-cn-chengdu.aliyuncs.com')
            _url = f'https://{_bk}.{_ep}/weekly-report/{_wobj}'
            _cr = subprocess.run(['curl', '-sI', '--max-time', '20', _url],
                                 capture_output=True, text=True, timeout=30)
            _fl = _cr.stdout.strip().splitlines()[0] if _cr.stdout.strip() else ''
            _mst = re.search(r'HTTP/\S+\s+(\d{3})', _fl)
            if _mst and _mst.group(1) == '200':
                s('H7 周报OSS HEAD', f'200 {_wobj}', _url)
            else:
                w('H7 周报OSS HEAD', f'{"HTTP "+_mst.group(1) if _mst else "无HTTP响应"} {_wobj}', _fl[:80])
    except Exception as _e7:
        w('H7 周报OSS HEAD', f'异常 {type(_e7).__name__}', '')

    # ════════ I 水情链新鲜度（2026-10-09 断供事故后新增，防再次静默） ════════
    sec('I 水情链新鲜度')
    if resv is not None:
        try:
            _ages, _src_mix = [], {}
            for _r in resv:
                _src_mix[_r.get('来源', '?')] = _src_mix.get(_r.get('来源', '?'), 0) + 1
                _ts = str(_r.get('时间', ''))[:10]
                if _ts:
                    try:
                        _ages.append((dt - _date.fromisoformat(_ts)).days)
                    except Exception:
                        pass
            if _ages:
                _na = min(_ages)
                _f3 = sum(1 for a in _ages if a <= 3)
                _disp = f'最新D-{_na} | ≤3天{_f3}/{len(_ages)}站 | 来源{dict(sorted(_src_mix.items()))}'
                if _na <= 1 and _f3 >= len(_ages) * 0.5:
                    s('I 水情新鲜度', _disp, '阈值: 最新≤D-1 且 ≥半数站≤3天')
                elif _na <= 2 and _f3 >= len(_ages) * 0.25:
                    w('I 水情新鲜度', _disp, '降级预警: 最新D-2 或 新鲜站不足半数')
                else:
                    f('I 水情新鲜度', _disp, f'断供: 最新D-{_na} 或 新鲜站<1/4 — 日报水情块可能回退旧值!')
            else:
                w('I 水情新鲜度', '缓存无站级时间戳')
        except Exception as e:
            w('I 水情新鲜度', f'重算异常: {type(e).__name__} {e}')
    else:
        w('I 水情新鲜度', '水情缓存不可用')

    # ════════ J type31可用性（2026-12-29 v1.5：防断档静默） ════════
    sec('J type31可用性')
    if isinstance(trends, dict):
        try:
            _rw = trends.get('retain_wgdl') or {}
            _jwin = [(win_start + timedelta(days=i)).isoformat() for i in range(7)]  # D-7 ~ D-1
            _jhave = [d for d in _jwin if _rw.get(d) not in (None, '')]
            _jlast = max((d for d, v in _rw.items() if v not in (None, '')), default='无')
            _jdisp = f'{len(_jhave)}/7天 | 最近可用 {_jlast}'
            if len(_jhave) >= 5:
                s('J type31可用天数', _jdisp, '阈值≥5/7（D-7~D-1）')
            else:
                f('J type31可用天数', _jdisp,
                  'type31断档<5/7（D-7~D-1）→ 周报②只剩部分天均值；需上游追数')
        except Exception as e:
            w('J type31可用天数', f'重算异常: {type(e).__name__} {e}')
    else:
        w('J type31可用天数', '趋势库不可用')

    # 历史日期模式: ❌统一降级为⚠️(源数据为当前态, 非点位快照)
    if not is_today:
        for i, item in enumerate(RES):
            if item[0] == 'FAIL':
                _lv, _t, _d, _c, _n = item
                RES[i] = ('WARN', _t, _d, '', (_n + '；' if _n else '') + '历史模式降级(源非点位快照)')

    # ════════ 输出 ════════
    print(f'数值与计算审计 {D}（独立重算，只读）')
    print('数据源: fc快照/趋势库/火电库/价格库/月内档案/水情缓存/因子历史')
    n_ok = n_w = n_f = n_na = 0
    n_item = 0
    for lv, tag, disp, calc, note in RES:
        if lv == 'SEC':
            print(f'\n[{tag}]')
            continue
        n_item += 1
        mark = {'OK': '✅', 'WARN': '⚠️', 'FAIL': '❌', 'NA': '➖'}[lv]
        if lv == 'OK':
            n_ok += 1
        elif lv == 'WARN':
            n_w += 1
        elif lv == 'NA':
            n_na += 1
        else:
            n_f += 1
        print(f'{mark} {tag:22s} {disp}')
        if calc:
            print(f'      ↳ 重算: {calc}')
        if note:
            print(f'      ↳ {note}')
    warns = [t for lv, t, *_ in RES if lv == 'WARN']
    fails = [t for lv, t, *_ in RES if lv == 'FAIL']
    nas = [t for lv, t, *_ in RES if lv == 'NA']
    print()
    if warns:
        print('⚠️清单: ' + '; '.join(warns))
    if fails:
        print('❌清单: ' + '; '.join(fails))
    if nas:
        print('➖N/A: ' + '; '.join(nas))
    if n_w == 0 and n_f == 0:
        print(f'共 {n_item} 项全通过' + (f' | ➖N/A {n_na}' if n_na else ''))
    else:
        tail = f'共 {n_item} 项 | ✅{n_ok}'
        if n_w: tail += f' ⚠️{n_w}'
        if n_f: tail += f' ❌{n_f}'
        if n_na: tail += f' | ➖N/A {n_na}'
        print(tail)
    return 1 if n_f else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f'❌ 审计脚本异常: {type(e).__name__}: {e}')
        print('共 0 项 | ✅0 ⚠️0 ❌1')
        sys.exit(1)
