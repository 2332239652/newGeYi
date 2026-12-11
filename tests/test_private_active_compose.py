# -*- encoding: utf-8 -*-
"""主动私聊「模型发挥」：种子库、本地校验、提示词、生成流程、接入巡检（失败回退固定模板）。

全部离线：网关用假对象，store 用内存 FakeStore。
"""

import os
import random
import sys
import tempfile
import time
import types
import unittest

_SCRATCH = tempfile.mkdtemp(prefix='geyi_private_active_compose_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from newGeYi.models import ModelResult  # noqa: E402
from newGeYi.routing import private_active_compose as compose  # noqa: E402
from newGeYi.routing.private_active import GENERIC_TEMPLATES, PrivateActiveService  # noqa: E402
from newGeYi.tests.test_private_active import (  # noqa: E402
    BASE, HOUR, SESSION, UID, FakeEpisodes, FakeRelationship, FakeRuntime, FakeStore, _msg,
    commitment_row, event_row,
)

GOOD = '后院的橘猫又来蹭饭了，蹲在食盆边盯着我看。你今天忙不忙呀？'


class SeedTest(unittest.TestCase):
    def test_seed_ids_unique_and_nonempty(self):
        self.assertEqual(len(compose.SEED_IDS), len(set(compose.SEED_IDS)))
        self.assertGreaterEqual(len(compose.SEEDS), 30)
        for seed_id, text, when in compose.SEEDS:
            self.assertTrue(seed_id and text.strip(), seed_id)
            self.assertIn(when, ('any', 'morning', 'noon', 'afternoon', 'evening'), seed_id)

    def test_seeds_are_safe_facts(self):
        # 种子只放清泉镇附近的事实：不带远方、幕后概念、AI 味
        bad = compose._FAR_PLACES + compose._LEAK_WORDS + compose._AI_FLAVOR
        for seed_id, text, _when in compose.SEEDS:
            for word in bad:
                self.assertNotIn(word, text, f'{seed_id} 含 {word}')

    def test_every_period_has_enough_seeds(self):
        for hour in (8, 12, 15, 20):
            period = compose.period_of(hour)
            fits = [s for s in compose.SEEDS if s[2] in ('any', period)]
            self.assertGreaterEqual(len(fits), 8, period)

    def test_period_boundaries(self):
        self.assertEqual('morning', compose.period_of(8))
        self.assertEqual('noon', compose.period_of(11))
        self.assertEqual('afternoon', compose.period_of(14))
        self.assertEqual('evening', compose.period_of(18))
        self.assertEqual('evening', compose.period_of(23))

    def test_pick_respects_period_and_recent(self):
        rng = random.Random(1)
        for _ in range(60):
            seed_id, _text = compose.pick_seed(9, rng=rng)
            when = dict((s[0], s[2]) for s in compose.SEEDS)[seed_id]
            self.assertIn(when, ('any', 'morning'))
        fits = [s[0] for s in compose.SEEDS if s[2] in ('any', 'evening')]
        for _ in range(40):
            seed_id, _ = compose.pick_seed(20, recent_ids=fits[:-1], rng=rng)
            self.assertEqual(fits[-1], seed_id)

    def test_pick_falls_back_when_all_used(self):
        fits = [s[0] for s in compose.SEEDS if s[2] in ('any', 'evening')]
        seed_id, _ = compose.pick_seed(20, recent_ids=fits, rng=random.Random(2))
        self.assertIn(seed_id, fits)


class CleanTest(unittest.TestCase):
    def test_strips_wrappers(self):
        self.assertEqual('你好呀', compose.clean('  「你好呀」 '))
        self.assertEqual('你好呀', compose.clean('歌伊：你好呀'))
        self.assertEqual('第一段', compose.clean('第一段\n\n第二段'))
        self.assertEqual('一行 两行', compose.clean('一行\n两行'))
        self.assertEqual('', compose.clean(None))


class ValidateTest(unittest.TestCase):
    def check(self, text, stage=4, material=None, recent=(), max_chars=80):
        return compose.validate(text, stage, material, '', recent, max_chars)

    def test_good_text_passes(self):
        self.assertEqual('', self.check(GOOD))
        self.assertEqual('', self.check(GOOD, stage=5))

    def test_empty_and_length(self):
        self.assertIn('空', self.check('   '))
        self.assertIn('太长', self.check('猫' * 90))
        self.assertEqual('', self.check('猫' * 90, max_chars=100))

    def test_format_rules(self):
        self.assertIn('换行', self.check('第一句。\n第二句。'))
        for bad in ('今天好呀[EMOTE:笑]', '看一下@某人', '**加粗**一下', '【提示】来了', '[CQ:face,id=1]'):
            self.assertIn('方括号', self.check(bad), bad)
        self.assertIn('括号动作', self.check('（歪头）今天好呀（笑）'))
        self.assertEqual('', self.check('（歪头）今天阳光很好呀。'))
        self.assertIn('问题', self.check('你在干嘛呀？吃饭了吗？'))
        self.assertIn('3 句', self.check('一。二。三。四。五。'))

    def test_intimacy_depends_on_stage(self):
        self.assertIn('太亲密', self.check('不知道为什么，想你了。', stage=4))
        self.assertIn('太亲密', self.check('我喜欢你。', stage=4))
        self.assertEqual('', self.check('这几天有点想你，你还好吗。', stage=5))
        self.assertIn('太亲密', self.check('老公在忙吗。', stage=5))
        self.assertIn('太亲密', self.check('我爱你哦。', stage=5))

    def test_ai_flavor_and_leaks(self):
        self.assertIn('AI 味', self.check('首先，今天天气不错。'))
        self.assertIn('AI 味', self.check('加油哦，今天也是元气满满。'))
        self.assertIn('客服腔', self.check('记得多喝水哦。'))
        self.assertEqual('', self.check('我记得面包坊今天出新的了。'))   # 单独的「记得」是正常说话
        self.assertIn('幕后', self.check('你的好感度又涨了。'))
        self.assertIn('幕后', self.check('按系统设定我该睡了。'))

    def test_far_places_rejected(self):
        self.assertIn('清泉镇', self.check('我在圣城的集市上看到一只小鸟。'))

    def test_meta_world_and_invented_user_behavior(self):
        for bad in ('不知怎么就点开你的聊天界面了呢。', '戳了戳屏幕，你在吗。', '手机怎么还没响。', '不知道为什么就顺手给你发了一条呢。'):
            self.assertIn('没有手机', self.check(bad), bad)
        self.assertIn('编造对方', self.check('就像那次躲雨时你发呆的样子一样。', material={'episode': '雨天躲雨'}))
        self.assertIn('编造对方', self.check('你上次也是这样呢。'))
        self.assertEqual('', self.check('要是你在的话，肯定能帮我一起审问它。'))

    def test_audit_still_blocks_leaks(self):
        self.assertIn('泄露', self.check('文件在 C:\\Users\\admin 里。'))

    def test_religious_title_no_longer_rejected(self):
        """普通角色扮演文本不该被本地校验拒绝。"""
        self.assertEqual('', self.check('本大主教今天心情不错。'))
        self.assertEqual('', self.check('大主教大人，今晚赏我块蛋糕吧。'))

    def test_backreference_needs_material(self):
        self.assertIn('编造', self.check('上次你说过要陪我去镇口。'))
        self.assertIn('编造', self.check('你答应过我的呀。'))
        mat = {'commitment': '明天一起烤面包'}
        self.assertEqual('', self.check('你答应过的，明天一起烤面包。', material=mat))
        self.assertIn('对不上', self.check('你答应过我要去海边。', material=mat))

    def test_repeat_of_recent_rejected(self):
        self.assertIn('太像', self.check(GOOD, recent=[GOOD]))
        self.assertEqual('', self.check(GOOD, recent=['晚祷刚结束，外头风有点凉，茶还热着。']))


class FakeGateway:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def chat(self, req, kind='chat', session_key=''):
        self.requests.append((req, kind, session_key))
        reply = self.replies.pop(0) if self.replies else ModelResult(ok=False, error_code='empty')
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, ModelResult) else ModelResult(ok=True, text=reply)


