"""Read-only market adapters. Never execute scripts returned by a marketplace."""
import html
import json
import math
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

from buff_access import BuffAccessError


class SourceError(Exception):
    def __init__(self, source, message, retry_after=0, http_status=None, details=None):
        super().__init__(message)
        self.source = source
        self.retry_after = retry_after
        self.http_status = http_status
        self.details = dict(details or {})


class SteamSearchGate:
    """One process-wide queue for search requests and their cache publication."""
    def __init__(self, minimum_interval=2.0, clock=None, wall_clock=None, sleep=None):
        self.lock = threading.RLock()
        self.minimum_interval = minimum_interval
        self.clock = clock or time.monotonic
        self.wall_clock = wall_clock or time.time
        self.sleep = sleep or time.sleep
        self.last_finished = None
        self.cooldown_until = 0
        self.incident = {}

    @contextmanager
    def serialized(self, cancel=None):
        if cancel is None:
            self.lock.acquire()
        else:
            while not cancel.is_set():
                if self.lock.acquire(timeout=0.1):
                    break
            else:
                raise InterruptedError('扫描已停止')
        try:
            if cancel is not None and cancel.is_set():
                raise InterruptedError('扫描已停止')
            yield
        finally:
            self.lock.release()

    def check(self, external_until=0):
        until = max(self.cooldown_until, external_until)
        remaining = until - self.wall_clock()
        if remaining <= 0:
            return
        details = dict(self.incident) if self.cooldown_until >= external_until else {}
        details['retry_at'] = until
        retry_after = math.ceil(remaining)
        if details.get('http_status') == 429:
            origin = str(details.get('appid')) + ' / ' + str(details.get('query'))
            basis = ('服务端 Retry-After' if details.get('wait_source') == 'Retry-After'
                     else '服务端未提供有效 Retry-After，程序保护等待')
            message = ('Steam 搜索实际返回 HTTP 429；首次触发：' + origin
                       + '；' + basis + '，剩余 ' + str(retry_after) + ' 秒')
        else:
            message = ('Steam 搜索处于先前请求留下的保护等待，原触发来源未记录；剩余 '
                       + str(retry_after) + ' 秒，未再次请求 Steam')
        raise SourceError('SteamSearch', message, retry_after,
                          details.get('http_status'), details)

    def before_request(self, cancel=None, external_until=0):
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError('扫描已停止')
            self.check(external_until)
            delay = (0 if self.last_finished is None else
                     self.last_finished + self.minimum_interval - self.clock())
            if delay <= 0:
                return
            if cancel is None:
                self.sleep(delay)
            elif cancel.wait(min(delay, 0.2)):
                raise InterruptedError('扫描已停止')

    def finished(self):
        self.last_finished = self.clock()

    def record_limit(self, response, appid, query, language, start):
        now = self.wall_clock()
        raw = response.headers.get('Retry-After')
        seconds, basis = None, 'fallback'
        if raw is not None:
            try:
                numeric = float(raw)
                if math.isfinite(numeric) and numeric >= 0:
                    seconds = max(1, math.ceil(numeric))
            except (ValueError, TypeError, OverflowError):
                pass
            if seconds is None:
                try:
                    seconds = max(1, math.ceil(parsedate_to_datetime(raw).timestamp() - now))
                except (ValueError, TypeError, OverflowError, AttributeError):
                    pass
            if seconds is not None:
                basis = 'Retry-After'
        seconds = 1800 if seconds is None else seconds
        self.cooldown_until = max(self.cooldown_until, now + seconds)
        self.incident = {
            'http_status': 429, 'endpoint': 'https://steamcommunity.com/market/search/render/',
            'appid': int(appid), 'query': str(query), 'language': language, 'start': int(start),
            'triggered_at': now, 'retry_at': self.cooldown_until, 'wait_source': basis,
        }
        # Public request identity only: never log headers, cookies or response bodies.
        print('[Steam 搜索限流] ' + json.dumps(self.incident, ensure_ascii=False))

    def succeeded(self):
        self.cooldown_until = 0
        self.incident = {}


