# -*- encoding: utf-8 -*-
"""用量观测链路：usage 四态、双信封、observations 白名单、落库与迁移、按渠道汇总。

为什么单独一份：这些断言保护的是**采集层**。一旦把「渠道没上报」记成「确实没命中」，
后面所有关于缓存优化的判断都会反过来（见 `docs/CACHE_METRICS_20261109.md`）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

_SCRATCH = tempfile.mkdtemp(prefix='geyi_observability_tests_')
# setdefault 而不是直接赋值：测试运行器（tools/check.py、CI）会把 GEYI_DATA_DIR 指到它自己的
# 隔离根，这里一旦强行覆盖，同一进程里后跑的用例会拿到另一个库，全量跑就红。
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)

from newGeYi.models import ModelRequest  # noqa: E402
from newGeYi.providers import usage_probe  # noqa: E402
from newGeYi.providers.llm_gateway import LLMGateway  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402


class _Provider:
    def __init__(self, name='main-chat', protocol='openai'):
        self.name = name
        self.protocol = protocol


class CacheStateTest(unittest.TestCase):
    """四态必须能分开：没报字段 / 报了 0 / 报了正数 / 值不可用。"""

    def test_absent_when_channel_reports_no_cache_field(self):
        usage = {'prompt_tokens': 1200, 'completion_tokens': 80}
        self.assertEqual(usage_probe.cache_state(usage), 'absent')
        self.assertEqual(usage_probe.cache_field_path(usage), '')
        self.assertFalse(usage_probe.usage_reports_cache(usage))

    def test_explicit_zero_is_zero_not_absent(self):
        usage = {'prompt_tokens': 1200, 'prompt_tokens_details': {'cached_tokens': 0}}
        self.assertEqual(usage_probe.cache_state(usage), 'zero')
        self.assertEqual(usage_probe.cache_field_path(usage), 'prompt_tokens_details.cached_tokens')
        self.assertTrue(usage_probe.usage_reports_cache(usage))

    def test_positive_is_positive(self):
        usage = {'prompt_tokens': 1200, 'prompt_tokens_details': {'cached_tokens': 640}}
        self.assertEqual(usage_probe.cache_state(usage), 'positive')
        self.assertEqual(usage_probe.cached_tokens_from_usage(usage), 640)

    def test_invalid_value_is_invalid_not_zero(self):
        """渠道乱报（'n/a'、负数、布尔）不能洗成「显式 0」。"""
        for bad in ('n/a', -5, True):
            usage = {'prompt_tokens': 900, 'cached_tokens': bad}
            with self.subTest(value=bad):
                self.assertEqual(usage_probe.cache_state(usage), 'invalid')
                self.assertEqual(usage_probe.cached_tokens_from_usage(usage), 0)

    def test_field_path_prefers_the_positive_path_over_an_earlier_zero(self):
        usage = {'prompt_tokens_details': {'cached_tokens': 0}, 'cached_tokens': 512}
        self.assertEqual(usage_probe.cache_field_path(usage), 'cached_tokens')
        self.assertEqual(usage_probe.cached_tokens_from_usage(usage), 512)
        self.assertEqual(usage_probe.cache_state(usage), 'positive')

    def test_reported_flags_are_tri_state(self):
        self.assertEqual(usage_probe.reported_input({}), -1)
        self.assertEqual(usage_probe.reported_input({'foo': 1}), 0)
        self.assertEqual(usage_probe.reported_input({'prompt_tokens': 10}), 1)
        self.assertEqual(usage_probe.reported_output({'completion_tokens': 0}), 1)

    def test_anthropic_counts_cache_write_into_input(self):
        data = {'usage': {'input_tokens': 40, 'output_tokens': 10,
                          'cache_read_input_tokens': 500, 'cache_creation_input_tokens': 1200}}
        usage = usage_probe.response_usage(data)
        self.assertEqual(usage_probe.usage_tokens(usage, 'anthropic'), (1740, 10, 500))
        obs = usage_probe.describe(_Provider('claude', 'anthropic'), 'anthropic', data)
        self.assertEqual(obs['cache_write_tokens'], 1200)
        self.assertEqual(obs['cache_state'], 'positive')

    def test_cache_write_is_unknown_for_openai(self):
        data = {'usage': {'prompt_tokens': 100, 'cached_tokens': 50}}
        obs = usage_probe.describe(_Provider('gw', 'openai'), 'openai', data)
        self.assertEqual(obs['cache_write_tokens'], -1)


class EnvelopeTest(unittest.TestCase):
    """Gemini 原生信封与「两个信封同时出现」都要认出来。"""

    def test_native_gemini_envelope(self):
        data = {'usageMetadata': {'promptTokenCount': 900, 'candidatesTokenCount': 30,
                                  'cachedContentTokenCount': 400}}
        self.assertEqual(usage_probe.response_envelope(data), 'usageMetadata')
        self.assertEqual(usage_probe.cache_state(usage_probe.response_usage(data)), 'positive')
        total, out, cached = usage_probe.usage_tokens(usage_probe.response_usage(data), 'openai')
        self.assertEqual((total, out, cached), (900, 30, 400))

    def test_dual_envelope_supplements_metrics_and_keeps_source(self):
        """主信封只有 token 账、缓存数在另一个信封里：不能记成「未上报」。"""
        data = {'usage': {'prompt_tokens': 2000, 'completion_tokens': 100},
                'usageMetadata': {'promptTokenCount': 2000, 'cachedContentTokenCount': 1500}}
        self.assertEqual(usage_probe.response_envelope(data), 'usage')
        self.assertEqual(usage_probe.response_envelopes(data), 'usage+usageMetadata')
        merged = usage_probe.response_usage(data)
        self.assertEqual(merged['prompt_tokens'], 2000)
        self.assertEqual(merged['cachedContentTokenCount'], 1500, '另一个信封的缓存数要补齐')
        self.assertEqual(usage_probe.cache_state(merged), 'positive')
        self.assertEqual(usage_probe.cache_field_path(merged), 'cachedContentTokenCount')

    def test_dual_envelope_keeps_primary_input_priority(self):
        """补齐只补缺失键：主信封的输入数永远优先（归一后的总量口径不变）。"""
        data = {'usage': {'prompt_tokens': 2000, 'completion_tokens': 100},
                'usageMetadata': {'promptTokenCount': 9999, 'candidatesTokenCount': 9999}}
        merged = usage_probe.response_usage(data)
        self.assertEqual(usage_probe.usage_tokens(merged, 'openai')[0], 2000)

    def test_no_usage_at_all(self):
        self.assertEqual(usage_probe.response_envelopes({}), '')
        self.assertEqual(usage_probe.response_usage({}), {})
        self.assertEqual(usage_probe.cache_state({}), 'absent')
        self.assertEqual(usage_probe.reported_input({}), -1)


class SafeObservationsTest(unittest.TestCase):
    """observations 只收固定指标名 + 数值/布尔/受控枚举，正文与密钥一律整份丢弃。"""

    def test_whitelisted_metrics_survive(self):
        text = usage_probe.safe_observations(
            {'input_tokens': 1200, 'kind': 'hit', 'truncated': False, 'latency_ms': 812.5})
        self.assertEqual(json.loads(text),
                         {'input_tokens': 1200, 'kind': 'hit', 'truncated': False, 'latency_ms': 812.5})

    def test_unregistered_numeric_key_is_rejected(self):
        self.assertEqual(usage_probe.safe_observations({'1': 3}), '')

    def test_free_text_value_is_rejected(self):
        body = '用户：我喜欢吃草莓，这件事别告诉别人'
        self.assertEqual(usage_probe.safe_observations({'kind': body}), '')

    def test_secret_like_value_is_rejected(self):
        self.assertEqual(usage_probe.safe_observations({'kind': 'sk-fixture-0123456789abcdef'}), '')

    def test_unknown_key_is_rejected(self):
        self.assertEqual(usage_probe.safe_observations({'prompt_body': 12}), '')
        self.assertEqual(usage_probe.safe_observations({'系统提示词': 12}), '')

    def test_nested_and_list_values_are_rejected(self):
        self.assertEqual(usage_probe.safe_observations({'kind': {'a': 1}}), '')
        self.assertEqual(usage_probe.safe_observations({'kind': [1, 2]}), '')

    def test_too_many_keys_are_rejected(self):
        keys = sorted(usage_probe._OBS_METRICS)[:33]
        self.assertEqual(usage_probe.safe_observations(dict.fromkeys(keys, 1)), '')

    def test_non_finite_number_is_rejected(self):
        self.assertEqual(usage_probe.safe_observations({'latency_ms': float('nan')}), '')
        self.assertEqual(usage_probe.safe_observations({'latency_ms': float('inf')}), '')

    def test_empty_and_non_dict(self):
        self.assertEqual(usage_probe.safe_observations(None), '')
        self.assertEqual(usage_probe.safe_observations({}), '')
        self.assertEqual(usage_probe.safe_observations(['kind']), '')


class ApiCallObservationColumnsTest(unittest.TestCase):
    """观测列要真的落库；老库补列后老行读作「未知」而不是 0。"""

    def setUp(self):
        # 本机实测：全量跑时 %TEMP% 下的 geyi_* 目录会被外部清收掉，模块级根目录可能在
        # 用例之间消失（`FileNotFoundError`，看着像代码坏了）。重建一次即可，别依赖它一直在。
        os.makedirs(_SCRATCH, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix='geyi_obs_case_', dir=_SCRATCH)
        self.store = SQLiteStore(os.path.join(self.dir, 'obs.sqlite3'))

    def _metrics(self, **kwargs):
        data = {'usage': {'prompt_tokens': 1000, 'completion_tokens': 20,
                          'prompt_tokens_details': {'cached_tokens': 640}}}
        metrics = usage_probe.describe(_Provider('main-chat'), 'openai', data)
        metrics['request_id'] = 'req-42'
        metrics['observations'] = usage_probe.safe_observations({'kind': 'hit', 'input_tokens': 1000})
        metrics.update(kwargs)
        return metrics

    def _last_row(self):
        return self.store._conn().execute(
            'SELECT provider, protocol, request_id, usage_envelope, usage_keys, usage_in_reported, '
            'usage_out_reported, cache_state, cache_field, cache_write_tokens, observations '
            'FROM api_calls ORDER BY id DESC LIMIT 1').fetchone()

    def test_observation_columns_round_trip(self):
        self.store.add_api_call('h:qq:onebot:group:1:2', 'passive', 'glm-5.3-flash',
                                1000, 20, 33, True, '', 640, True, metrics=self._metrics())
        row = self._last_row()
        self.assertEqual(row[0], 'main-chat')
        self.assertEqual(row[1], 'openai')
        self.assertEqual(row[2], 'req-42')
        self.assertEqual(row[3], 'usage')
        self.assertIn('prompt_tokens_details', row[4])
        self.assertEqual(row[5], 1)
        self.assertEqual(row[6], 1)
        self.assertEqual(row[7], 'positive')
        self.assertEqual(row[8], 'prompt_tokens_details.cached_tokens')
        self.assertEqual(row[9], -1)
        self.assertEqual(json.loads(row[10])['kind'], 'hit')

    def test_legacy_call_without_metrics_reads_as_unknown(self):
        self.store.add_api_call('h:qq:onebot:group:1:2', 'passive', 'm', 100, 10, 5, True)
        row = self._last_row()
        self.assertEqual(row[0], '')
        self.assertEqual(row[5], -1, '没观测数据 = 未知，不能算 0')
        self.assertEqual(row[6], -1)
        self.assertEqual(row[7], '')
        self.assertEqual(row[10], '')

    def test_long_observations_json_is_not_truncated(self):
        """observations 有自己的长度上限（800），不能被 200 字符的列限制截成半截 JSON。"""
        payload = {'stable_prefix_chars': 3200, 'history_chars': 12000, 'memory_chars': 2800,
                   'worldbook_chars': 1400, 'system_chars': 8800, 'context_chars': 21000,
                   'max_context_chars': 32000, 'history_turns': 20, 'worldbook_entries': 3}
        text = usage_probe.safe_observations(payload)
        self.assertGreater(len(text), 200)
        self.store.add_api_call('h:qq:onebot:group:1:2', 'passive', 'm', 100, 10, 5, True,
                                metrics=self._metrics(observations=text))
        stored = self._last_row()[10]
        self.assertEqual(len(stored), len(text), '超过 200 字符的合法 JSON 要完整保存')
        self.assertEqual(json.loads(stored), payload)

    def test_old_database_gets_the_observation_columns(self):
        """生产库是还没有这些列的老库：升级要补列、不丢旧行、老行读作未知。"""
        path = os.path.join(self.dir, 'old_obs.sqlite3')
        raw = sqlite3.connect(path)
        raw.execute(
            'CREATE TABLE api_calls(id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, '
            'ts INTEGER NOT NULL, session_key TEXT DEFAULT "", kind TEXT DEFAULT "", '
            'model TEXT DEFAULT "", in_tokens INTEGER DEFAULT 0, out_tokens INTEGER DEFAULT 0, '
            'cached_tokens INTEGER DEFAULT 0, cache_reported INTEGER DEFAULT 0, '
            'latency_ms INTEGER DEFAULT 0, ok INTEGER DEFAULT 1, error_code TEXT DEFAULT "")')
        raw.execute("INSERT INTO api_calls(day, ts, session_key, kind, model, in_tokens, out_tokens, "
                    "cached_tokens, cache_reported, latency_ms, ok, error_code) "
                    "VALUES(date('now','localtime'), 1, 'h:qq:onebot:group:1:2', 'passive', 'm', "
                    "500, 20, 0, 0, 10, 1, '')")
        raw.commit()
        raw.close()

        store = SQLiteStore(path)
        cols = {row[1] for row in store._conn().execute('PRAGMA table_info(api_calls)')}
        for name in ('provider', 'protocol', 'request_id', 'usage_envelope', 'usage_keys',
                     'usage_in_reported', 'usage_out_reported', 'cache_state', 'cache_field',
                     'cache_write_tokens', 'observations'):
            self.assertIn(name, cols)
        self.assertEqual(store.today_stats()['calls'], 1, '补列不能丢历史行')
        rows = store.usage_stats_by_provider(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['provider'], '?', '老行没有 provider，标成未知而不是编一个')
        self.assertEqual(rows[0]['cache_reported_calls'], 0, '老行 cache_state 为空 = 未知，不算上报')


class UsageStatsByProviderTest(unittest.TestCase):
    """按实测渠道汇总：覆盖率与「仅已报告命中率」必须是两个数。"""

    def setUp(self):
        os.makedirs(_SCRATCH, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix='geyi_obs_stats_', dir=_SCRATCH)
        self.store = SQLiteStore(os.path.join(self.dir, 'stats.sqlite3'))

    def add(self, provider, cache_state, in_tokens, out_tokens, cached=0, kind='passive',
            session='h:qq:onebot:group:1:2', in_reported=1):
        metrics = {'provider': provider, 'protocol': 'openai', 'cache_state': cache_state,
                   'usage_in_reported': in_reported, 'usage_out_reported': 1,
                   'cache_field': 'prompt_tokens_details.cached_tokens' if cache_state != 'absent' else ''}
        self.store.add_api_call(session, kind, 'glm-5.3-flash', in_tokens, out_tokens, 20, True,
                                '', cached, cache_state != 'absent', metrics=metrics)

    def test_coverage_and_reported_rate_are_different_numbers(self):
        self.add('p-cache', 'positive', 1000, 20, cached=400)   # 报了，命中 40%
        self.add('p-cache', 'absent', 3000, 40)                 # 没报缓存
        self.add('p-nocache', 'absent', 6000, 60)               # 从不报
        rows = {row['provider']: row for row in self.store.usage_stats_by_provider(1)}
        cached_row = rows['p-cache']
        self.assertEqual(cached_row['calls'], 2)
        self.assertEqual(cached_row['cache_reported_calls'], 1)
        self.assertEqual(cached_row['cache_coverage'], 0.5)
        self.assertEqual(cached_row['reported_input_tokens'], 1000)
        self.assertEqual(cached_row['reported_cached_tokens'], 400)
        self.assertEqual(cached_row['cache_rate_reported'], 0.4)
        self.assertEqual(cached_row['cache_rate'], 0.1, '全部调用口径被没上报的行拖低')
        quiet = rows['p-nocache']
        self.assertEqual(quiet['cache_coverage'], 0.0)
        self.assertEqual(quiet['cache_rate_reported'], -1.0, '没有任何已报告数据时是未知，不是 0%')

    def test_same_model_on_two_providers_stays_separable(self):
        self.add('p-a', 'positive', 1000, 10, cached=500)
        self.add('p-b', 'zero', 1000, 10)
        rows = {row['provider']: row for row in self.store.usage_stats_by_provider(1)}
        self.assertEqual(set(rows), {'p-a', 'p-b'})
        self.assertEqual(rows['p-a']['cache_rate_reported'], 0.5)
        self.assertEqual(rows['p-b']['cache_rate_reported'], 0.0, '显式 0 是「真的没命中」')

    def test_scope_and_kind_split(self):
        self.add('p-a', 'positive', 1000, 10, cached=500, kind='passive',
                 session='h:qq:onebot:group:1:2')
        self.add('p-a', 'positive', 200, 10, cached=100, kind='memory_curate',
                 session='h:qq:onebot:private:1:3')
        rows = self.store.usage_stats_by_provider(1)
        keys = {(row['provider'], row['kind'], row['scope']) for row in rows}
        self.assertEqual(keys, {('p-a', 'passive', 'group'), ('p-a', 'memory_curate', 'private')})

    def test_invalid_rows_are_counted_but_not_as_reported(self):
        self.add('p-bad', 'invalid', 900, 10)
        row = self.store.usage_stats_by_provider(1)[0]
        self.assertEqual(row['cache_invalid_calls'], 1)
        self.assertEqual(row['cache_reported_calls'], 0)

    def test_cache_without_total_input_is_unknown_not_a_fake_hundred_percent(self):
        """只报了缓存、没报总输入：命中率必须是未知，不能算出假 100%。"""
        self.add('p-half', 'positive', 0, 10, cached=500, in_reported=0)
        row = self.store.usage_stats_by_provider(1)[0]
        self.assertEqual(row['cache_reported_calls'], 1)
        self.assertEqual(row['cache_coverage'], 1.0, '覆盖率照旧算它报过')
        self.assertEqual(row['cache_rate_reported'], -1.0, '缺有效总输入 = 未知')
        # 采集侧同理：`prompt_tokens_details` 是缓存明细，不是总输入
        self.assertEqual(usage_probe.reported_input({'prompt_tokens_details': {'cached_tokens': 500}}), 0)
        self.assertEqual(usage_probe.reported_input({'input_tokens_details': {'cached_tokens': 500}}), 0)
        self.assertEqual(usage_probe.reported_input({'prompt_tokens': 1000}), 1)
        self.assertEqual(usage_probe.reported_input({'prompt_tokens': 'n/a'}), 0, '解析不出数字不算报了')


def _prompt_observability_payload():
    """B 侧（`context/prompt_observability`）真实产出的一份观测，键名契约的对侧样本。"""
    from newGeYi.context import prompt_observability as po

    class _Msg:
        is_group = False
        text = 'hi'
        memory_space_id = 'chat'
        sender_id = '1000000001'

    messages = [
        {'role': 'system', 'content': '设定' * 200},
        {'role': 'user', 'content': '前天在公园看到了小鹿'},
        {'role': 'assistant', 'content': '记得'},
        {'role': 'user', 'content': 'hi'},
    ]
    return po.describe_request(None, messages, _Msg(), 'passive', 0, {})


class PromptObservabilityContractTest(unittest.TestCase):
    """B 侧（`context/prompt_observability`）真实产出的键必须全部通过 A 侧白名单。

    这条用例是两边契约的守门人：任一侧改了键名或枚举词，都会在这里红，而不是在生产里
    静默把整份 observations 丢掉（丢掉是整份，不是丢一个键，采集会直接变空）。
    """

    def _payload(self):
        return _prompt_observability_payload()

    def test_every_produced_key_is_registered(self):
        payload = self._payload()
        missing = sorted(key for key in payload if key not in usage_probe._OBS_METRICS)
        self.assertEqual(missing, [], '白名单要跟着产出方一起改，否则整份观测被拒')

    def test_produced_payload_passes_validation_unchanged(self):
        payload = self._payload()
        text = usage_probe.safe_observations(payload)
        self.assertNotEqual(text, '')
        self.assertEqual(json.loads(text), payload)

    def test_mode_values_are_controlled_enums(self):
        for mode in ('group', 'chat', 'story', 'immersion', 'unknown'):
            with self.subTest(mode=mode):
                self.assertEqual(json.loads(usage_probe.safe_observations({'mode': mode})),
                                 {'mode': mode})

    def test_free_text_mode_is_rejected(self):
        """负测：产出方若把 mode 写成正文，整份拒收（而不是只丢这个键）。"""
        self.assertEqual(usage_probe.safe_observations({'mode': '群聊里她正在哄人'}), '')
        self.assertEqual(usage_probe.safe_observations({'mode': 'chat', 'rel_stage': '心动'}), '')

    def test_rel_stage_is_numeric_or_unknown(self):
        self.assertEqual(json.loads(usage_probe.safe_observations({'rel_stage': 3})), {'rel_stage': 3})
        self.assertEqual(json.loads(usage_probe.safe_observations({'rel_stage': 'unknown'})),
                         {'rel_stage': 'unknown'})

    def test_request_id_uses_its_own_column(self):
        self.assertEqual(usage_probe.safe_observations({'request_id': '3f2a9c1b7d40'}), '')

    def test_turn_observations_keys_are_accepted(self):
        """私聊 turn 观测（可见字符/段落/raw 差）也要能过白名单。"""
        payload = {'visible_chars': 42, 'visible_paragraphs': 2, 'raw_chars': 60,
                   'raw_delta': 18, 'model_chars': 58, 'rendered_chars': 44}
        self.assertEqual(json.loads(usage_probe.safe_observations(payload)), payload)


class FakeStore:
    def __init__(self):
        self.settings = {}
        self.api_calls = []

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value

    def add_api_call(self, **kwargs):
        self.api_calls.append(kwargs)


class FakeResp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = ''

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, payload):
        self._payload = payload
        self.posts = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append({'url': url, 'headers': headers, 'json': json})
        return FakeResp(self._payload)


class GatewayObservationTest(unittest.TestCase):
    """端到端：request_id 与观测字段真的跟着那次调用进了 api_calls。"""

    def _gateway(self, payload):
        store = FakeStore()
        cfg = {
            'providers': [{'name': 'main-chat', 'endpoint': 'http://fixture.invalid/v1/chat/completions',
                           'api_key': 'fixture-key', 'model': 'glm-5.3-flash', 'priority': 1}],
            'max_retries': 0,
            'global_concurrency': 4,
        }
        gw = LLMGateway(store, cfg)
        gw._get_session = lambda: FakeSession(payload)  # type: ignore[assignment]
        return gw, store

    def _chat(self, payload, **req_kwargs):
        gw, store = self._gateway(payload)
        req = ModelRequest(messages=[{'role': 'user', 'content': 'hi'}], model='x', **req_kwargs)
        result = gw.chat(req, 'passive', 'h:qq:onebot:group:1:2')
        return result, store

    def test_request_id_and_cache_observation_reach_the_record(self):
        payload = {'choices': [{'message': {'content': 'hi'}}],
                   'usage': {'prompt_tokens': 1000, 'completion_tokens': 20,
                             'prompt_tokens_details': {'cached_tokens': 640}}}
        result, store = self._chat(payload, request_id='req-42',
                                   observations={'kind': 'hit', 'input_tokens': 1000})
        self.assertTrue(result.ok)
        self.assertEqual(result.request_id, 'req-42', '结果要能回指那次调用')
        self.assertEqual(result.cached_tokens, 640)
        call = store.api_calls[-1]
        metrics = call['metrics']
        self.assertEqual(metrics['provider'], 'main-chat')
        self.assertEqual(metrics['protocol'], 'openai')
        self.assertEqual(metrics['request_id'], 'req-42')
        self.assertEqual(metrics['cache_state'], 'positive')
        self.assertEqual(metrics['cache_field'], 'prompt_tokens_details.cached_tokens')
        self.assertEqual(metrics['usage_in_reported'], 1)
        self.assertEqual(json.loads(metrics['observations']), {'kind': 'hit', 'input_tokens': 1000})
        self.assertEqual(call['cached_tokens'], 640)
        self.assertTrue(call['cache_reported'])

    def test_absent_cache_field_is_recorded_as_absent(self):
        payload = {'choices': [{'message': {'content': 'hi'}}],
                   'usage': {'prompt_tokens': 1000, 'completion_tokens': 20}}
        result, store = self._chat(payload, request_id='req-43')
        self.assertTrue(result.ok)
        metrics = store.api_calls[-1]['metrics']
        self.assertEqual(metrics['cache_state'], 'absent', '渠道没报字段，不能记成命中率 0')
        self.assertEqual(metrics['cache_field'], '')
        self.assertFalse(store.api_calls[-1]['cache_reported'])

    def test_real_prompt_observations_survive_the_record(self):
        """B 侧真实产出的观测走完 _record → metrics 不能是空串（整份被拒 = 采集为空）。"""
        payload = {'choices': [{'message': {'content': 'hi'}}],
                   'usage': {'prompt_tokens': 1000, 'completion_tokens': 20}}
        produced = _prompt_observability_payload()
        result, store = self._chat(payload, request_id='req-45', observations=produced)
        self.assertTrue(result.ok)
        text = store.api_calls[-1]['metrics']['observations']
        self.assertNotEqual(text, '', '真实产出的观测被整份丢弃，采集就是空的')
        self.assertEqual(json.loads(text), produced)

    def test_body_is_not_changed_by_observability(self):
        """观测不许改进请求：body 里不能出现 request_id/observations。"""
        gw, _store = self._gateway({'choices': [{'message': {'content': 'hi'}}],
                                    'usage': {'prompt_tokens': 10, 'completion_tokens': 1}})
        session = FakeSession({'choices': [{'message': {'content': 'hi'}}],
                               'usage': {'prompt_tokens': 10, 'completion_tokens': 1}})
        gw._get_session = lambda: session  # type: ignore[assignment]
        gw.chat(ModelRequest(messages=[{'role': 'user', 'content': 'hi'}], model='x',
                             request_id='req-44', observations={'kind': 'hit'}),
                'passive', 'h:qq:onebot:group:1:2')
        body = json.dumps(session.posts[-1]['json'], ensure_ascii=False)
        self.assertNotIn('req-44', body)
        self.assertNotIn('observations', body)


if __name__ == '__main__':
    unittest.main()