def make_runtime(replies, **cfg):
    runtime = FakeRuntime(private_active_enabled=True, **cfg)
    runtime.gateway = FakeGateway(replies)
    runtime.load_role_prompt = lambda: '你叫歌伊。'
    return runtime


class BuildMessagesTest(unittest.TestCase):
    def build(self, stage=4, **kwargs):
        args = dict(role_prompt='你叫歌伊。', stage=stage, seed_text='橘猫又来蹭饭了。', material={}, topic='',
                    dialogue=[('user', '今天好累'), ('assistant', '摸摸头')], recent_texts=['旧的一句'],
                    now=BASE, silence_hours=72)
        args.update(kwargs)
        return compose.build_messages(**args)

    def test_contains_all_parts(self):
        messages = self.build(material={'commitment': '明天一起烤面包'}, topic='镇上的泉水')
        system, user = messages[0]['content'], messages[1]['content']
        self.assertIn('你叫歌伊。', system)
        self.assertIn('阶段：心动', system)
        self.assertIn('橘猫又来蹭饭了。', system)
        self.assertIn('明天一起烤面包', system)
        self.assertIn('镇上的泉水', system)
        self.assertIn('约 3 天', system)
        self.assertIn('12:00', system)
        self.assertIn('对方：今天好累', user)
        self.assertIn('她：摸摸头', user)
        self.assertIn('- 旧的一句', user)

    def test_stage5_tone_and_retry_note(self):
        messages = self.build(stage=5, retry_note='太长了')
        self.assertIn('特别的人', messages[0]['content'])
        self.assertIn('上一次写的不合格：太长了', messages[0]['content'])

    def test_optional_blocks_absent(self):
        messages = self.build(dialogue=[], recent_texts=[])
        self.assertNotIn('最近的对话', messages[1]['content'])
        self.assertNotIn('最近主动发过', messages[1]['content'])
        self.assertNotIn('约定', messages[0]['content'].split('写作要求')[0].split('小事')[-1])


