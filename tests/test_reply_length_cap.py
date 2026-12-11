# -*- encoding: utf-8 -*-
"""回复字数上限：沉浸篇章的 15% 收窄必须**不看好感阶段**。

2026-11-28 骰主要求：沉浸模式下回复比日常短一档。实现时收窄写在「能读到好感阶段」
的分支里，于是关系系统关掉（stage_for 读不到）时整条不缩——而 immersion_for 本身
独立于关系功能。这里锁住四件事：

1. 沉浸就缩，stage 读不到也缩；替身没实现 immersion_for 时按日常处理、不许炸；
2. 非沉浸保持原样，群聊也不缩（沉浸只对私聊生效）；
3. 没注入关系服务（独立用渲染器）时沿用原上限；
4. 用户把小上限配成 1~2 时，缩完至少留 1 个字，不能缩成空串。

跑法（在 plugin/app 目录下）：

    python -m unittest newGeYi.tests.test_reply_length_cap -v
"""

from __future__ import annotations

import os
import tempfile
import unittest

# 与其它测试一致：必须在 import newGeYi 之前把状态目录指到临时目录
os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_reply_cap_tests_'))

from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.presentation.renderer import Renderer  # noqa: E402

SESSION = SessionKey(bot_hash='hash', platform='qq', sdk='onebot',
                     session_type='private', host_id='-', target_id='1000000001')
GROUP = SessionKey(bot_hash='hash', platform='qq', sdk='onebot',
                    session_type='group', host_id='-', target_id='2000000001')
BODY = '啊' * 2000


def private_msg() -> IncomingMessage:
    return IncomingMessage(
        session=SESSION, message_id='1', sender_id='1000000001', sender_name='玩家',
        text='', raw_text='', is_group=False, mentioned_bot=False, event=None, proc=None,
        arrival_seq=1, sender_is_bot=False, memory_space_id='story:test')


def group_msg() -> IncomingMessage:
    return IncomingMessage(
        session=GROUP, message_id='2', sender_id='1000000001', sender_name='玩家',
        text='', raw_text='', is_group=True, mentioned_bot=False, event=None, proc=None,
        arrival_seq=2, sender_is_bot=False, memory_space_id='story:test')


class StageOnly:
    """只实现 stage_for 的替身：历史用例里就是这种，从来没实现 immersion_for。"""

    def __init__(self, stage):
        self._stage = stage

    def stage_for(self, msg):
        return self._stage


class Immersion:
    """关系服务替身：immersion_for 独立回报沉浸，stage_for 可以读不出来（返回 None）。"""

    def __init__(self, immersed=True, stage=None, raise_on_stage=False):
        self.immersed = immersed
        self._stage = stage
        self.raise_on_stage = raise_on_stage
        self.stage_calls = 0

    def stage_for(self, msg):
        self.stage_calls += 1
        if self.raise_on_stage:
            raise RuntimeError('store 读不出来')
        return self._stage

    def immersion_for(self, msg):
        return self.immersed


class ImmersionShrinkTest(unittest.TestCase):
    def renderer(self, relationship=None, **config) -> Renderer:
        r = Renderer({'max_reply_chars': 1000, **config})
        r.relationship = relationship
        return r

    def test_immersion_shrinks_even_when_the_stage_is_unreadable(self):
        """关系系统关掉时 stage_for 读不到阶段——沉浸照样要缩 15%（这正是旧实现的缺口）。"""
        rel = Immersion(immersed=True, stage=None)
        out = self.renderer(rel).render(BODY, private_msg())
        self.assertTrue(rel.stage_calls)
        self.assertEqual(len(out.text), int(1000 * 0.85) + 1)  # 850 字 + 省略号
        self.assertTrue(out.text.endswith('…'))

    def test_immersion_shrinks_even_when_reading_the_stage_explodes(self):
        """stage_for 抛异常也不影响收窄：两件事本来就互不依赖。"""
        out = self.renderer(Immersion(immersed=True, raise_on_stage=True)).render(BODY, private_msg())
        self.assertEqual(len(out.text), 851)

    def test_stage_widening_still_applies_before_the_shrink(self):
        """高阶好感放宽（×2）之后再缩 15%，顺序不能反。"""
        out = self.renderer(Immersion(immersed=True, stage=5)).render(BODY, private_msg())
        self.assertEqual(len(out.text), int(1000 * 2 * 0.85) + 1)

    def test_plain_chat_keeps_the_configured_cap(self):
        """immersion_for 说不沉浸就是日常聊天，不会走 850 那一档（保持原行为）。"""
        out = self.renderer(Immersion(immersed=False, stage=None)).render(BODY, private_msg())
        self.assertEqual(len(out.text), 1001)  # 1000 字 + 省略号，不是 850 档

    def test_plain_chat_still_widens_by_stage(self):
        """日常聊天的高阶好感放宽照旧生效（未被沉浸逻辑影响）：上限抬到 2000，正文刚好不截。"""
        out = self.renderer(Immersion(immersed=False, stage=5)).render(BODY, private_msg())
        self.assertEqual(len(out.text), 2000)

    def test_group_reply_is_never_shrunk(self):
        """沉浸只对私聊生效：群聊即使关系服务说沉浸也不缩。"""
        out = self.renderer(Immersion(immersed=True, stage=None)).render(BODY, group_msg())
        self.assertEqual(len(out.text), 1001)

    def test_no_relationship_service_keeps_the_original_cap(self):
        """独立用渲染器（没注入关系服务）时沿用原上限，不猜沉浸。"""
        out = self.renderer(None).render(BODY, private_msg())
        self.assertEqual(len(out.text), 1001)

    def test_relationship_stub_without_immersion_for_still_widens_by_stage(self):
        """替身没实现 immersion_for：放宽照旧生效（上限 2000），收窄跳过，绝不 AttributeError。"""
        out = self.renderer(StageOnly(5)).render(BODY, private_msg())
        self.assertEqual(len(out.text), 2000)

    def test_tiny_cap_never_rounds_down_to_zero(self):
        """用户把上限配成 1/2 时，缩完至少留 1 个字——不能变成只发一个省略号。"""
        for cap in (1, 2):
            with self.subTest(cap=cap):
                r = self.renderer(Immersion(immersed=True, stage=None), max_reply_chars=cap)
                out = r.render('你好呀', private_msg())
                self.assertIsNotNone(out)
                self.assertEqual(out.text, '你…')


if __name__ == '__main__':
    unittest.main()
