"""Offline regression tests: extracted app functions, temporary data, blocked network."""
import ast
import html
import json
import re
import socket
import tempfile
import threading
import time
import types
import unicodedata
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

import requests
import market_sources
from market_sources import SourceError
from market_recommendations import RecommendationService, options


class Clock:
    def __init__(self):
        self.value = 1800000000.0
        self.sleeps = []

    def time(self):
        return self.value

    monotonic = time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


def response(status=200, headers=None, rows=None):
    return Mock(status_code=status, headers=headers or {}, content=b'{}',
                json=Mock(return_value={'success': True, 'total_count': len(rows or []),
                                        'results': rows or []}))


def row(name='Savage Jacket', currency='CNY', stock=12):
    return {'hash_name': name, 'asset_description': {'appid': 252490},
            'name': name, 'sell_price': 1000, 'sell_price_text': currency + ' 10.00',
            'sell_listings': stock}


class OfflineCase(unittest.TestCase):
    def setUp(self):
        for target in ('requests.sessions.Session.request', 'socket.socket.connect',
                       'socket.create_connection'):
            guard = patch(target, side_effect=AssertionError('Network is forbidden in offline tests'))
            guard.start()
            self.addCleanup(guard.stop)

    def gate(self, clock=None, interval=2):
        gate_type = getattr(market_sources, 'SteamSearchGate', None)
        self.assertIsNotNone(gate_type, 'shared Steam search gate is missing')
        if clock is None:
            return gate_type(minimum_interval=interval)
        return gate_type(minimum_interval=interval, clock=clock.monotonic,
                         wall_clock=clock.time, sleep=clock.sleep)

    def app_functions(self, gate, clock=None):
        functions = {'_positive_appid', '_market_name_key', 'recommendation_steam_lock',
                     'search_steam_market_candidates', '_search_steam_market_candidates',
                     'fetch_steam_price', 'recommendation_steam_search'}
        tree = ast.parse(Path(__file__).with_name('app.py').read_text(encoding='utf-8-sig'))
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in functions]
        session = Mock(cookies=[])
        ns = {'html': html, 're': re, 'quote': quote, 'unicodedata': unicodedata,
              'contextmanager': contextmanager, 'time': clock or time,
              'MARKET_SEARCH_GATE': gate, 'MARKET_SEARCH_CACHE': {},
              'MARKET_SEARCH_COOLDOWN_UNTIL': 0, 'STEAM_LOCK': threading.Lock(),
              'STEAM': types.SimpleNamespace(session=session), 'SESSION': session,
              'CONFIG': {'appid': 252490}, 'SourceError': SourceError,
              'friendly_steam_error': str, 'attach_buff_reference': lambda result, *args: result}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'app.py', 'exec'), ns)
        return ns, session


class GateTests(OfflineCase):
    def test_numeric_retry_after_preserves_first_trigger(self):
        clock = Clock()
        gate = self.gate(clock)
        gate.record_limit(response(429, {'Retry-After': '120', 'Set-Cookie': 'private-secret'}),
                          252490, 'Savage Jacket', 'schinese', 0)
        clock.sleep(29)
        with self.assertRaises(SourceError) as caught:
            gate.check()
        error = caught.exception
        self.assertEqual(error.http_status, 429)
        self.assertEqual(error.retry_after, 91)
        self.assertEqual(error.details['query'], 'Savage Jacket')
        self.assertEqual(error.details['appid'], 252490)
        self.assertEqual(error.details['wait_source'], 'Retry-After')
        self.assertNotIn('private-secret', json.dumps(error.details))

    def test_retry_after_date_and_long_wait_are_not_shortened(self):
        for seconds in (3600, 172800):
            clock = Clock()
            gate = self.gate(clock)
            value = (format_datetime(datetime.fromtimestamp(clock.time() + seconds, timezone.utc), usegmt=True)
                     if seconds == 3600 else str(seconds))
            gate.record_limit(response(429, {'Retry-After': value}), 252490, 'Item', 'english', 0)
            with self.assertRaises(SourceError) as caught:
                gate.check()
            self.assertEqual(caught.exception.retry_after, seconds)

    def test_missing_retry_after_is_explicit_fallback(self):
        clock = Clock()
        gate = self.gate(clock)
        gate.record_limit(response(429), 252490, 'Item', 'english', 0)
        with self.assertRaises(SourceError) as caught:
            gate.check()
        self.assertEqual(caught.exception.retry_after, 1800)
        self.assertEqual(caught.exception.details['wait_source'], 'fallback')

    def test_pacing_is_measured_from_previous_completion(self):
        clock = Clock()
        gate = self.gate(clock)
        gate.before_request()
        clock.sleep(4)
        gate.finished()
        clock.sleep(.3)
        gate.before_request()
        self.assertAlmostEqual(clock.time(), 1800000006)

    def test_cancelled_wait_sends_no_request(self):
        gate = self.gate()
        gate.finished()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            gate.before_request(cancel)

    def test_cooldown_expires_without_renewing_it_locally(self):
        clock = Clock()
        gate = self.gate(clock)
        gate.record_limit(response(429, {'Retry-After': '60'}), 252490, 'Item', 'english', 0)
        for _ in range(2):
            with self.assertRaises(SourceError):
                gate.check()
        clock.sleep(60)
        gate.check()
        gate.before_request()