class ComposerTest(unittest.TestCase):
    def composer(self, replies, **cfg):
        runtime = make_runtime(replies, **cfg)
        return compose.ProactiveComposer(runtime, runtime.config), runtime

    def run_compose(self, composer, material=None):
        return composer.compose(SESSION, 4, material or {}, '', 72 * HOUR, now=BASE, rng=random.Random(3))

    def test_success_uses_active_kind(self):
        composer, runtime = self.composer([GOOD])
        text, seed_id = self.run_compose(composer)
        self.assertEqual(GOOD, text)
        self.assertIn(seed_id, compose.SEED_IDS)
        _req, kind, session = runtime.gateway.requests[0]
        self.assertEqual(('active', SESSION), (kind, session))

    def test_retry_once_with_reason_then_ok(self):
        composer, runtime = self.composer(['猫' * 99, GOOD])
        text, _seed = self.run_compose(composer)
        self.assertEqual(GOOD, text)
        self.assertEqual(2, len(runtime.gateway.requests))
        self.assertIn('太长', runtime.gateway.requests[1][0].messages[0]['content'])

    def test_two_bad_replies_give_up(self):
        composer, runtime = self.composer(['猫' * 99, '想你了，真的想你。'])
        self.assertEqual((None, ''), self.run_compose(composer))
        self.assertEqual(2, len(runtime.gateway.requests))

    def test_gateway_failure_gives_up_without_retry(self):
        composer, runtime = self.composer([ModelResult(ok=False, error_code='timeout')])
        self.assertEqual((None, ''), self.run_compose(composer))
        self.assertEqual(1, len(runtime.gateway.requests))
        composer, runtime = self.composer([RuntimeError('boom')])
        self.assertEqual((None, ''), self.run_compose(composer))

    def test_truncated_output_is_rejected_and_retried(self):
        # 思考型模型的推理 token 也算 max_tokens：用满就说明正文可能断在半截
        cut = ModelResult(ok=True, text='后院的猫今天一直蹲在窗台上，不过你', output_tokens=2990)
        composer, runtime = self.composer([cut, GOOD])
        self.assertEqual(GOOD, self.run_compose(composer)[0])
        self.assertIn('截断', runtime.gateway.requests[1][0].messages[0]['content'])

    def test_text_ending_with_comma_is_rejected(self):
        composer, _ = self.composer(['后院的猫今天一直蹲在窗台上，', GOOD])
        self.assertEqual(GOOD, self.run_compose(composer)[0])

    def test_style_and_action_hint_are_random_but_from_pool(self):
        composer, runtime = self.composer([GOOD] * 40)
        seen = set()
        for i in range(40):
            composer.compose(SESSION, 4, {}, '', 72 * HOUR, now=BASE, rng=random.Random(i))
            system = runtime.gateway.requests[-1][0].messages[0]['content']
            seen.add(tuple(s for s in compose.STYLES if s in system))
        self.assertGreaterEqual(len(seen), 3)

    def test_disabled_by_config_or_missing_gateway(self):
        composer, runtime = self.composer([GOOD], private_active_llm_enabled=False)
        self.assertFalse(composer.enabled())
        self.assertEqual((None, ''), self.run_compose(composer))
        self.assertEqual([], runtime.gateway.requests)
        bare = FakeRuntime(private_active_enabled=True)
        self.assertFalse(compose.ProactiveComposer(bare, bare.config).enabled())

    def test_remembers_seeds_and_texts(self):
        composer, _ = self.composer([])
        for index in range(10):
            composer.note_sent(SESSION, f'seed{index}', f'文案{index}')
        self.assertEqual([f'seed{i}' for i in range(2, 10)], composer.recent_seed_ids(SESSION))
        self.assertEqual([f'文案{i}' for i in range(5, 10)], composer.recent_texts(SESSION))

    def test_dialogue_only_chat_space(self):
        composer, runtime = self.composer([])
        rows = [{'role': 'user', 'content': '日常', 'metadata': {'space_id': 'chat'}},
                {'role': 'user', 'content': '剧情', 'metadata': {'space_id': 'story:abc'}},
                {'role': 'assistant', 'content': '旧数据没有空间', 'metadata': {}},
                {'role': 'system', 'content': '不要', 'metadata': {}}]
        runtime.store.recent_turns = lambda session, limit: rows
        self.assertEqual([('user', '日常'), ('assistant', '旧数据没有空间')], composer._dialogue(SESSION))

    def test_max_chars_clamped(self):
        composer, _ = self.composer([], private_active_llm_max_chars='abc', private_active_llm_max_tokens=None)
        self.assertEqual((80, 3000), (composer.max_chars(), composer.max_tokens()))


