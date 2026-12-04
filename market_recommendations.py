"""Read-only cross-market recommendations with conservative holding-period scenarios."""
import json
import math
import os
import sqlite3
import statistics
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from urllib.parse import quote, urlsplit

from flask import Blueprint, jsonify, request, send_from_directory
from requests import RequestException

from buff_access import BuffAccess, BuffAccessError

from market_sources import (MarketSources, SourceError, name_key, number, quote_row,
                            read_response, steam_timestamp, verified_wallet_currency)

DAY = 86400
DEFAULTS = {'appid': 730, 'budget': 1000, 'min_price': 0.5, 'max_price': 500,
            'target_discount': 90, 'stress_target_discount': None, 'hold_days': 7, 'min_daily_volume': 20,
            'fee_percent': 15, 'wallet_value': 75, 'slippage': 2, 'max_candidates': 40,
            'rank_mode': 'discount', 'advanced_filters': False,
            'discount_ratio': 0.9, 'stress_discount_ratio': None}


class Store:
    def __init__(self, directory):
        self.path = os.path.join(directory, 'recommendations.sqlite3')
        self.lock = threading.RLock()
        self.initialized = False

    def connect(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        if not self.initialized:
            conn.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, ts REAL NOT NULL)')
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self.initialized = True
        return conn

    def get(self, key):
        with self.lock, closing(self.connect()) as conn, conn:
            row = conn.execute('SELECT value, ts FROM cache WHERE key=?', (key,)).fetchone()
        return {'value': json.loads(row[0]), 'ts': row[1]} if row else None

    def put(self, key, value):
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self.lock, closing(self.connect()) as conn, conn:
            conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)',
                         (key, payload, time.time()))


def options(body):
    if not isinstance(body, dict):
        raise ValueError('筛选参数必须是对象')
    body = dict(body)
    for ratio_key, legacy_key in (('discount_ratio', 'target_discount'),
                                  ('stress_discount_ratio', 'stress_target_discount')):
        if ratio_key not in body:
            continue
        value = body[ratio_key]
        if ratio_key == 'stress_discount_ratio' and (value is None or value == ''):
            body[legacy_key] = None
            continue
        ratio = number(value)
        if ratio is None or not 0.1 <= ratio <= 1:
            raise ValueError('折扣比例请输入0.1至1，例如0.85表示8.5折，而不是填写8.5或85')
        body[legacy_key] = float(Decimal(str(ratio)) * 100)
    result = dict(DEFAULTS)
    limits = {'appid': (1, 99999999), 'budget': (1, 10000000), 'min_price': (0.01, 1000000),
              'max_price': (0.01, 1000000), 'target_discount': (1, 100), 'hold_days': (1, 14),
              'min_daily_volume': (1, 10000000), 'fee_percent': (0, 30),
              'wallet_value': (1, 100), 'slippage': (0, 20), 'max_candidates': (10, 100)}
    for key, (low, high) in limits.items():
        value = number(body.get(key, result[key]))
        if value is None or not low <= value <= high:
            raise ValueError(key + ' 超出允许范围')
        result[key] = int(value) if key in ('appid', 'hold_days', 'max_candidates') else value
    if result['min_price'] > result['max_price']:
        raise ValueError('最低购入价不能高于最高购入价')
    advanced = body.get('advanced_filters', False)
    if not isinstance(advanced, bool):
        raise ValueError('高级筛选开关必须是布尔值')
    result['advanced_filters'] = advanced
    stress_limit = body.get('stress_target_discount')
    if stress_limit is not None and stress_limit != '':
        stress_limit = number(stress_limit)
        if stress_limit is None or not 1 <= stress_limit <= 100:
            raise ValueError('压力情景折扣须在0.1至10折之间，或留空不筛选')
        result['stress_target_discount'] = stress_limit
    result['rank_mode'] = body.get('rank_mode', 'discount')
    if result['rank_mode'] not in ('balanced', 'discount', 'profit'):
        raise ValueError('排序方式无效')
    result['discount_ratio'] = result['target_discount'] / 100
    result['stress_discount_ratio'] = (result['stress_target_discount'] / 100
                                      if result['stress_target_discount'] is not None else None)
    return result


def net_cents(buyer_cents, fee_percent=15):
    """Inverse of existing Steam fee convention, using exact cents and binary search."""
    rate = Decimal(str(fee_percent))
    steam, game = min(Decimal(5), rate), max(Decimal(0), rate - 5)
    def fees(net):
        return sum(max(1, int(Decimal(net) * r / 100)) for r in (steam, game) if r > 0)
    lo, hi = 0, max(0, int(buyer_cents))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if mid + fees(mid) <= buyer_cents:
            lo = mid
        else:
            hi = mid - 1
    return lo


def quantile(values, fraction):
    seq = sorted(values)
    pos = (len(seq) - 1) * fraction
    lo = int(pos)
    return seq[lo] + (seq[min(lo + 1, len(seq) - 1)] - seq[lo]) * (pos - lo)


