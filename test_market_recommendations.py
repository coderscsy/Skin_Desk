"""Deterministic tests: no platform requests and no real account data."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from flask import Flask

from market_recommendations import (DAY, DEFAULTS, RecommendationService, Store, evaluate,
                                    history_metrics, net_cents, options, register_recommendations)
from market_sources import (MarketSources, SourceError, parse_buff, parse_buff_web,
                            parse_igxe, steam_timestamp, verified_wallet_currency)


NOW = datetime(2026, 9, 15, 12, tzinfo=timezone.utc).timestamp()


def history(price=10, volume=400, count=30):
    return {'currency': 'CNY', 'source': 'Steam', 'points': [
        {'time': NOW - day * DAY, 'price': price, 'volume': volume}
        for day in range(count, 0, -1)]}


def buy(platform='BUFF', price=5.5):
    return {'appid': 730, 'market_hash_name': 'Revolution Case', 'platform': platform,
            'buy_price': price, 'currency': 'CNY', 'observed_at': NOW - 10,
            'available': 100, 'url': 'https://buff.163.com/goods/1'}


def steam():
    return {'currency': 'CNY', 'lowest': 10, 'observed_at': NOW - 5}


class RankingTests(unittest.TestCase):
    def test_discount_uses_net_wallet_not_gross_price(self):
        row = evaluate('Revolution Case', [buy()], steam(), history(), DEFAULTS, NOW)
        self.assertAlmostEqual(row['discount'], 5.5 / row['conservative_net'] * 100, places=2)
        self.assertLess(row['conservative_net'], row['steam_net'])
        self.assertNotEqual(row['wallet_profit'], row['cash_profit'])
        self.assertAlmostEqual(row['cash_profit'], row['conservative_net'] * .75 - 5.5, places=2)
        self.assertEqual(row['suggested_qty'], 4)

    def test_comparison_picks_lowest_available_exact_quote(self):
        stale = {**buy('stale', 1), 'observed_at': NOW - 4000}
        sold = {**buy('sold', .5), 'available': 0}
        row = evaluate('Revolution Case', [buy(), buy('IGXE', 5), stale, sold], steam(), history(), DEFAULTS, NOW)
        self.assertEqual(row['platform'], 'IGXE')
        self.assertEqual(len(row['quotes']), 2)

    def test_no_history_never_becomes_stable(self):
        with self.assertRaisesRegex(ValueError, '历史不足'):
            evaluate('Revolution Case', [buy()], steam(), history(count=4), DEFAULTS, NOW)

    def test_inactive_trade_days_are_not_filled_with_fake_volume(self):
        sparse = history(volume=0)
        with self.assertRaises(ValueError):
            history_metrics(sparse['points'], 7, NOW)
        with self.assertRaisesRegex(ValueError, '成交量不足'):
            evaluate('Revolution Case', [buy()], steam(), history(volume=1), DEFAULTS, NOW)

    def test_foreign_currency_and_stale_steam_quote_rejected(self):
        with self.assertRaisesRegex(ValueError, '币种'):
            evaluate('Revolution Case', [buy()], steam(), {**history(), 'currency': 'JPY'}, DEFAULTS, NOW)
        with self.assertRaisesRegex(ValueError, '超过30分钟'):
            evaluate('Revolution Case', [buy()], {**steam(), 'observed_at': NOW - 3600}, history(), DEFAULTS, NOW)

    def test_spike_rejected_even_when_profit_looks_high(self):
        with self.assertRaisesRegex(ValueError, '偏离'):
            evaluate('Revolution Case', [buy()], {**steam(), 'lowest': 50}, history(), DEFAULTS, NOW)

    def test_drawdown_is_not_hidden_by_recent_recovery(self):
        points = history()['points']
        points[12]['price'] = 5
        with self.assertRaisesRegex(ValueError, '波动|回撤'):
            evaluate('Revolution Case', [buy()], steam(), {'currency': 'CNY', 'points': points}, DEFAULTS, NOW)

    def test_history_aggregates_volume_weighted_median(self):
        points = history()['points']
        points.append({'time': points[-1]['time'] + 3600, 'price': 1000, 'volume': 1})
        result = history_metrics(points, 7, NOW)
        self.assertEqual(result['median7'], 10)
        self.assertGreater(result['avg_daily_volume'], 400)

    def test_explicit_hold_period_changes_coverage_requirement(self):
        with self.assertRaisesRegex(ValueError, '29天'):
            history_metrics(history(count=25)['points'], 14, NOW)
        self.assertGreater(history_metrics(history()['points'], 14, NOW)['holding_samples'], 5)

    def test_cents_inverse_obeys_minimum_fees(self):
        self.assertEqual(net_cents(238), 208)
        self.assertEqual(net_cents(3), 1)
        self.assertEqual(net_cents(1), 0)
        self.assertEqual(net_cents(100, 0), 100)
        for rate in (5, 10, 15, 20):
            for gross in (3, 20, 100, 238, 10000):
                def total(n):
                    return n + max(1, int(n * .05)) + (max(1, int(n * (rate - 5) / 100)) if rate > 5 else 0)
                net = net_cents(gross, rate)
                self.assertLessEqual(total(net), gross)
                self.assertGreater(total(net + 1), gross)

    def test_non_finite_filter_values_rejected(self):
        for value in ('nan', 'inf', -1):
            with self.assertRaises(ValueError):
                options({'budget': value})


class SourceTests(unittest.TestCase):
    def test_buff_base_price_excludes_presales_and_premium_variants(self):
        rows = parse_buff({'info': [{'goods_id': 1, 'market_hash_name': 'Item', 'update_time': NOW,
                                    'sales': [{'min_price': '20', 'pre_sell_min_price': '1'},
                                              {'tag_id': 2, 'min_price': '10'},
                                              {'min_float': '0', 'max_float': '.01', 'min_price': '5'}]}]}, 730, NOW)
        self.assertEqual(rows[0]['buy_price'], 20)

    def test_buff_web_requires_explicit_success(self):
        with self.assertRaises(SourceError):
            parse_buff_web({'code': 'Login Required', 'data': {'items': []}}, 730, NOW)

    def test_igxe_ssr_literals_are_parsed_without_js_execution(self):
        page = '''<script>window.__NUXT__=(function(a,b,c){return {items:[{app_id:a,id:42,
                  market_hash_name:"Revolution Case",name:c,min_price:5.5,sale_count:20,
                  ags_min_price:.1,lease_min_price:.01}]}}(730,{},"变革武器箱"));</script>'''
        rows = parse_igxe(page, 730, NOW)
        self.assertEqual(rows[0]['buy_price'], 5.5)
        self.assertEqual(rows[0]['name_zh'], '变革武器箱')
        self.assertEqual(rows[0]['url'], 'https://www.igxe.cn/product/730/42')
        self.assertEqual(parse_igxe(page, 570, NOW), [])
        with self.assertRaises(SourceError):
            parse_igxe(page.replace('730,{}', 'alert(1),{}'), 730, NOW)

    def test_wallet_currency_is_verified_not_guessed_from_yen_symbol(self):
        self.assertEqual(verified_wallet_currency('var g_rgWalletInfo = {"wallet_currency":23};'), 23)
        self.assertIsNone(verified_wallet_currency('price_prefix:"¥"'))
        self.assertIsNone(verified_wallet_currency('{"wallet_currency":23}{"wallet_currency":8}'))

    def test_iso_time_preserves_timezone(self):
        self.assertEqual(steam_timestamp('2026-09-15T20:00:00+08:00'), NOW)

    def test_429_persists_cooldown_and_next_call_does_not_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            adapter = MarketSources(store, lambda: None)
            response = Mock(status_code=429, headers={'Retry-After': '120'})
            adapter.session.get = Mock(return_value=response)
            with self.assertRaises(SourceError):
                adapter.collect('IGXE', 730)
            with self.assertRaises(SourceError):
                adapter.collect('IGXE', 730)
            self.assertEqual(adapter.session.get.call_count, 1)
            self.assertGreater(store.get('cooldown:IGXE')['value'], time.time())
            adapter.session.close()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.app = Flask(__name__)
        self.service = register_recommendations(self.app, self.directory.name, os.path.dirname(__file__),
                                                 Mock(side_effect=AssertionError('unexpected network')),
                                                 Mock(side_effect=AssertionError('unexpected network')))
        self.client = self.app.test_client()

    def tearDown(self):
        self.directory.cleanup()

    def test_credentials_are_not_returned_in_status(self):
        token = 'private-test-token'
        self.assertEqual(self.client.put('/api/recommendations/credentials', json={'buff_token': token}).status_code, 200)
        result = self.client.get('/api/recommendations')
        self.assertTrue(result.json['has_buff_token'])
        self.assertNotIn(token, result.get_data(as_text=True))
        self.service.steam_search.assert_not_called()
        self.service.steam_get.assert_not_called()

    def test_no_background_scan_on_page_open_and_theme_entry_exists(self):
        page = self.client.get('/recommendations')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'skindesk_theme', page.data)
        self.assertIsNone(self.service.job)
        page.close()

    def test_import_keeps_original_quote_time_and_rejects_unknown_currency(self):
        observed = time.time() - 60
        payload = {'appid': 730, 'currency': 'CNY', 'quotes': [{**buy('Custom'), 'observed_at': observed}]}
        result = self.client.post('/api/recommendations/import', json=payload)
        self.assertEqual(result.status_code, 200)
        saved = self.service.store.get('import_quotes:730')['value'][0]
        self.assertEqual(saved['observed_at'], observed)
        self.assertIn('导入', saved['platform'])
        payload['currency'] = 'JPY'
        self.assertEqual(self.client.post('/api/recommendations/import', json=payload).status_code, 400)

    def test_scan_rejects_malformed_json_container(self):
        self.assertEqual(self.client.post('/api/recommendations/scan', json=[1]).status_code, 400)

    def test_only_top_ten_qualified_items_sorted_and_duplicate_scan_blocked(self):
        opts = options({'max_candidates': 20})
        self.service.job = {'id': 'job', 'state': 'running', 'options': opts, 'results': [], 'excluded': [],
                            'sources': [], 'completed': 0, 'total': 0}
        self.assertEqual(self.service.start(opts), ('job', False))
        self.service.pause = lambda: None
        now = time.time()
        buys = [{**buy('IGXE', 5 + i/20), 'observed_at': now, 'market_hash_name': 'Item ' + str(i)} for i in range(14)]
        self.service.steam_search = lambda name, appid: {**steam(), 'observed_at': time.time()}
        self.service.steam_get = Mock(return_value=Mock(status_code=200, content=b'{}', text='{"wallet_currency":23}'))
        self.service.history = lambda *args: {'currency': 'CNY', 'points': [
            {'time': time.time()-day*DAY, 'price':10, 'volume':400} for day in range(30,0,-1)]}
        with patch.object(MarketSources, 'collect', side_effect=[(buys, 'ok'), SourceError('BUFF', 'unavailable')]):
            self.service.run(opts)
        report = self.service.status(730)
        self.assertEqual(report['state'], 'complete')
        self.assertEqual(len(report['results']), 10)
        self.assertEqual(report['qualified'], 14)
        self.assertEqual(report['results'][0]['market_hash_name'], 'Item 0')
        restored = RecommendationService(self.directory.name, Mock(), Mock()).status(730)
        self.assertEqual(len(restored['results']), 10)


if __name__ == '__main__':
    unittest.main()