class ServiceIntegrationTest(unittest.TestCase):
    """周期性主动私聊（心动及以上）走模型；失败回退模板；低阶段、升段开场白不走模型。"""

    def service(self, replies, stage=4, **cfg):
        runtime = make_runtime(replies, **cfg)
        runtime.relationship = FakeRelationship(stage=stage)
        runtime.episodes = FakeEpisodes()
        service = PrivateActiveService(runtime, runtime.config, runtime.episodes)
        service.remember(_msg('今天面包烤好了'))
        service.planner.note_user_message(SESSION, '嗯', now=BASE - 80 * HOUR)
        return service, runtime

    def test_stage4_sends_model_text_and_records_it(self):
        service, runtime = self.service([GOOD])
        sent = service.tick(now=BASE)
        self.assertEqual([(SESSION, GOOD)], sent)
        self.assertEqual([GOOD], runtime.replies)
        self.assertEqual([GOOD], service.composer.recent_texts(SESSION))
        self.assertEqual(1, len(service.composer.recent_seed_ids(SESSION)))

    def test_falls_back_to_template_when_model_unusable(self):
        service, runtime = self.service([ModelResult(ok=False, error_code='timeout')])
        sent = service.tick(now=BASE)
        self.assertEqual(1, len(sent))
        self.assertIn(sent[0][1], GENERIC_TEMPLATES[4])
        self.assertEqual([], service.composer.recent_texts(SESSION))     # 模板不计入「最近主动发过」

    def test_falls_back_when_validation_fails_twice(self):
        service, _ = self.service(['想你了，真的好想你。', '我喜欢你呀。'])
        sent = service.tick(now=BASE)
        self.assertIn(sent[0][1], GENERIC_TEMPLATES[4])

    def test_switch_off_uses_template_without_calling_model(self):
        service, runtime = self.service([GOOD], private_active_llm_enabled=False)
        sent = service.tick(now=BASE)
        self.assertIn(sent[0][1], GENERIC_TEMPLATES[4])
        self.assertEqual([], runtime.gateway.requests)

    def test_stage5_uses_model(self):
        service, _ = self.service(['这几天有点想你，后院的猫今天也在等你。'], stage=5)
        self.assertEqual('这几天有点想你，后院的猫今天也在等你。', service.tick(now=BASE)[0][1])

    def test_low_stage_never_calls_model(self):
        service, runtime = self.service([GOOD], stage=2)
        service.planner.config['private_active_min_stage'] = 1
        service.composer.r.episodes = FakeEpisodes(commitments=[commitment_row()])
        service.planner._episodes = FakeEpisodes(commitments=[commitment_row()])
        sent = service.tick(now=BASE)
        self.assertEqual(1, len(sent))
        self.assertIn('热茶', sent[0][1])
        self.assertEqual([], runtime.gateway.requests)

    def test_memory_hook_is_passed_as_material(self):
        service, runtime = self.service([GOOD])
        service.planner._episodes = FakeEpisodes(
            commitments=[commitment_row(content='明天一起烤面包', updated_at=BASE)])
        service.tick(now=BASE)
        system = runtime.gateway.requests[0][0].messages[0]['content']
        self.assertIn('明天一起烤面包', system)

    def test_episode_hook_is_passed_as_material(self):
        service, runtime = self.service([GOOD])
        service.planner._episodes = FakeEpisodes(events=[event_row(summary='一起去镇口买面包', updated_at=BASE)])
        service.tick(now=BASE)
        self.assertIn('一起去镇口买面包', runtime.gateway.requests[0][0].messages[0]['content'])

    def test_rejected_delivery_does_not_remember_text(self):
        runtime = make_runtime([GOOD])
        runtime._reply_accepted = False
        runtime.relationship = FakeRelationship(stage=4)
        service = PrivateActiveService(runtime, runtime.config, runtime.episodes)
        service.remember(_msg('嗯'))
        service.planner.note_user_message(SESSION, '嗯', now=BASE - 80 * HOUR)
        self.assertEqual([], service.tick(now=BASE))
        self.assertEqual([], service.composer.recent_texts(SESSION))