def history_curve(points, now):
    """Completed UTC days only; missing days remain gaps, never invented trades."""
    today = int(now // DAY)
    buckets = {}
    for point in points:
        if not isinstance(point, dict):
            continue
        try:
            stamp = steam_timestamp(point.get('time'))
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        price, volume = number(point.get('price')), number(point.get('volume'))
        if (stamp is None or price is None or volume is None
                or not 0 < price <= 1000000000 or not 1 <= volume <= 1000000000000):
            continue
        day = int(stamp // DAY)
        if not today - 30 <= day < today:
            continue
        buckets.setdefault(day, []).append((price, volume))
    series = []
    for day, entries in sorted(buckets.items()):
        total = sum(v for _, v in entries)
        acc = 0
        median = None
        for price, volume in sorted(entries):
            acc += volume
            if acc >= total / 2:
                median = price
                break
        series.append({'day': datetime.fromtimestamp(day * DAY, timezone.utc).strftime('%Y-%m-%d'),
                       'time': day * DAY, 'price': median, 'volume': total})
    return series


def history_metrics(points, holding, now):
    today = int(now // DAY)
    series = history_curve(points, now)
    days = {int(point['time'] // DAY): point for point in series}
    required = max(21, holding * 2 + 1)
    if len(days) < required:
        raise ValueError('近30天有效成交历史不足' + str(required) + '天')
    ordered = sorted(days)
    if today - ordered[-1] > 2:
        raise ValueError('最近成交历史超过2天未更新')
    if max(b - a for a, b in zip(ordered, ordered[1:])) > 3:
        raise ValueError('成交历史存在超过3天的缺口')
    prices = [days[d]['price'] for d in ordered]
    changes = [math.log(days[d]['price'] / days[d-1]['price']) for d in ordered if d-1 in days]
    windows = [(days[d + holding]['price'] / days[d]['price'] - 1)
               for d in ordered if all(d + offset in days for offset in range(holding + 1))]
    if len(windows) < 5:
        raise ValueError('缺少连续的持有期历史样本')
    peak, drawdown = prices[0], 0
    for price in prices:
        peak = max(peak, price)
        drawdown = max(drawdown, 1 - price / peak)
    last = ordered[-1]
    weekly = [days[d]['price'] for d in ordered if d >= last - 6]
    reference = days.get(last - 7)
    change7 = prices[-1] / reference['price'] - 1 if reference else None
    current_week = [days[d]['volume'] for d in ordered if last - 6 <= d <= last]
    previous_week = [days[d]['volume'] for d in ordered if last - 13 <= d <= last - 7]
    volume_ratio = (statistics.mean(current_week) / statistics.mean(previous_week)
                    if len(current_week) >= 5 and len(previous_week) >= 5 else None)
    volatility = statistics.pstdev(changes) if len(changes) > 1 else 0
    stress = max(0.05, -quantile(windows, 0.10), volatility * math.sqrt(holding) * 1.65)
    return {'days': len(days), 'coverage': len(days) / 30, 'median30': statistics.median(prices),
            'median7': statistics.median(weekly), 'avg_daily_volume': sum(v['volume'] for v in days.values()) / 30,
            'volatility': volatility, 'drawdown': drawdown, 'change7': change7,
            'volume_ratio7': volume_ratio, 'period_change': prices[-1] / prices[0] - 1,
            'holding_downside': min(0.95, stress), 'holding_samples': len(windows),
            'sparkline': series}


def curve_review(stats, series, current, cost, stress_net, current_cash_profit, opts, history):
    """Explain historical risk, not a forecast or an additional eligibility gate."""
    review = {'state': 'insufficient', 'label': '数据不足', 'reasons': [],
              'hold_days': opts['hold_days'], 'latest_day': series[-1]['day'] if series else None,
              'price_position': None, 'premium30': None, 'break_even_price': None,
              'break_even_drop': None}
    if history.get('refresh_state') == 'pending':
        review.update(state='pending', label='曲线分析中', reasons=['本轮报价已更新，正在读取成交曲线'])
        return review
    cents = int((Decimal(str(cost)) * 100).to_integral_value(rounding=ROUND_CEILING))
    rate = Decimal(str(opts['fee_percent']))
    rates = (min(Decimal(5), rate), max(Decimal(0), rate - 5))
    break_even = (cents + sum(max(1, int(Decimal(cents) * r / 100)) for r in rates if r > 0)) / 100
    review.update(break_even_price=break_even, break_even_drop=1 - break_even / current)
    if not stats:
        review['reasons'] = [history.get('refresh_note') or '成交历史覆盖或连续样本不足，不能判断行情稳定性']
        return review
    prices = [p['price'] for p in series]
    low, high = min(prices), max(prices)
    position = ((current - low) / (high - low) if high > low else None)
    premium = current / stats['median30'] - 1
    review.update(price_position=position, premium30=premium)
    warnings = []
    change = stats['change7']
    if change is None:
        warnings.append('缺少7日前对应成交价，短期趋势尚不完整')
    elif change <= -.08:
        warnings.append('近7日成交价下跌' + str(round(-change * 100, 1)) + '%，留意继续下行')
    elif change >= .15:
        warnings.append('近7日成交价上涨' + str(round(change * 100, 1)) + '%，需防追高回落')
    if stats['volatility'] > .08 or stats['drawdown'] > .25:
        warnings.append('日波动或最大回撤偏大，冷却期间存在明显价格风险')
    if premium > .12 or (position is not None and position > 1):
        warnings.append('当前卖单价高于近期成交区间或中位价，账面折扣可能偏乐观')
    if stats['avg_daily_volume'] < opts['min_daily_volume']:
        warnings.append('日均成交量偏低，最低挂单价不代表可按该价快速售出')
    if stats['volume_ratio7'] is not None and stats['volume_ratio7'] < .6:
        warnings.append('近7日成交量较前7日下降超过40%，流动性走弱')
    if stress_net is None or stress_net <= cost:
        warnings.append('按持有期历史压力估计，扣费后余额不能充分覆盖购入本金')
    if current_cash_profit <= 0:
        warnings.append('按所填余额折价计算，当前现金参考收益不为正；钱包余额收益不等于现金盈利')
    if history.get('refresh_state') in ('stale', 'unavailable'):
        review['reasons'] = [history.get('refresh_note') or '历史本轮更新失败，仅展示旧曲线'] + warnings
        return review
    review.update(state='watch' if warnings else 'consider', label='建议观望' if warnings else '可考虑')
    review['reasons'] = warnings or [
        '近期趋势、波动及成交量未触发当前风险提示',
        '当前折扣满足设置，持有期历史压力估计仍可覆盖购入本金',
        '只代表历史条件相对合适，不保证冷却后价格或成交']
    if history.get('refresh_state') == 'import':
        review['reasons'].append('历史来自用户导入，真实性和完整性需自行核对')
    return review


def evaluate(name, buys, steam, history, opts, now=None):
    now = now or time.time()
    if steam.get('currency') != 'CNY':
        raise ValueError('Steam 当前报价币种未经人民币确认')
    advanced = opts.get('advanced_filters', False)
    history = history if isinstance(history, dict) else {}
    if not 0 <= now - number(steam.get('observed_at'), 0) <= 1800:
        raise ValueError('Steam 报价超过30分钟，等待更新')
    scan_start = number(opts.get('scan_started_at'), 0)
    if opts.get('fresh_quotes') and number(steam.get('observed_at'), 0) < scan_start:
        raise ValueError('Steam 本轮未获取新报价，旧缓存不作为当前推荐')
    valid = [b for b in buys if b.get('currency') == 'CNY' and number(b.get('buy_price'), 0) > 0
             and 0 <= now - number(b.get('observed_at'), 0) <= 1800
             and (not opts.get('fresh_quotes') or (b.get('refresh_mode') == 'network'
                  and number(b.get('retrieved_at'), 0) >= scan_start))
             and (b.get('available') is None or number(b['available'], 0) > 0)]
    if not valid:
        raise ValueError('本轮没有新获取的有效人民币购入报价，未用旧缓存或导入价格冒充实时数据'
                         if opts.get('fresh_quotes') else '没有30分钟内有效的人民币购入报价')
    valid.sort(key=lambda b: b['buy_price'])
    best = valid[0]
    cost = best['buy_price']
    if not opts['min_price'] <= cost <= min(opts['max_price'], opts['budget']):
        raise ValueError('购入价格超出预算或单价范围')
    stats, history_note, risk_notes = None, '', []
    series = history_curve(history.get('points') or [], now) if history.get('currency') == 'CNY' else []
    try:
        if history.get('currency') != 'CNY':
            raise ValueError('暂无已确认人民币币种的成交历史')
        stats = history_metrics(history.get('points') or [], opts['hold_days'], now)
    except ValueError as error:
        if advanced:
            raise
        history_note = history.get('refresh_note') or str(error)
    if not advanced:
        risk_notes.append('高级筛选未启用，入选不代表行情稳定')
    if stats:
        low_volume = stats['avg_daily_volume'] < opts['min_daily_volume']
        volatile = (stats['volatility'] > 0.08 or stats['drawdown'] > 0.25
                    or abs(stats['change7'] or 0) > 0.20)
        if advanced and low_volume:
            raise ValueError('真实日均成交量不足')
        if advanced and volatile:
            raise ValueError('近期波动或回撤偏大，不符合高级筛选')
        if low_volume:
            risk_notes.append('历史日均成交量低于高级筛选阈值')
        if volatile:
            risk_notes.append('历史波动或回撤偏大，请单独评估风险')
    else:
        risk_notes.append(history_note + '；不估算压力折扣')
    current = number(steam.get('lowest'), 0)
    if current <= 0:
        raise ValueError('当前售价无效')
    if stats and current > stats['median30'] * 1.20:
        if advanced:
            raise ValueError('当前售价偏离30天中位价过大')
        risk_notes.append('当前售价明显高于30天中位价')
    safe_cents, net = None, None
    if stats:
        safe = min(max(0, current - .01), stats['median7'], stats['median30'])
        safe *= (1 - stats['holding_downside']) * (1 - opts['slippage'] / 100)
        safe_cents = int((Decimal(str(safe)) * 100).to_integral_value(rounding=ROUND_FLOOR))
        net = net_cents(safe_cents, opts['fee_percent']) / 100
    current_net = net_cents(round(current * 100), opts['fee_percent']) / 100
    if current_net <= 0:
        raise ValueError('当前售价扣费后余额不足')
    current_ratio = float(Decimal(str(cost)) / Decimal(str(current_net)))
    stress_ratio = float(Decimal(str(cost)) / Decimal(str(net))) if net is not None and net > 0 else None
    current_discount = current_ratio * 100
    stress_discount = stress_ratio * 100 if stress_ratio is not None else None
    if current_ratio > opts.get('discount_ratio', opts['target_discount'] / 100):
        raise ValueError('当前情景扣费后折扣未达到目标')
    stress_limit = opts.get('stress_target_discount')
    if stress_limit is not None and stats is None:
        raise ValueError('已设置压力折扣筛选，但成交历史不足或币种未确认；可清空压力折扣仅筛选当前情景')
    if stress_limit is not None and (stress_ratio is None or stress_ratio > stress_limit / 100):
        raise ValueError('压力情景折扣未达到单独设置的目标')
    current_roi = (current_net - cost) / cost
    stress_roi = (net - cost) / cost if net is not None else None
    score = 0
    if stats:
        liquidity = min(1, math.log1p(stats['avg_daily_volume']) / math.log(1001))
        score = current_roi * 100 * stats['coverage'] * (0.5 + liquidity / 2) / (1 + stats['drawdown'] * 4)
    qty_cap = max(1, int(stats['avg_daily_volume'] * .01)) if stats else 1
    stock = int(best['available']) if best.get('available') is not None else 1
    qty = max(0, min(int(opts['budget'] / cost), qty_cap, stock))
    cash_equivalent = net * opts['wallet_value'] / 100 if net is not None else None
    current_cash_equivalent = current_net * opts['wallet_value'] / 100
    analysis = curve_review(stats, series, current, cost, net, current_cash_equivalent - cost, opts, history)
    if history.get('refresh_note'):
        risk_notes.append(history['refresh_note'])
    reasons = ([str(stats['days']) + '天有效成交历史', '日均成交 ' + str(round(stats['avg_daily_volume'])),
                '持有期压力跌幅 ' + str(round(stats['holding_downside'] * 100, 1)) + '%']
               if stats else ['按当前报价及基础条件入选', '压力情景暂不可用'])
    return {'market_hash_name': name, 'name_zh': steam.get('name_zh') or best.get('name_zh') or name,
            'appid': opts['appid'], 'platform': best['platform'], 'buy_price': round(cost, 2),
            'buy_url': best.get('url', ''), 'quotes': valid, 'steam_lowest': current,
            'steam_net': current_net, 'conservative_price': safe_cents / 100 if safe_cents is not None else None,
            'conservative_net': net,
            'current_discount': round(current_discount, 2),
            'current_discount_ratio': round(current_ratio, 6),
            'stress_discount_ratio': round(stress_ratio, 6) if stress_ratio is not None else None,
            'current_wallet_profit': round(current_net - cost, 2),
            'current_wallet_roi': round(current_roi * 100, 2),
            'current_cash_equivalent': round(current_cash_equivalent, 2),
            'current_cash_profit': round(current_cash_equivalent - cost, 2),
            'current_batch_wallet_profit': round((current_net - cost) * qty, 2),
            'stress_discount': round(stress_discount, 2) if stress_discount is not None else None,
            'discount': round(stress_discount, 2) if stress_discount is not None else None,
            'wallet_profit': round(net - cost, 2) if net is not None else None,
            'wallet_roi': round(stress_roi * 100, 2) if stress_roi is not None else None,
            'cash_equivalent': round(cash_equivalent, 2) if cash_equivalent is not None else None,
            'cash_profit': round(cash_equivalent - cost, 2) if cash_equivalent is not None else None,
            'suggested_qty': qty, 'batch_cost': round(cost * qty, 2),
            'batch_wallet_profit': round((net - cost) * qty, 2) if net is not None else None,
            'score': round(score, 3), 'metrics': stats, 'observed_at': min(steam['observed_at'], best['observed_at']),
            'curve_points': series, 'analysis': analysis,
            'steam_observed_at': steam['observed_at'], 'buy_observed_at': best['observed_at'],
            'buy_retrieved_at': best.get('retrieved_at', best['observed_at']),
            'fresh_quotes': bool(opts.get('fresh_quotes')),
            'history_fetched_at': history.get('fetched_at'),
            'history_refresh_state': history.get('refresh_state'),
            'history_refresh_note': history.get('refresh_note', ''),
            'history_source': history.get('source') or '未读取历史', 'risk_notes': risk_notes,
            'stress_unavailable_reason': history_note if stats is None else '',
            'quantity_note': ('数量受日均成交量1%及已知库存限制；库存未知按1件。' if stats
                              else '成交历史未知，数量上限保守按1件；这不代表已验证市场流动性。'),
            'steam_url': 'https://steamcommunity.com/market/listings/' + str(opts['appid']) + '/' + quote(name, safe=''),
            'reasons': reasons}


class Cancelled(Exception):
    pass


class RecommendationService:
    def __init__(self, directory, steam_search, steam_get, buff_access=None, cancellable_steam=False):
        self.store = Store(directory)
        self.buff_access = buff_access if buff_access is not None else BuffAccess(directory)
        self.steam_search, self.steam_get = steam_search, steam_get
        self.cancellable_steam = cancellable_steam
        self.lock = threading.RLock()
        self.job = None
        self.cancel = threading.Event()
        self.last_request = 0

    def pause(self):
        delay = max(0, 2 - (time.monotonic() - self.last_request))
        if self.cancel.wait(delay):
            raise Cancelled()
        self.last_request = time.monotonic()

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    def get_steam(self, url, **kwargs):
        self.check_cancel()
        if self.cancellable_steam:
            kwargs['cancel'] = self.cancel
        response = self.steam_get(url, **kwargs)
        self.check_cancel()
        return response

    def request_stop(self, job_id=None):
        with self.lock:
            if not self.job or self.job['state'] not in ('running', 'stopping'):
                return {'state': self.job['state'] if self.job else 'idle'}
            if job_id and self.job['id'] != job_id:
                raise ValueError('扫描任务已变化，请刷新页面后再停止')
            self.cancel.set()
            self.job.update(state='stopping', message='正在停止；不再发起新请求，等待已发送的请求收尾')
            self.job['revision'] = self.job.get('revision', 0) + 1
            return {'id': self.job['id'], 'state': 'stopping', 'message': self.job['message']}

    def status(self, appid):
        with self.lock:
            if self.job and self.job['options']['appid'] == appid:
                return dict(self.job)
        saved = self.store.get('report:' + str(appid))
        if saved:
            report = saved['value']
            report['persisted'] = True
            if report.get('state') in ('running', 'stopping'):
                report.update(state='interrupted', message='上次扫描因程序退出而中断，请重新扫描')
            return report
        return {'state': 'idle', 'results': [], 'excluded': [], 'sources': [], 'completed': 0, 'total': 0}

    def start(self, opts):
        with self.lock:
            if self.job and self.job['state'] in ('running', 'stopping'):
                return self.job['id'], False
            self.cancel.clear()
            self.history_session_error = None
            opts = dict(opts, fresh_quotes=True, scan_started_at=time.time())
            self.job = {'id': uuid.uuid4().hex, 'state': 'running', 'options': opts,
                        'pricing_basis': 'current', 'filter_version': 4, 'discount_unit': 'ratio',
                        'revision': 0, 'results_revision': 0,
                        'started_at': opts['scan_started_at'], 'results': [], 'excluded': [], 'sources': [],
                        'completed': 0, 'total': 0, 'discovered': 0, 'message': '正在收集平台报价'}
            worker = threading.Thread(target=self.run, args=(opts,), daemon=True)
            worker.start()
            return self.job['id'], True

    def update(self, **values):
        with self.lock:
            if self.cancel.is_set():
                if values.get('state') in ('complete', 'failed'):
                    values.update(state='cancelled', message='已停止扫描，保留已完成结果')
                elif self.job['state'] == 'stopping' and 'state' not in values:
                    values.pop('message', None)
            if 'results' in values and values['results'] != self.job.get('results'):
                self.job['results_revision'] = self.job.get('results_revision', 0) + 1
            self.job.update(values)
            self.job['revision'] = self.job.get('revision', 0) + 1

    def persist(self):
        with self.lock:
            snapshot = dict(self.job)
        self.store.put('report:' + str(snapshot['options']['appid']), snapshot)

    def publish_results(self, ranked, excluded, opts, completed):
        mode = opts.get('rank_mode', 'discount')
        if mode == 'discount':
            ranked.sort(key=lambda row: (row['current_discount'], -row['score'], row['market_hash_name']))
        elif mode == 'profit':
            ranked.sort(key=lambda row: (-row['current_cash_profit'], -row['score'], row['market_hash_name']))
        else:
            ranked.sort(key=lambda row: (-row['score'], row['current_discount'], row['market_hash_name']))
        self.update(results=ranked[:10], excluded=list(excluded), completed=completed, updated_at=time.time())

    def history(self, name, appid, wallet_currency, allow_network=True):
        key = 'history:' + str(appid) + ':' + name
        cached = self.store.get(key)
        now = time.time()
        # Completed daily candles cannot become intraday quotes. Reuse only today's fetch.
        if cached and int(cached['ts'] // DAY) == int(now // DAY) and cached['value'].get('points'):
            return dict(cached['value'], fetched_at=cached['ts'], refresh_state='cached',
                        refresh_note='当日已获取的成交历史；曲线仅统计已结束的UTC日，不冒充当前卖价')
        imported = self.store.get('import_history:' + str(appid) + ':' + name)
        def fallback(reason):
            if cached and cached['value'].get('points'):
                return dict(cached['value'], fetched_at=cached['ts'], refresh_state='stale',
                            refresh_note=reason + '；仅展示旧曲线，不能确认当前趋势')
            if imported:
                return dict(imported['value'], fetched_at=imported['ts'], refresh_state='import',
                            refresh_note=reason + '；使用用户导入的真实成交历史，保留原始成交日期')
            return {'currency': None, 'source': '历史暂不可用', 'points': [],
                    'refresh_state': 'unavailable', 'refresh_note': reason}
        if not allow_network:
            return fallback('未发起历史网络查询')
        if getattr(self, 'history_session_error', None):
            return fallback(self.history_session_error)
        if wallet_currency is not None and wallet_currency != 23:
            return fallback('已读取 Steam 钱包信息，但账号币种不是人民币；'
                            '最低价查询正常时仍可展示，曲线暂不用于人民币收益计算')
        cooldown = self.store.get('cooldown:SteamHistory')
        if cooldown:
            state = cooldown['value']
            until = number(state.get('until'), 0) if isinstance(state, dict) else number(state, 0)
            if until > time.time():
                reason = (state.get('reason') if isinstance(state, dict) else
                          '程序保留了旧版历史查询保护等待；原状态未记录具体原因，不能认定Steam正在限流')
                return fallback((reason or '历史查询暂缓重复请求') + '；约'
                                + str(max(1, math.ceil((until - time.time()) / 60)))
                                + '分钟后可重试，最低价接口状态独立')
        self.pause()
        try:
            response = self.get_steam('https://steamcommunity.com/market/pricehistory/',
                                      params={'appid': appid, 'market_hash_name': name},
                                      headers={'Referer': 'https://steamcommunity.com/market/listings/'
                                               + str(appid) + '/' + quote(name, safe='')}, timeout=(5, 15))
            data = read_response(response, 'Steam 成交历史').json()
            if (not isinstance(data, dict) or not data.get('success')
                    or not isinstance(data.get('prices'), list) or not data['prices']):
                raise ValueError('Steam 未返回当前商品的成交历史；不判定账号异常，也不冻结其他商品查询')
            currency_text = (str(data.get('price_prefix') or '') + ' '
                             + str(data.get('price_suffix') or '')).upper()
            reported_currency = str(data.get('currency') or data.get('currency_code') or '').strip().upper()
            confirmed_cny = (wallet_currency == 23 or reported_currency in ('23', 'CNY', 'RMB')
                             or any(marker in currency_text for marker in ('CNY', 'RMB', '人民币')))
            if any(symbol in currency_text for symbol in ('$', '£', '€', 'JPY', 'USD', 'EUR', 'GBP', '円')):
                raise ValueError('成交历史已返回，但价格标记不是人民币；不换算或误算压力收益')
            if reported_currency and reported_currency not in ('23', 'CNY', 'RMB'):
                raise ValueError('成交历史已返回，但币种与人民币报价不一致；最低价查询独立')
            if not confirmed_cny:
                raise ValueError('成交历史已返回，但无法确认人民币币种；这不代表未登录或账号被冻结。'
                                 '仅显示已确认的最低价，暂不计算压力收益')
            history = {'currency': 'CNY', 'source': 'Steam', 'points': [
                {'time': row[0], 'price': row[1], 'volume': row[2]}
                for row in data.get('prices', []) if isinstance(row, list) and len(row) >= 3]}
            history.update(fetched_at=time.time(), refresh_state='live',
                           refresh_note='本轮获取成交历史；曲线仅统计已结束的UTC日，不是未来价格预测')
            self.store.put(key, history)
            return history
        except SourceError as error:
            status = getattr(error, 'http_status', None)
            if error.source == 'SteamSession' or status == 401:
                self.history_session_error = str(error)
            elif status == 429:
                self.store.put('cooldown:SteamHistory', {
                    'until': time.time() + (error.retry_after or 1800), 'kind': 'rate_limit',
                    'reason': 'Steam 成交历史实际返回HTTP 429；仅该历史接口冷却，不代表账号被冻结'})
            elif status is not None:
                self.store.put('cooldown:SteamHistory', {
                    'until': time.time() + (error.retry_after or 300), 'kind': 'http_error',
                    'reason': '成交历史返回HTTP ' + str(status) + '，程序暂缓重复读取；不是已确认的限流或账号冻结'})
            return fallback(str(error))
        except RequestException:
            self.check_cancel()
            self.store.put('cooldown:SteamHistory', {
                'until': time.time() + 300, 'kind': 'network',
                'reason': '成交历史网络请求失败，程序等待5分钟；不是Steam限流或账号冻结'})
            return fallback('成交历史网络请求失败，已暂缓重试；最低价查询状态独立')
        except Exception as error:
            self.check_cancel()
            # Missing history, JSON/field parsing and currency ambiguity are per-item errors.
            return fallback(str(error) if isinstance(error, ValueError) else
                            '当前商品的历史解析未完成；不设置全局冷却，最低价和其他商品查询继续')

    def run(self, opts):
        buff_batch, adapters = None, None
        candidates, ranked, excluded = [], [], []
        try:
            self.check_cancel()
            ready = getattr(self.steam_search, 'check_ready', None)
            if callable(ready):
                ready()
            buff_batch = self.buff_access.begin_batch()
            adapters = MarketSources(self.store, self.pause, buff_access=self.buff_access,
                                     buff_batch=buff_batch, cancel=self.cancel)
            quotes, states = [], []
            for platform in ('IGXE', 'BUFF'):
                self.check_cancel()
                self.update(message=('正在刷新 BUFF 本轮报价；仍遵守30秒间隔及请求额度，不回退旧报价'
                                     if platform == 'BUFF' else '正在重新获取 IGXE 在售报价'))
                try:
                    rows, message = adapters.collect(platform, opts['appid'], pages=2, fresh=True)
                    self.check_cancel()
                    quotes.extend(rows)
                    states.append({'platform': platform, 'ok': True, 'count': len(rows), 'message': message})
                except SourceError as error:
                    self.check_cancel()
                    states.append({'platform': platform, 'ok': False, 'count': 0, 'message': str(error)})
                self.update(sources=list(states))
            adapters.session.close()
            self.check_cancel()
            imported = self.store.get('import_quotes:' + str(opts['appid']))
            if imported:
                rows = imported['value']
                states.append({'platform': '导入报价', 'ok': False, 'count': len(rows),
                               'message': '手动扫描仅使用本轮网络报价；导入报价不冒充实时数据，导入历史仍可辅助分析'})
            by_name = {}
            now = time.time()
            for row in quotes:
                if (int(row['appid']) == opts['appid'] and 0 <= now - row['observed_at'] <= 1800
                        and opts['min_price'] <= row['buy_price'] <= min(opts['max_price'], opts['budget'])):
                    by_name.setdefault(row['market_hash_name'], []).append(row)
            # Keep the suppliers' catalogue order rather than selecting only expensive or cheap items.
            candidates = list(by_name)[:opts['max_candidates']]
            self.update(total=len(candidates), discovered=len(by_name), sources=states)
            wallet_currency = None
            need_history = True
            if candidates and need_history:
                try:
                    self.pause()
                    response = self.get_steam('https://steamcommunity.com/market/', timeout=(5, 12))
                    wallet_currency = verified_wallet_currency(read_response(response, 'Steam 钱包币种检查').text)
                except Exception as error:
                    self.check_cancel()
                    if isinstance(error, Cancelled):
                        raise
                    if isinstance(error, SourceError) and error.source == 'SteamSession':
                        self.history_session_error = str(error)
            ranked, excluded = [], []
            for index, name in enumerate(candidates):
                if self.cancel.is_set():
                    raise Cancelled()
                self.update(message='分析 ' + str(index + 1) + '/' + str(len(candidates)) + '：' + name)
                try:
                    self.check_cancel()
                    if self.cancellable_steam:
                        aliases = [row.get('name_zh') for row in by_name[name] if row.get('name_zh')]
                        steam = self.steam_search(name, opts['appid'], cancel=self.cancel,
                                                  aliases=aliases, request_pause=self.pause,
                                                  fresh_since=opts['scan_started_at'])
                    else:
                        self.pause()
                        steam = self.steam_search(name, opts['appid'])
                    self.check_cancel()
                    # Publish the price before waiting for history; explicit history filters still wait.
                    provisional = not opts.get('advanced_filters') and opts.get('stress_target_discount') is None
                    if provisional:
                        pending = {'points': [], 'source': '正在查询', 'refresh_state': 'pending',
                                   'refresh_note': '本轮报价已更新，曲线分析中'}
                        ranked.append(evaluate(name, by_name[name], steam, pending, opts))
                        self.publish_results(ranked, excluded, opts, index)
                    self.update(message='本轮报价已获取，正在分析成交曲线：' + name)
                    history = self.history(name, opts['appid'], wallet_currency, allow_network=need_history)
                    self.check_cancel()
                    ranked[:] = [row for row in ranked if row['market_hash_name'] != name]
                    ranked.append(evaluate(name, by_name[name], steam, history, opts))
                except Cancelled:
                    raise
                except Exception as error:
                    self.check_cancel()
                    if (isinstance(error, SourceError) and error.source == 'SteamSearch'
                            and error.retry_after > 0):
                        raise
                    ranked[:] = [row for row in ranked if row['market_hash_name'] != name]
                    reason = str(error) if isinstance(error, (ValueError, SourceError)) else '数据源暂不可用，稍后重试'
                    excluded.append({'market_hash_name': name, 'reason': reason,
                                     'steam_url': 'https://steamcommunity.com/market/listings/'
                                     + str(opts['appid']) + '/' + quote(name, safe='')})
                self.publish_results(ranked, excluded, opts, index + 1)
                self.persist()
            self.check_cancel()
            self.update(state='complete', message='扫描完成，符合条件 ' + str(len(ranked)) + ' 件；展示前10',
                        qualified=len(ranked), finished_at=time.time())
        except Cancelled:
            self.update(state='cancelled', message='已停止扫描，保留已完成的分析', finished_at=time.time())
        except SourceError as error:
            if error.source == 'SteamSearch' and error.retry_after > 0:
                completed = int(self.job.get('completed') or 0)
                pending = [{
                    'market_hash_name': name,
                    'reason': '等待重新查询：本轮最低价尚未获取，未判定为不符合筛选条件',
                    'steam_url': 'https://steamcommunity.com/market/listings/'
                                 + str(opts['appid']) + '/' + quote(name, safe=''),
                } for name in candidates[completed:]]
                self.update(
                    state='cooldown', pending=pending, qualified=len(ranked),
                    retry_at=error.details.get('retry_at') or time.time() + error.retry_after,
                    steam_diagnostic=error.details,
                    message=str(error) + '。已暂停整批 Steam 查询，保留已完成结果；'
                            + ('其余商品等待重新查询。' if candidates else '未开始访问购入平台，不消耗本轮采集额度。')
                            + '冷却结束后请手动重新扫描，不会自动重试。',
                    finished_at=time.time())
            else:
                self.update(state='failed', message='扫描未完成：' + str(error), finished_at=time.time())
        except Exception:
            self.update(state='failed', message='扫描未完成，请检查平台状态后重试', finished_at=time.time())
        finally:
            # A stopped scan must not leave a card claiming analysis is still running.
            with self.lock:
                unfinished = any(row.get('analysis', {}).get('state') == 'pending'
                                 for row in self.job.get('results', []))
                completed_rows = [
                    dict(row, analysis=dict(row['analysis'], state='insufficient', label='数据不足',
                         reasons=['扫描已结束或停止，本商品的曲线分析未完成']),
                         history_refresh_state='unavailable', history_refresh_note='曲线分析未完成',
                         risk_notes=['本轮报价已获取，但曲线分析未完成，不能据此判断行情稳定'])
                    if row.get('analysis', {}).get('state') == 'pending' else row
                    for row in self.job.get('results', [])]
            if unfinished:
                self.update(results=completed_rows)
            if adapters is not None:
                adapters.session.close()
            if buff_batch is not None:
                try:
                    self.buff_access.finish_batch(buff_batch)
                except BuffAccessError:
                    pass
            self.persist()

    def import_data(self, payload):
        appid = int(number(payload.get('appid'), 0))
        if appid <= 0 or payload.get('currency') != 'CNY':
            raise ValueError('导入必须包含 appid 和 currency: CNY')
        rows = payload.get('quotes', [])
        histories = payload.get('histories', [])
        if not isinstance(rows, list) or not isinstance(histories, list) or len(rows) > 2000 or len(histories) > 100:
            raise ValueError('导入规模超过限制')
        valid, history_rows = [], []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('报价记录必须是对象')
            stamp = steam_timestamp(row.get('observed_at'))
            if stamp is None or stamp > time.time() + 60:
                raise ValueError('每条报价必须提供真实 observed_at 时间')
            platform = str(row.get('platform') or '').strip()[:40]
            if not platform:
                raise ValueError('报价缺少 platform')
            url = str(row.get('url') or '')
            if url and not url.startswith('https://'):
                raise ValueError('商品链接必须以 https:// 开头')
            parsed = quote_row(platform + '（导入）', appid, row.get('market_hash_name'), row.get('buy_price'), stamp,
                               name_zh=str(row.get('name_zh') or ''), available=number(row.get('available')),
                               url=url, mode='import')
            if not parsed:
                raise ValueError('报价缺少英文市场名或有效购入价')
            valid.append(parsed)
        for row in histories:
            if not isinstance(row, dict) or not name_key(row.get('market_hash_name')) or not isinstance(row.get('points'), list):
                raise ValueError('历史记录缺少英文市场名或 points')
            if len(row['points']) > 3000:
                raise ValueError('单商品历史超过3000条')
            # Validate history coverage at ranking time; sparse history remains explicitly ineligible.
            history_rows.append((name_key(row['market_hash_name']), {'currency': 'CNY', 'source': '用户导入', 'points': row['points']}))
        if valid:
            self.store.put('import_quotes:' + str(appid), valid)
        for name, history in history_rows:
            self.store.put('import_history:' + str(appid) + ':' + name, history)
        return {'quotes': len(valid), 'histories': len(history_rows)}


def register_recommendations(app, directory, here, steam_search, steam_get, buff_access=None, cancellable_steam=False):
    service = RecommendationService(directory, steam_search, steam_get, buff_access, cancellable_steam)
    app.extensions['market_recommendations'] = service
    bp = Blueprint('recommendations', __name__)

    @bp.after_request
    def private_responses(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    def settings_origin_allowed():
        origin = request.headers.get('Origin')
        return request.is_json and (not origin or urlsplit(origin).netloc == request.host)

    @bp.errorhandler(BuffAccessError)
    def buff_access_error(error):
        return jsonify(error=str(error)), 409

    @bp.get('/recommendations')
    def page():
        response = send_from_directory(here, 'recommendations.html')
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.get('/api/recommendations')
    def status():
        try:
            appid = int(request.args.get('appid', 730))
        except ValueError:
            return jsonify(error='游戏编号无效'), 400
        result = service.status(appid)
        revision = str(appid) + ':' + str(result.get('id', 'idle')) + ':' + str(
            result.get('revision', result.get('updated_at', result.get('finished_at', 0))))
        if request.args.get('after_revision') == revision:
            result = {'unchanged': True, 'state': result['state']}
        result['revision_token'] = revision
        result['buff_access'] = service.buff_access.status()
        result['has_buff_token'] = result['buff_access']['has_token']
        result['defaults'] = DEFAULTS
        return jsonify(result)

    @bp.post('/api/recommendations/scan')
    def scan():
        try:
            opts = options(request.get_json(silent=True) or {})
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except TypeError:
            return jsonify(error='筛选参数无效，请检查预算、价格和折扣范围'), 400
        job_id, started = service.start(opts)
        return jsonify(id=job_id, started=started), 202 if started else 409

    @bp.post('/api/recommendations/cancel')
    def cancel():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error='停止扫描参数无效'), 400
        try:
            return jsonify(ok=True, **service.request_stop(body.get('job_id')))
        except ValueError as error:
            return jsonify(error=str(error)), 409

    @bp.put('/api/recommendations/credentials')
    def credentials():
        if not settings_origin_allowed():
            return jsonify(error='请从本程序页面提交 JSON 设置'), 403
        if request.content_length is None or request.content_length > 32768:
            return jsonify(error='BUFF 凭据内容过长'), 413
        try:
            result = service.buff_access.configure(request.get_json(silent=True))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(buff_access=result, has_buff_token=result['has_token'])

    @bp.get('/api/recommendations/buff')
    def buff_status():
        # Local counters only. This never verifies a Cookie against BUFF.
        return jsonify(service.buff_access.status())

    @bp.post('/api/recommendations/buff/resume')
    def buff_resume():
        if not settings_origin_allowed():
            return jsonify(error='请从本程序页面手动恢复'), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get('confirm') is not True:
            return jsonify(error='需要明确确认已在官网处理登录或验证问题'), 400
        return jsonify(service.buff_access.resume())

    @bp.post('/api/recommendations/import')
    def import_data():
        if request.content_length is None or request.content_length > 2 * 1024 * 1024:
            return jsonify(error='导入文件不得超过2MB'), 413
        try:
            return jsonify(service.import_data(request.get_json()))
        except (ValueError, TypeError, KeyError, AttributeError):
            return jsonify(error='导入格式无效，请按模板提供人民币报价、英文市场名和原始时间'), 400

    @bp.get('/api/recommendations/template')
    def template():
        response = jsonify({'appid': 730, 'currency': 'CNY', 'quotes': [
            {'platform': '其他平台', 'market_hash_name': 'Revolution Case', 'buy_price': None,
             'observed_at': '填写实际报价的ISO时间，如2026-09-15T10:00:00+08:00', 'url': ''}],
            'histories': [{'market_hash_name': 'Revolution Case', 'points': [
                {'time': '填写实际成交日期', 'price': None, 'volume': None}]}]})
        response.headers['Content-Disposition'] = 'attachment; filename=recommendation-import-template.json'
        return response

    app.register_blueprint(bp)
    return service