def number(value, default=None):
    try:
        result = float(str(value).replace(',', ''))
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


def name_key(value):
    return html.unescape(str(value or '')).strip()


def retry_seconds(value):
    numeric = number(value)
    if numeric is not None:
        return max(60, min(86400, int(numeric)))
    try:
        return max(60, min(86400, int(parsedate_to_datetime(value).timestamp() - time.time())))
    except (ValueError, TypeError, OverflowError):
        return 1800


def read_response(response, source):
    if response.status_code == 429:
        raise SourceError(source, source + ' 限流，请稍后重试',
                          retry_seconds(response.headers.get('Retry-After')), http_status=429)
    if response.status_code == 401:
        raise SourceError(source, source + ' 返回 HTTP 401，需要有效登录会话', 1800, http_status=401)
    if response.status_code == 403:
        raise SourceError(source, source + ' 返回 HTTP 403，当前读取被拒绝；可能为权限或访问保护，不等于账号被冻结',
                          1800, http_status=403)
    if response.status_code != 200:
        raise SourceError(source, source + ' 返回 HTTP ' + str(response.status_code), 300,
                          http_status=response.status_code)
    if len(response.content) > 16 * 1024 * 1024:
        raise SourceError(source, source + ' 响应过大，已停止解析', 300)
    return response


def quote_row(platform, appid, name, price, stamp, **extra):
    price = number(price)
    name = name_key(name)
    if not name or price is None or price <= 0:
        return None
    return {'platform': platform, 'appid': int(appid), 'market_hash_name': name,
            'buy_price': price, 'currency': 'CNY', 'observed_at': stamp, **extra}


def parse_buff(payload, appid, now):
    """Official API /api/market/items; only base variants and on-sale prices."""
    rows = payload.get('info')
    if not isinstance(rows, list):
        raise SourceError('BUFF', 'BUFF 官方价格 API 未返回 info；请检查 Token 和接口权限', 300)
    result = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        prices = [number(s.get('min_price')) for s in item.get('sales', [])
                  if isinstance(s, dict) and not any(s.get(k) is not None
                  for k in ('tag_id', 'min_float', 'max_float'))]
        prices = [p for p in prices if p is not None and p > 0]
        if not prices:
            continue
        stamp = number(item.get('update_time'), number(payload.get('stat_time'), 0))
        row = quote_row('BUFF', appid, item.get('market_hash_name'), min(prices), stamp,
                        name_zh=item.get('name') or '', available=None, mode='official',
                        url='https://buff.163.com/goods/' + str(item.get('goods_id') or ''))
        if row:
            result.append(row)
    return result


def parse_buff_web(payload, appid, now):
    if payload.get('code') != 'OK':
        raise SourceError('BUFF', 'BUFF 网页报价需要有效 Cookie 或账号权限，请在官网手动处理')
    result = []
    for item in (payload.get('data') or {}).get('items', []):
        if not isinstance(item, dict):
            continue
        info = (item.get('goods_info') or {}).get('info') or {}
        name = item.get('market_hash_name') or info.get('market_hash_name')
        stock = number(item.get('sell_num'), 0)
        if stock <= 0:
            continue
        row = quote_row('BUFF', appid, name, item.get('sell_min_price'), now,
                        name_zh=item.get('name') or '', available=int(stock), mode='web',
                        url='https://buff.163.com/goods/' + str(item.get('id') or ''))
        if row:
            result.append(row)
    return result