class PlannerMaterialTest(unittest.TestCase):
    def decide(self, episodes, stage=4):
        from newGeYi.routing.private_active import PrivateActivePlanner
        planner = PrivateActivePlanner(FakeStore(), {'private_active_enabled': True}, episodes)
        material = {}
        result = planner.decide(SESSION, UID, 'chat', stage, now=BASE, silence=80 * HOUR, material=material)
        return result, material

    def test_generic_has_only_silence(self):
        (number, _text, _hook), material = self.decide(FakeEpisodes())
        self.assertEqual(6, number)
        self.assertEqual({'silence': 80 * HOUR}, material)

    def test_commitment_and_episode_fill(self):
        (number, _t, _h), material = self.decide(FakeEpisodes(commitments=[commitment_row(updated_at=BASE)]))
        self.assertEqual(4, number)
        self.assertEqual('明天一起烤面包', material['commitment'])
        (number, _t, _h), material = self.decide(FakeEpisodes(events=[event_row(updated_at=BASE)]))
        self.assertEqual(2, number)
        self.assertEqual('一起去镇口买面包', material['episode'])

    def test_material_is_optional(self):
        from newGeYi.routing.private_active import PrivateActivePlanner
        planner = PrivateActivePlanner(FakeStore(), {'private_active_enabled': True}, FakeEpisodes())
        self.assertIsNotNone(planner.decide(SESSION, UID, 'chat', 4, now=BASE, silence=80 * HOUR)[0])


if __name__ == '__main__':
    unittest.main()
