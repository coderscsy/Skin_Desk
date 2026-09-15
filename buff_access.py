"""Shared, persistent, manual-only BUFF read access. No credential probing."""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

import requests


class BuffAccessError(Exception):
    pass


class BuffAccess:
    INTERVAL = 30
    CACHE_TTL = 1800
    HOUR_LIMIT = 6
    DAY_LIMIT = 24
    SCAN_LIMIT = 2
    MAX_RESPONSE = 16 * 1024 * 1024
    ENDPOINTS = {'/api/market/goods': 'cookie', '/api/market/items': 'token'}

    def __init__(self, directory):
        self.path = os.path.join(directory, 'recommendations.sqlite3')
        self.lock_path = self.path + '.buff.lock'
        self.network_lock = threading.Lock()
        self.setup_lock = threading.Lock()
        self.initialized = False

    @contextmanager
    def _db(self):
        conn = None
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            with self.setup_lock:
                if not self.initialized:
                    self._initialize(conn)
                    self.initialized = True
            conn.execute('PRAGMA secure_delete=ON')
            yield conn
        except (OSError, sqlite3.Error):
            raise BuffAccessError('BUFF 本地访问记录不可用，已停止请求以避免绕过限额') from None
        finally:
            if conn is not None:
                if conn.in_transaction:
                    conn.rollback()
                conn.close()

    def _initialize(self, conn):
        conn.executescript('''
                CREATE TABLE IF NOT EXISTS cache
                    (key TEXT PRIMARY KEY, value TEXT NOT NULL, ts REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS buff_control (
                    id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL DEFAULT 'cookie',
                    last_attempt REAL NOT NULL DEFAULT 0, last_finish REAL NOT NULL DEFAULT 0,
                    blocked_until REAL NOT NULL DEFAULT 0, manual_pause INTEGER NOT NULL DEFAULT 0,
                    pause_reason TEXT NOT NULL DEFAULT '');
                INSERT OR IGNORE INTO buff_control(id) VALUES (1);
                CREATE TABLE IF NOT EXISTS buff_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, attempted_at REAL NOT NULL, batch_id TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS buff_attempt_time ON buff_attempts(attempted_at);
                CREATE TABLE IF NOT EXISTS buff_batches (
                    id TEXT PRIMARY KEY, created_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0,
                    finished INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS buff_response_cache (
                    key TEXT PRIMARY KEY, payload TEXT NOT NULL, observed_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS buff_quote_cache (
                    appid INTEGER NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL,
                    observed_at REAL NOT NULL, PRIMARY KEY(appid, name));
            ''')
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _credential(conn, key):
        row = conn.execute('SELECT value FROM cache WHERE key=?', (key,)).fetchone()
        if not row:
            return ''
        try:
            value = json.loads(row['value'])
            return value if isinstance(value, str) else ''
        except ValueError:
            return ''

    def status(self):
        now = time.time()
        with self._db() as conn:
            state = dict(conn.execute('SELECT * FROM buff_control WHERE id=1').fetchone())
            attempts = [r['attempted_at'] for r in conn.execute(
                'SELECT attempted_at FROM buff_attempts WHERE attempted_at>? ORDER BY attempted_at',
                (now - 86400,))]
            hourly = [stamp for stamp in attempts if stamp > now - 3600]
            next_at = max(state['last_attempt'], state['last_finish']) + self.INTERVAL
            if len(hourly) >= self.HOUR_LIMIT:
                next_at = max(next_at, hourly[-self.HOUR_LIMIT] + 3600)
            if len(attempts) >= self.DAY_LIMIT:
                next_at = max(next_at, attempts[-self.DAY_LIMIT] + 86400)
            next_at = max(next_at, state['blocked_until'])
            success = conn.execute('SELECT MAX(observed_at) FROM buff_response_cache').fetchone()[0]
            has_cookie = bool(self._credential(conn, 'credential:buff_cookie'))
            has_token = bool(self._credential(conn, 'credential:buff'))
        paused = bool(state['manual_pause'] or state['blocked_until'] > now)
        return {'mode': state['mode'], 'has_cookie': has_cookie, 'has_token': has_token,
                'hourly_used': len(hourly), 'daily_used': len(attempts),
                'hour_limit': self.HOUR_LIMIT, 'day_limit': self.DAY_LIMIT,
                'scan_limit': self.SCAN_LIMIT, 'min_interval': self.INTERVAL,
                'cache_seconds': self.CACHE_TTL, 'needs_manual_resume': bool(state['manual_pause']),
                'paused': paused, 'paused_until': state['blocked_until'],
                'reason': state['pause_reason'] if paused else '',
                'next_allowed_at': max(now, next_at), 'last_request_at': state['last_attempt'],
                'last_success_at': success, 'server_time': now}

    @staticmethod
    def _cookie(value):
        if not isinstance(value, str):
            raise ValueError('Cookie 必须是字符串')
        value = value.strip()
        if value.lower().startswith('cookie:'):
            value = value[7:].strip()
        if len(value) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ValueError('Cookie 过长或含换行，请只填写请求头中的 Cookie 值')
        if value:
            names = set()
            for part in value.split(';'):
                if not part.strip():
                    continue
                name, sep, _ = part.strip().partition('=')
                if not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or name in names:
                    raise ValueError('Cookie 格式无效，请填写完整 Cookie 值而不是其他请求头')
                names.add(name)
            if not names:
                raise ValueError('Cookie 格式无效')
        return value

    def configure(self, body):
        allowed = {'buff_mode', 'buff_cookie', 'buff_token'}
        if not isinstance(body, dict) or not body or set(body) - allowed:
            raise ValueError('BUFF 设置参数无效')
        updates = {}
        if 'buff_cookie' in body:
            updates['credential:buff_cookie'] = self._cookie(body['buff_cookie'])
        if 'buff_token' in body:
            token = body['buff_token']
            if not isinstance(token, str) or len(token) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in token):
                raise ValueError('Token 格式无效')
            updates['credential:buff'] = token.strip()
        mode = body.get('buff_mode')
        if mode is not None and mode not in ('cookie', 'token', 'off'):
            raise ValueError('BUFF 访问模式无效')
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for key, value in updates.items():
                conn.execute('INSERT OR REPLACE INTO cache(key,value,ts) VALUES (?,?,?)',
                             (key, json.dumps(value), time.time()))
            if mode is not None:
                conn.execute('UPDATE buff_control SET mode=? WHERE id=1', (mode,))
            conn.commit()
        # Credential changes intentionally do not reset attempts or pause state.
        return self.status()

    def block(self, reason, until=0, manual=True):
        with self._db() as conn:
            conn.execute('UPDATE buff_control SET blocked_until=MAX(blocked_until,?), '
                         'manual_pause=MAX(manual_pause,?), pause_reason=? WHERE id=1',
                         (until, int(manual), reason))

    def resume(self):
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            state = conn.execute('SELECT blocked_until FROM buff_control WHERE id=1').fetchone()
            if state['blocked_until'] > time.time():
                raise BuffAccessError('BUFF 冷却尚未结束，不能提前恢复；修改凭据也不会解除冷却')
            conn.execute("UPDATE buff_control SET manual_pause=0, pause_reason='' WHERE id=1")
            conn.commit()
        return self.status()

    def begin_batch(self):
        batch = uuid.uuid4().hex
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM buff_batches WHERE created_at<?', (time.time() - 86400,))
            conn.execute('INSERT INTO buff_batches(id,created_at) VALUES (?,?)', (batch, time.time()))
            conn.commit()
        return batch

    def finish_batch(self, batch):
        with self._db() as conn:
            conn.execute('UPDATE buff_batches SET finished=1 WHERE id=?', (batch,))

    @contextmanager
    def _network_slot(self):
        if not self.network_lock.acquire(blocking=False):
            raise BuffAccessError('另一条 BUFF 请求正在执行，本次没有追加网络请求')
        handle = None
        locked = False
        try:
            handle = os.fdopen(os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600), 'r+b')
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                raise BuffAccessError('其他进程正在使用 BUFF，共享数据目录内不并发请求') from None
            yield
        except OSError:
            raise BuffAccessError('无法取得 BUFF 访问锁，已停止请求') from None
        finally:
            if handle is not None:
                try:
                    if locked:
                        handle.seek(0)
                        if os.name == 'nt':
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()
            self.network_lock.release()

    def _cached(self, key):
        with self._db() as conn:
            row = conn.execute('SELECT payload, observed_at FROM buff_response_cache WHERE key=?', (key,)).fetchone()
            if row and 0 <= time.time() - row['observed_at'] < self.CACHE_TTL:
                try:
                    return json.loads(row['payload']), row['observed_at'], True
                except ValueError:
                    return None
        return None

    @staticmethod
    def _cancelled(cancel):
        if cancel is not None and cancel.is_set():
            raise BuffAccessError('扫描已取消，未继续访问 BUFF')

    def _reserve(self, batch, mode, cancel):
        while True:
            self._cancelled(cancel)
            now = time.time()
            with self._db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                state = conn.execute('SELECT * FROM buff_control WHERE id=1').fetchone()
                if state['mode'] != mode or mode == 'off':
                    raise BuffAccessError('BUFF 访问模式已变更或停用，请在下次手动扫描时使用新设置')
                if state['manual_pause'] or state['blocked_until'] > now:
                    raise BuffAccessError(state['pause_reason'] + '；请查看 BUFF 访问保护状态')
                row = conn.execute('SELECT used,finished FROM buff_batches WHERE id=?', (batch,)).fetchone()
                if not row or row['finished']:
                    raise BuffAccessError('BUFF 只允许手动推荐扫描发起请求，其他入口仅读缓存')
                if row['used'] >= self.SCAN_LIMIT:
                    raise BuffAccessError('本次扫描的 BUFF 两次请求额度已用完')
                hourly, daily = conn.execute(
                    'SELECT COALESCE(SUM(attempted_at>?),0), COUNT(*) FROM buff_attempts WHERE attempted_at>?',
                    (now - 3600, now - 86400)).fetchone()
                if hourly >= self.HOUR_LIMIT or daily >= self.DAY_LIMIT:
                    raise BuffAccessError('BUFF 已达每小时6次或滚动24小时24次上限，不会继续请求')
                secret = self._credential(conn, 'credential:buff_cookie' if mode == 'cookie' else 'credential:buff')
                if not secret:
                    raise BuffAccessError('请先配置 BUFF Cookie' if mode == 'cookie' else '请先配置 BUFF 官方 Token')
                delay = max(state['last_attempt'], state['last_finish']) + self.INTERVAL - now
                if delay <= 0:
                    conn.execute('INSERT INTO buff_attempts(attempted_at,batch_id) VALUES (?,?)', (now, batch))
                    conn.execute('UPDATE buff_batches SET used=used+1 WHERE id=?', (batch,))
                    conn.execute('UPDATE buff_control SET last_attempt=? WHERE id=1', (now,))
                    conn.execute('DELETE FROM buff_attempts WHERE attempted_at<?', (now - 30 * 86400,))
                    conn.commit()
                    return secret
                conn.commit()
            # Cancellation and settings changes are checked without new HTTP requests.
            if cancel is not None:
                if cancel.wait(min(delay, 0.5)):
                    raise BuffAccessError('扫描已取消，未继续访问 BUFF')
            else:
                time.sleep(min(delay, 0.5))

    @staticmethod
    def _retry_deadline(value):
        now = time.time()
        try:
            delay = float(value)
            if not 0 <= delay < float('inf'):
                raise ValueError()
            return max(now + 86400, now + delay)
        except (ValueError, TypeError, OverflowError):
            try:
                return max(now + 86400, parsedate_to_datetime(value).timestamp())
            except (ValueError, TypeError, OverflowError, AttributeError):
                return now + 86400

    def fetch_json(self, endpoint, params, batch=None, cancel=None, fresh=False):
        self._cancelled(cancel)
        mode = self.ENDPOINTS.get(endpoint)
        if mode is None:
            raise BuffAccessError('BUFF 访问只允许已适配的两个只读报价接口')
        if self.status()['mode'] != mode:
            raise BuffAccessError('BUFF 访问模式不匹配；不会自动切换 Cookie、Token 或匿名接口')
        key = hashlib.sha256((mode + ':' + endpoint + '?' + urlencode(sorted(params.items()))).encode('utf-8')).hexdigest()
        cached = None if fresh else self._cached(key)
        if cached:
            return cached
        with self._network_slot():
            cached = None if fresh else self._cached(key)
            if cached:
                return cached
            secret = self._reserve(batch, mode, cancel)
            headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
                       'Accept-Language': 'zh-CN,zh;q=0.9', 'Referer': 'https://buff.163.com/market/'}
            if fresh:
                headers['Cache-Control'] = 'no-cache'
            headers['Cookie' if mode == 'cookie' else 'Authorization'] = secret if mode == 'cookie' else 'Bearer ' + secret
            try:
                self._cancelled(cancel)
                with requests.Session() as session:
                    # Never reuse Steam cookies, netrc credentials or retry-capable sessions.
                    session.trust_env = False
                    session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
                    with session.get('https://buff.163.com' + endpoint, params=params, headers=headers,
                                     timeout=(4, 8), verify=True, allow_redirects=False, stream=True) as response:
                        code = response.status_code
                        if code == 429:
                            reason = 'BUFF 返回429，至少暂停24小时，冷却结束后需手动恢复'
                            self.block(reason, self._retry_deadline(response.headers.get('Retry-After')))
                            raise BuffAccessError(reason)
                        if code in (401, 403) or 300 <= code < 400:
                            reason = 'BUFF 登录失效、拒绝访问或发生跳转，已暂停；请在官网手动处理'
                            self.block(reason)
                            raise BuffAccessError(reason)
                        if code != 200:
                            reason = 'BUFF 返回 HTTP ' + str(code) + '，本次请求已计数且不会自动重试'
                            self.block(reason, time.time() + 300, manual=False)
                            raise BuffAccessError(reason)
                        chunks, size, start = [], 0, time.monotonic()
                        for chunk in response.iter_content(65536):
                            self._cancelled(cancel)
                            size += len(chunk)
                            if size > self.MAX_RESPONSE or time.monotonic() - start > 30:
                                raise BuffAccessError('BUFF 响应过大或读取过久，本次已停止且不会重试')
                            chunks.append(chunk)
                        try:
                            payload = json.loads(b''.join(chunks).decode('utf-8-sig'))
                        except (ValueError, UnicodeError):
                            reason = 'BUFF 未返回报价 JSON，可能需要登录或验证码，已暂停等待手动处理'
                            self.block(reason)
                            raise BuffAccessError(reason) from None
                        self._validate_payload(payload, mode, response.headers.get('Retry-After'))
                stamp = time.time()
                with self._db() as conn:
                    conn.execute('INSERT OR REPLACE INTO buff_response_cache VALUES (?,?,?)',
                                 (key, json.dumps(payload, ensure_ascii=False), stamp))
                return payload, stamp, False
            except requests.RequestException:
                reason = 'BUFF 网络请求失败，已计入额度；暂停5分钟，不自动重试'
                self.block(reason, time.time() + 300, manual=False)
                raise BuffAccessError(reason) from None
            finally:
                with self._db() as conn:
                    conn.execute('UPDATE buff_control SET last_finish=? WHERE id=1', (time.time(),))

    def _validate_payload(self, payload, mode, retry_after):
        if isinstance(payload, dict):
            marker = str(payload.get('code') or '') + ' ' + str(payload.get('error') or '') + ' ' + str(payload.get('msg') or payload.get('message') or '')
            marker = marker.lower()
            if any(word in marker for word in ('429', 'too many', 'too_many', 'ratelimit', 'rate_limit', 'rate limit', '频繁', '限流')):
                reason = 'BUFF 报价响应提示限流，至少暂停24小时，冷却结束后需手动恢复'
                self.block(reason, self._retry_deadline(retry_after))
                raise BuffAccessError(reason)
            if mode == 'token' and isinstance(payload.get('info'), list):
                return
            data = payload.get('data')
            if mode == 'cookie' and payload.get('code') == 'OK' and isinstance(data, dict) and isinstance(data.get('items'), list):
                return
        reason = 'BUFF 返回登录、验证或无法识别的报价内容，已暂停，不尝试其他接口绕过'
        self.block(reason)
        raise BuffAccessError(reason)

    def remember_quotes(self, rows):
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for row in rows:
                conn.execute('INSERT OR REPLACE INTO buff_quote_cache VALUES (?,?,?,?)',
                             (row['appid'], row['market_hash_name'], json.dumps(row, ensure_ascii=False), row['observed_at']))
            conn.commit()

    def cached_quote(self, name, appid):
        with self._db() as conn:
            mode = conn.execute('SELECT mode FROM buff_control WHERE id=1').fetchone()[0]
            if mode == 'off':
                return None
            row = conn.execute('SELECT payload, observed_at FROM buff_quote_cache WHERE appid=? AND name=?',
                               (int(appid), name.strip())).fetchone()
            if row and 0 <= time.time() - row['observed_at'] < self.CACHE_TTL:
                try:
                    return json.loads(row['payload'])
                except ValueError:
                    return None
        return None