def split_literals(text):
    """Split Nuxt serialization arguments without eval or a JS interpreter."""
    parts, start, depth, quoted, escaped = [], 0, 0, False, False
    for index, char in enumerate(text):
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{(':
            depth += 1
        elif char in ']})':
            depth -= 1
        elif char == ',' and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return parts


def literal(token, bindings):
    if token in bindings:
        return bindings[token]
    if token.startswith('"'):
        return json.loads(token)
    if token in ('true', 'false', 'null', '{}', '[]'):
        return json.loads(token)
    if re.fullmatch(r'-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', token):
        return number(token)
    raise ValueError('Unsupported serialized value')


def parse_igxe(page, appid, now):
    """Parse public SSR product records, not rental/AGS/pre-sale reference prices."""
    match = re.search(r'window\.__NUXT__=\(function\(([^)]*)\)\{(.*?)\}\((.*?)\)\);?\s*</script>',
                      page, re.S)
    if not match:
        raise SourceError('IGXE', 'IGXE 商品页未返回可识别的报价数据', 300)
    names = [s.strip() for s in match[1].split(',')]
    args = split_literals(match[3])
    if len(names) != len(args):
        raise SourceError('IGXE', 'IGXE 页面结构已变化，暂停使用该来源', 300)
    try:
        bindings = dict(zip(names, [literal(a, {}) for a in args]))
        result = []
        for body in re.findall(r'\{([^{}]*market_hash_name:[^{}]*)\}', match[2]):
            fields = {}
            for part in split_literals(body):
                key, sep, value = part.partition(':')
                if sep:
                    fields[key.strip()] = literal(value.strip(), bindings)
            if int(number(fields.get('app_id'), 0)) != int(appid):
                continue
            if number(fields.get('sale_count'), 0) <= 0:
                continue
            row = quote_row('IGXE', appid, fields.get('market_hash_name'), fields.get('min_price'), now,
                            name_zh=fields.get('name') or '', available=None, mode='public_page',
                            url='https://www.igxe.cn/product/' + str(appid) + '/' + str(int(fields['id'])))
            if row:
                result.append(row)
        return result
    except (ValueError, KeyError, TypeError):
        raise SourceError('IGXE', 'IGXE 商品字段无法可靠解析，未使用估算或租赁价格', 300) from None


class MarketSources:
    GAMES = {730: 'csgo', 570: 'dota2', 252490: 'rust', 440: 'tf2'}

    def __init__(self, store, pause, token='', buff_access=None, buff_batch=None, cancel=None):
        self.store, self.pause, self.token = store, pause, token
        self.buff_access, self.buff_batch, self.cancel = buff_access, buff_batch, cancel
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'Mozilla/5.0', 'Accept-Language': 'zh-CN,zh;q=0.9'})

    def check_cancel(self):
        if self.cancel is not None and self.cancel.is_set():
            raise InterruptedError('扫描已停止')

    def _collect_buff(self, appid, pages, fresh=False):
        if self.buff_access is None:
            raise SourceError('BUFF', 'BUFF 未接入统一访问保护，已禁止直接请求')
        rows, requests_used, cached_pages, warning = [], 0, 0, ''
        try:
            mode = self.buff_access.status()['mode']
            if mode == 'off':
                raise SourceError('BUFF', 'BUFF 已停用，不发起账号请求')
            official = mode == 'token'
            if official and appid != 730:
                raise SourceError('BUFF', 'BUFF 官方价格接口仅适配 CS2；其他游戏可选 Cookie 或导入报价')
            slug = self.GAMES.get(appid)
            if not official and not slug:
                raise SourceError('BUFF', 'BUFF 暂无该游戏网页适配，可导入报价')
            for page in range(1, (1 if official else min(max(1, int(pages)), 2)) + 1):
                try:
                    endpoint = '/api/market/items' if official else '/api/market/goods'
                    params = {'game': 'cs2', 'include_sticker': 0} if official else {
                        'game': slug, 'page_num': page, 'page_size': 20}
                    payload, stamp, cached = self.buff_access.fetch_json(
                        endpoint, params, batch=self.buff_batch, cancel=self.cancel, fresh=fresh)
                    batch = parse_buff(payload, appid, stamp) if official else parse_buff_web(payload, appid, stamp)
                    for row in batch:
                        row.update(retrieved_at=stamp, refresh_mode='cache' if cached else 'network')
                    requests_used += int(not cached)
                    cached_pages += int(cached)
                    self.buff_access.remember_quotes(batch)
                    existing = {row['market_hash_name'] for row in rows}
                    fresh = [row for row in batch if row['market_hash_name'] not in existing]
                    rows.extend(fresh)
                    if not fresh:
                        break
                except BuffAccessError as error:
                    if not rows:
                        raise
                    warning = '；部分结果：' + str(error)
                    break
            if not rows:
                raise SourceError('BUFF', 'BUFF 未返回可精确匹配的在售报价')
            label = '官方 Token 报价' if official else 'Cookie 网页在售报价'
            return rows, (label + '；新请求 ' + str(requests_used) + '/2，缓存 ' + str(cached_pages)
                          + ' 页（保留原始时间）' + warning)
        except BuffAccessError as error:
            raise SourceError('BUFF', str(error)) from None
        except (ValueError, TypeError, AttributeError, KeyError):
            reason = 'BUFF 报价字段无法可靠解析，已暂停等待手动处理'
            self.buff_access.block(reason)
            raise SourceError('BUFF', reason) from None

    def collect(self, platform, appid, pages=2, fresh=False):
        self.check_cancel()
        if platform == 'BUFF':
            return self._collect_buff(appid, pages, fresh=fresh)
        if platform != 'IGXE':
            raise SourceError(platform, '暂未适配该平台，请导入报价')
        key = 'quotes:' + platform + ':' + str(appid) + ':web'
        saved = self.store.get(key)
        now = time.time()
        if not fresh and saved and now - saved['ts'] < 600:
            return saved['value'], '使用 10 分钟内的已采集报价'
        cooldown = self.store.get('cooldown:' + platform)
        if cooldown and cooldown['value'] > now:
            raise SourceError(platform, platform + ' 冷却中，剩余 ' + str(int(cooldown['value'] - now)) + ' 秒')
        try:
            rows = []
            slug = self.GAMES.get(appid)
            if not slug:
                raise SourceError(platform, platform + ' 暂无该游戏直连适配，可导入该游戏报价')
            for page in range(1, pages + 1):
                self.pause()
                response = self.session.get('https://www.igxe.cn/market/' + slug,
                                            params={'page_no': page}, timeout=(4, 8),
                                            headers={'Cache-Control': 'no-cache'} if fresh else {})
                self.check_cancel()
                stamp = time.time()
                batch = parse_igxe(read_response(response, platform).content.decode('utf-8'), appid, stamp)
                for row in batch:
                    row.update(retrieved_at=stamp, refresh_mode='network')
                existing = {r['market_hash_name'] for r in rows}
                fresh = [r for r in batch if r['market_hash_name'] not in existing]
                rows.extend(fresh)
                if not fresh:
                    break
            if not rows:
                raise SourceError(platform, platform + ' 未返回可精确匹配的在售价格', 300)
            self.store.put(key, rows)
            return rows, '本轮重新获取公开在售报价；平台自身可能有延迟，扫描范围有限'
        except SourceError as error:
            if error.retry_after:
                self.store.put('cooldown:' + platform, time.time() + error.retry_after)
            raise
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            self.store.put('cooldown:' + platform, time.time() + 300)
            raise SourceError(platform, platform + ' 网络或响应格式异常，5 分钟后可重试', 300) from None


def steam_timestamp(value):
    numeric = number(value)
    if numeric is not None:
        return numeric / 1000 if numeric > 100000000000 else numeric
    text = str(value or '').strip()
    match = re.match(r'([A-Za-z]{3}) (\d{1,2}) (\d{4})(?: (\d{1,2}):(?:\d{2})?)?', text)
    if match:
        month = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split().index(match[1]) + 1
        return datetime(int(match[3]), month, int(match[2]), int(match[4] or 0), tzinfo=timezone.utc).timestamp()
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def verified_wallet_currency(page):
    normalized = html.unescape(page).replace('\\"', '"')
    values = set(re.findall(r'["\']wallet_currency["\']\s*:\s*["\']?(\d+)', normalized))
    return int(next(iter(values))) if len(values) == 1 else None
