#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对：模型广场单价（按实际分组）能否复现中转 /usage 的计价。

背景：同一模型在不同分组的官方价可能不同（实测 deepseek-v4.1-flash：
签到站国模大杂烩 $1e-6/$4e-6，抽奖站 Deepseek常规 $2e-6/$8e-6，
cache_read 差 17.5 倍）。所以必须按 (模型 + 实际分组) 取价，不能只按模型名。

用法：
  python model_cost_check.py            # 抓 /usage + 模型广场，核对逐条单价
  python model_cost_check.py --offline  # 用已有 _usage_all.json / _plaza_full.json
"""
import argparse
import collections
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import channel_check as cc
import model_price as mp
import paths

USAGE = paths.cfg_path("_usage_all.json")
PLAZA = paths.cfg_path("_plaza_full.json")


def fetch_usage(days=None, max_pages=25):
    accounts = cc.load_accounts()
    base = accounts['lottery']['base_url']
    token = cc.login(accounts['lottery'], 40)
    params = {'page': 1, 'page_size': 100}
    if days:
        from datetime import datetime, timedelta
        params['start_date'] = (datetime.now() - timedelta(days=days - 1)).strftime('%Y-%m-%d')
    items, page = [], 1
    while page <= max_pages:
        params['page'] = page
        d = cc.api_get(base, token, '/usage', params, 40)
        batch = d.get('items') or []
        items.extend(batch)
        if page >= (d.get('pages') or 1) or not batch:
            break
        page += 1
    with open(USAGE, 'w', encoding='utf-8') as f:
        json.dump(items, f, ensure_ascii=False)
    return items


def price_index(rows):
    """(模型, 分组名) -> 单价；另存 模型 -> 各分组单价列表。"""
    by_pair, by_model = {}, collections.defaultdict(list)
    for r in rows:
        if r.get('in') is None:
            continue
        rec = {'site': r.get('site'), 'group': r.get('group'), 'rate': r.get('rate'),
               'in': r['in'], 'out': r.get('out'),
               'cache_read': r.get('cache_read'), 'cache_write': r.get('cache_write'),
               'intervals': r.get('intervals') or []}
        by_pair[(r.get('model'), r.get('group'))] = rec
        by_model[r.get('model')].append(rec)
    return by_pair, by_model


def calc_cost(it, p):
    """按单价字段算 total_cost；命中长上下文时用 intervals 里对应档的单价。"""
    if not p:
        return None
    unit_map = {'in': p.get('in'), 'out': p.get('out'),
                'cache_read': p.get('cache_read'), 'cache_write': p.get('cache_write')}
    # 长上下文：中转 long_context_billing_applied=True 时用 intervals 最高档（通常 2x）
    if it.get('long_context_billing_applied') and p.get('intervals'):
        high = max(p['intervals'], key=lambda x: (x.get('input_price') or 0))
        if high.get('input_price') is not None:
            unit_map['in'] = high['input_price']
        if high.get('output_price') is not None:
            unit_map['out'] = high['output_price']
        if high.get('cache_read_price') is not None:
            unit_map['cache_read'] = high['cache_read_price']
    parts = [('input_tokens', 'in'), ('output_tokens', 'out'),
             ('cache_read_tokens', 'cache_read'), ('cache_creation_tokens', 'cache_write')]
    total, missing = 0.0, []
    for token_key, price_key in parts:
        token = float(it.get(token_key) or 0)
        unit = unit_map.get(price_key)
        if unit is None:
            if token:
                missing.append(price_key)
            continue
        total += token * float(unit)
    return total, missing


def main():
    ap = argparse.ArgumentParser(description='核对模型广场单价 vs 中转 /usage 计价')
    ap.add_argument('--offline', action='store_true', help='用本地已抓数据')
    ap.add_argument('--days', type=int, default=None, help='只查最近 N 天')
    args = ap.parse_args()

    usage = (json.load(open(USAGE, encoding='utf-8')) if args.offline and os.path.exists(USAGE)
             else fetch_usage(args.days))
    plaza = json.load(open(PLAZA, encoding='utf-8')) if os.path.exists(PLAZA) else []
    by_pair, by_model = price_index(plaza)
    print('usage 记录 {} 条 | 模型广场价格行 {} 条'.format(len(usage), len(plaza)))

    # 逐条按实际分组核对
    exact, mismatch, no_price = 0, [], []
    for it in usage:
        model = it.get('model')
        group = (it.get('group') or {}).get('name')
        actual = float(it.get('total_cost') or 0)
        if actual == 0:
            continue
        p = by_pair.get((model, group))
        if not p:
            no_price.append((model, group))
            continue
        got = calc_cost(it, p)
        if not got:
            continue
        calc, missing = got
        if missing:
            no_price.append((model, group + ' 缺' + ','.join(missing)))
            continue
        if abs(calc - actual) < max(0.01, actual * 0.02):
            exact += 1
        else:
            mismatch.append((model, group, actual, calc, p))

    print('按实际分组单价复现成功: {}/{} ({:.1%})'.format(
        exact, exact + len(mismatch) + len(no_price),
        exact / max(exact + len(mismatch) + len(no_price), 1)))
    print('对不上:', len(mismatch), '| 无价/缺字段:', len(no_price))
    for m, g, actual, calc, p in mismatch[:8]:
        print('  {} / {} 实际${:.4f} 算${:.4f} 差${:.4f} (in${:.0e} out${:.0e} cr${:.0e})'.format(
            m, g, actual, calc, actual - calc, p['in'], p['out'], p['cache_read'] or 0))

    # 按模型列出各分组单价差异（帮用户发现同名不同价）
    print('\n=== 同名模型多组定价差异（前 12 个）===')
    shown = 0
    for model, variants in sorted(by_model.items()):
        uniq = {(v['in'], v['out'], v['cache_read']) for v in variants}
        if len(uniq) > 1 and shown < 12:
            print(' {}'.format(model))
            for v in sorted(variants, key=lambda x: (x['in'] or 0)):
                print('   {:12} {:32} in${:.0e} out${:.0e} cr${:.0e}'.format(
                    v['site'], str(v['group'])[:32], v['in'], v['out'], v['cache_read'] or 0))
            shown += 1


if __name__ == '__main__':
    main()