class SearchTests(OfflineCase):
    def test_normal_search_reuses_cache_without_changing_observation(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.return_value = response(rows=[row()])
        first = ns['search_steam_market_candidates']('Savage Jacket', 252490)
        clock.sleep(10)
        second = ns['search_steam_market_candidates']('Savage Jacket', 252490)
        self.assertEqual(session.get.call_count, 1)
        self.assertTrue(second[3])
        self.assertEqual(first[0][0]['observed_at'], second[0][0]['observed_at'])

    def test_force_refresh_reuses_only_a_quote_observed_during_this_scan(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.return_value = response(rows=[row()])
        ns['search_steam_market_candidates']('Savage Jacket', 252490)
        clock.sleep(1)
        scan_start = clock.time()
        ns['search_steam_market_candidates']('Savage Jacket', 252490,
                                             force_refresh=True, fresh_since=scan_start)
        ns['search_steam_market_candidates']('Savage Jacket', 252490,
                                             force_refresh=True, fresh_since=scan_start)
        self.assertEqual(session.get.call_count, 2)

    def test_rate_limit_blocks_other_items_and_preserves_retry_after(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.return_value = response(429, {'Retry-After': '120'})
        result = ns['search_steam_market_candidates']('Savage Jacket', 252490)
        self.assertIn('429', result[2])
        with self.assertRaises(SourceError) as caught:
            ns['recommendation_steam_search']('Other Item', 730, fresh_since=clock.time())
        self.assertEqual(caught.exception.retry_after, 120)
        self.assertEqual(session.get.call_count, 1)
        self.assertEqual(caught.exception.details['query'], 'Savage Jacket')

    def test_http_500_does_not_become_rate_limit(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.side_effect = [response(500), response(rows=[row()])]
        first = ns['search_steam_market_candidates']('Savage Jacket', 252490)
        self.assertIn('500', first[2])
        second = ns['search_steam_market_candidates']('Savage Jacket', 252490)
        self.assertEqual(len(second[0]), 1)
        self.assertEqual(session.get.call_count, 2)

    def test_exact_foreign_quote_does_not_trigger_name_recovery(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.return_value = response(rows=[row(currency='JPY')])
        with self.assertRaises(ValueError):
            ns['recommendation_steam_search']('Savage Jacket', 252490, fresh_since=clock.time())
        self.assertEqual(session.get.call_count, 1)

    def test_exact_item_without_sellers_does_not_trigger_name_recovery(self):
        clock = Clock()
        ns, session = self.app_functions(self.gate(clock), clock)
        session.get.return_value = response(rows=[row(stock=0)])
        with self.assertRaises(ValueError):
            ns['recommendation_steam_search']('Savage Jacket', 252490, fresh_since=clock.time())
        self.assertEqual(session.get.call_count, 1)

    def test_queued_duplicate_search_is_deduplicated(self):
        ns, session = self.app_functions(self.gate(interval=0))
        entered, release, queued = threading.Event(), threading.Event(), threading.Event()
        def get(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return response(rows=[row()])
        session.get.side_effect = get
        def second():
            queued.set()
            return ns['search_steam_market_candidates']('Savage Jacket', 252490)
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(ns['search_steam_market_candidates'], 'Savage Jacket', 252490)
            self.assertTrue(entered.wait(2))
            two = pool.submit(second)
            self.assertTrue(queued.wait(2))
            release.set()
            self.assertEqual(len(one.result(timeout=2)[0]), 1)
            self.assertEqual(len(two.result(timeout=2)[0]), 1)
        self.assertEqual(session.get.call_count, 1)

    def test_queued_search_rechecks_cooldown_before_sending(self):
        ns, session = self.app_functions(self.gate(interval=0))
        entered, release, queued = threading.Event(), threading.Event(), threading.Event()
        def get(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return response(429, {'Retry-After': '120'})
        session.get.side_effect = get
        def second():
            queued.set()
            return ns['search_steam_market_candidates']('Other Item', 730)
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(ns['search_steam_market_candidates'], 'Savage Jacket', 252490)
            self.assertTrue(entered.wait(2))
            two = pool.submit(second)
            self.assertTrue(queued.wait(2))
            release.set()
            self.assertIn('429', one.result(timeout=2)[2])
            self.assertIn('429', two.result(timeout=2)[2])
        self.assertEqual(session.get.call_count, 1)


class BatchTests(OfflineCase):
    def make_service(self, search):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        buff = Mock(begin_batch=Mock(return_value='offline'))
        wallet = Mock(status_code=200, content=b'{}', text='{"wallet_currency":23}')
        service = RecommendationService(directory.name, search, Mock(return_value=wallet),
                                        buff_access=buff, cancellable_steam=True)
        opts = {**options({'discount_ratio': 1, 'advanced_filters': False}),
                'scan_started_at': time.time() - 1, 'fresh_quotes': True}
        service.job = {'id': 'offline', 'state': 'running', 'options': opts,
                       'results': [], 'excluded': [], 'sources': [], 'completed': 0, 'total': 0}
        service.pause = lambda: None
        service.history = lambda *args, **kwargs: {'points': [], 'source': 'offline', 'currency': 'CNY'}
        now = time.time()
        rows = [{'appid': 730, 'market_hash_name': name, 'platform': 'IGXE', 'buy_price': 1,
                 'currency': 'CNY', 'observed_at': now, 'retrieved_at': now,
                 'refresh_mode': 'network', 'available': 12}
                for name in ('First', 'Second', 'Third')]
        return service, opts, rows, buff

    def test_search_cooldown_stops_batch_and_retains_completed_results(self):
        limited = SourceError('SteamSearch', 'HTTP 429 test', retry_after=120, http_status=429)
        search = Mock(side_effect=[{'lowest': 10, 'currency': 'CNY', 'observed_at': time.time()}, limited])
        search.check_ready = None
        service, opts, rows, buff = self.make_service(search)
        with patch.object(market_sources.MarketSources, 'collect', side_effect=[(rows, 'offline'), ([], 'offline')]):
            service.run(opts)
        report = service.status(730)
        self.assertEqual(report['state'], 'cooldown')
        self.assertEqual(search.call_count, 2)
        self.assertEqual(report['completed'], 1)
        self.assertEqual([r['market_hash_name'] for r in report['results']], ['First'])
        self.assertEqual([r['market_hash_name'] for r in report['pending']], ['Second', 'Third'])
        self.assertEqual(report['excluded'], [])
        self.assertGreater(report['retry_at'], time.time())
        buff.finish_batch.assert_called_once_with('offline')

    def test_preflight_cooldown_does_not_spend_platform_quota(self):
        search = Mock()
        search.check_ready = Mock(side_effect=SourceError('SteamSearch', 'HTTP 429 test', 120, 429))
        service, opts, rows, buff = self.make_service(search)
        with patch.object(market_sources.MarketSources, 'collect') as collect:
            service.run(opts)
        self.assertEqual(service.status(730)['state'], 'cooldown')
        collect.assert_not_called()
        buff.begin_batch.assert_not_called()
        buff.finish_batch.assert_not_called()
        service.steam_get.assert_not_called()
        search.assert_not_called()


if __name__ == '__main__':
    unittest.main()
