# -*- encoding: utf-8 -*-
"""「规则回声」型思考泄露（2026-11-22 骰主反馈）：识别、取台词、渲染层处理、runtime 重问。

样本全部取自线上 turns 表（gemini-3.8-flash / gemini-4-x）原文，去掉了无关内容；
另有数千条线上正常回复做过误报评估（0 误报，见 CHANGELOG v2.15.1）。
"""

from __future__ import annotations

import os
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_metaleak_import_'))

from newGeYi.models import IncomingMessage, ModelResult, SessionKey  # noqa: E402
from newGeYi.presentation.renderer import Renderer, detect_meta_leak, salvage_meta_leak  # noqa: E402

# 2026-11-22 12:38 大群：整段中文、一行、没有任何标记，最后才是台词
LEAK_INLINE = (
    '进化？这个词听起来像是小精灵升级了一样。 某群友 调侃「歌伊进化了」，回一句俏皮的吐槽/反问即可。 '
    '保持自然，30-50字，不当客服，不加多余空行，可以带个动作。 '
    '短句回应：「进化？说得人家像什么魔兽进阶了一样嘛……我明明一直都是这么聪明的呀～」加上表情包或语音？'
    '刚才没发过表情包，可以配一张。不发语音，语音需要克制。'
    '进化？听起来好像什么魔物进阶了一样……我明明一直都是这么聪明伶俐的好不好，某群友少把我说得跟刚破壳似的啦～'
)
FINAL_INLINE = '进化？听起来好像什么魔物进阶了一样……我明明一直都是这么聪明伶俐的好不好，某群友少把我说得跟刚破壳似的啦～'
# 11-17 私聊：规划行 + 台词
LEAK_LINES = (
    '带调侃，自称用我，称呼用道君，动作一个，无换行。\n'
    '情绪语音/立绘：不需要强行加立绘/语音，平淡日常即可。\n'
    '（眼睛一亮，一把把那张羊皮纸揭下来）好呀好呀！刚才在泉边我就觉得那些花开得正好呢，'
    '没想到还能换到饼干～不过先说好哦道君，甜饼干到时候要分我一半才行！走嘛，摘花去咯～'
)
FINAL_LINES = LEAK_LINES.split('\n')[-1]
# 11-21 大群：检查清单 + 台词
LEAK_CHECKLIST = ('检查要求： - 歌伊身份：修女，不要自称AI - 纯文本一段 - 没有违禁AI词 - 字数合适。'
                  '现在知道也不晚嘛～！所以从现在开始好好攒金币吧道君，不然明年五月底我们两个就只能干瞪眼看蜡烛咯～')
FINAL_CHECKLIST = '现在知道也不晚嘛～！所以从现在开始好好攒金币吧道君，不然明年五月底我们两个就只能干瞪眼看蜡烛咯～'
# 11-21 私聊：编号 + 粗体小标题的分析，最后「草拟」且把台词抄了两遍
DRAFT = '（轻轻点了点头，声音放得很轻）嗯……那时候地下室黑漆漆的，缩在角落里连呼吸都不敢用力……后来被教会收留之后其实已经好多了。'
LEAK_NUMBERED = (
    '1.  **用户输入分析**：\n*   用户问：「当初的怪物潮很可怕吧？」\n*   意图：继续深挖往事。\n'
    '2.  **拟定回复**：\n*   口吻控制：字数50~70字左右，单段不换行。\n*   草拟：\n' + DRAFT + DRAFT[:30] + '……'
)
# 不该误伤的正常回复（含「字」「即可」「动作」「保持」这类日常词）
NORMAL = [
    '（歪头）诶？真的假的',
    '哈哈，那当然啦～今天天气怪好的',
    '才不是客服呢！人家只是顺口回一句而已啦～',
    '这个字念「qiàn」啦，你记住就行～',
    '想要的话直接拿去即可。别客气啦。',
    '（点点头）嗯，保持这样就很好啦，我会一直在的～',
    '回一句？回什么呀……你先说你想听什么嘛',
    '字数不够的话就多写几句嘛，我又不会嫌你烦～',
    '长度约 40 字的短句。',
    '不换行的话看起来会很挤诶，要不要我分段？',
    '我觉得这样已经够了呀，立绘什么的不用那么多啦～',
]


class DetectTest(unittest.TestCase):
    def test_real_leaks_are_detected(self):
        for name, text in (('inline', LEAK_INLINE), ('lines', LEAK_LINES), ('checklist', LEAK_CHECKLIST),
                           ('numbered', LEAK_NUMBERED)):
            self.assertTrue(detect_meta_leak(text), name)

    def test_normal_replies_are_not_flagged(self):
        for text in NORMAL:
            self.assertEqual('', detect_meta_leak(text), text)

    def test_short_or_empty(self):
        self.assertEqual('', detect_meta_leak(''))
        self.assertEqual('', detect_meta_leak(None))
        self.assertEqual('', detect_meta_leak('不当客服'))      # 太短，当成普通说话

    def test_single_weak_group_is_not_enough(self):
        self.assertEqual('', detect_meta_leak('这次回一句俏皮话就行，你别担心啦～'))
        self.assertTrue(detect_meta_leak('这次回一句俏皮话即可。保持自然，30-50字就好。'))


class SalvageTest(unittest.TestCase):
    def test_takes_last_segment(self):
        self.assertEqual(FINAL_INLINE, salvage_meta_leak(LEAK_INLINE))
        self.assertEqual(FINAL_LINES, salvage_meta_leak(LEAK_LINES))
        self.assertEqual(FINAL_CHECKLIST, salvage_meta_leak(LEAK_CHECKLIST))

    def test_duplicated_draft_keeps_first_copy(self):
        out = salvage_meta_leak(LEAK_NUMBERED)
        self.assertTrue(out.startswith('（轻轻点了点头'), out)
        self.assertEqual(1, out.count('（轻轻点了点头'))
        self.assertFalse(detect_meta_leak(out))

    def test_outline_leftovers_are_not_kept(self):
        outline = ('赛博刀子：\n- 夸歌伊厉害\n歌伊的反应：\n- 长度约 40-60 字。一条一段。\n'
                   '- 是否发立绘？之前还没发过，可以来一个或者不发。先保持文字自然。\n'
                   '- 别长篇大论。不用 Markdown。那当然啦～（得意地昂了昂下巴）不过什么赛道不赛道的，听起来像要赛跑一样！')
        out = salvage_meta_leak(outline)
        self.assertTrue(out.startswith('那当然啦'), out)

    def test_nothing_after_the_meta_means_empty(self):
        self.assertEqual('', salvage_meta_leak('回一句俏皮的吐槽即可。保持自然，30-50字，不当客服。'))
        self.assertEqual('', salvage_meta_leak(''))

    def test_too_short_remainder_means_empty(self):
        self.assertEqual('', salvage_meta_leak('保持自然，30-50字，不当客服，不加多余空行。好。'))


class RenderTest(unittest.TestCase):
    def message(self):
        return IncomingMessage(
            session=SessionKey('h', 'qq', 'onebot', 'group', '-', '1'), message_id='1', sender_id='2',
            sender_name='测试', text='歌伊进化了', raw_text='', is_group=True, mentioned_bot=True,
            event=Mock(), proc=None, arrival_seq=1, sender_is_bot=False)

    def render(self, text, **config):
        renderer = Renderer(dict(config))
        renderer.store = Mock()
        with patch('newGeYi.presentation.renderer.mask_other_ai_names', side_effect=lambda value, *a, **k: value):
            return renderer.render(text, self.message())

    def test_leak_is_salvaged_not_sent_raw(self):
        out = self.render(LEAK_INLINE)
        self.assertIsNotNone(out)
        for artifact in ('即可', '不当客服', '30-50字', '语音需要克制', '短句回应'):
            self.assertNotIn(artifact, out.text)
        self.assertIn('魔物进阶', out.text)

    def test_unsalvageable_leak_is_dropped(self):
        self.assertIsNone(self.render('回一句俏皮的吐槽即可。保持自然，30-50字，不当客服。'))

    def test_guard_can_be_turned_off(self):
        out = self.render(LEAK_CHECKLIST, meta_leak_guard_enabled=False)
        self.assertIsNotNone(out)
        self.assertIn('检查要求', out.text)

    def test_normal_reply_passes_through(self):
        out = self.render('哈哈，那当然啦～今天天气怪好的')
        self.assertIn('天气怪好的', out.text)


class RetryTest(unittest.TestCase):
    """Runtime._retry_if_meta_leak：重问一次；开关/额度/失败都退回原输出。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_metaleak_')
        self.env = patch.dict(os.environ, GEYI_DATA_DIR=self.tmp.name)
        self.env.start()
        from newGeYi.runtime.app import Runtime
        self.rt = Runtime()
        self.rt.group_profile.allow = Mock(return_value=(True, 'ok'))
        self.hint_seen = []
        self.replies = []

        def ask(msg, kind, level, cfg):
            self.hint_seen.append(self.rt.prompt_builder.leak_hint.get(msg.session.as_text()))
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        self.rt._ask = Mock(side_effect=ask)
        session = SessionKey('h', 'qq', 'onebot', 'private', '-', '10001')
        self.msg = IncomingMessage(session=session, message_id='1', sender_id='10001', sender_name='测试',
                                   text='歌伊进化了', raw_text='', is_group=False, mentioned_bot=True,
                                   event=Mock(), proc=None, arrival_seq=1, sender_is_bot=False)
        self.result = ModelResult(ok=True, text=LEAK_INLINE, model='fixture')

    def tearDown(self):
        self.rt.store.close()
        self.env.stop()
        self.tmp.cleanup()

    def retry(self, text=LEAK_INLINE, **config):
        cfg = dict(self.rt.config)
        cfg.update(config)
        return self.rt._retry_if_meta_leak(self.msg, 'passive', cfg, 0, self.result, text)

    def good(self, text='哼，才不是什么进化呢～'):
        return (ModelResult(ok=True, text=text, model='fixture'), text, False)

    def test_clean_retry_replaces_the_answer(self):
        self.replies = [self.good()]
        out = self.retry()
        self.assertEqual('哼，才不是什么进化呢～', out[1])
        self.assertEqual([True], self.hint_seen)                       # 重问时带了提示
        self.assertNotIn(self.msg.session.as_text(), self.rt.prompt_builder.leak_hint)   # 用完即清

    def test_retry_still_leaking_keeps_original_for_renderer(self):
        self.replies = [self.good(LEAK_CHECKLIST)]
        self.assertIsNone(self.retry())

    def test_no_leak_means_no_extra_call(self):
        self.assertIsNone(self.retry(text='哈哈，那当然啦～今天天气怪好的'))
        self.rt._ask.assert_not_called()

    def test_switches(self):
        self.assertIsNone(self.retry(meta_leak_guard_enabled=False))
        self.assertIsNone(self.retry(leak_retry_enabled=False))
        self.rt._ask.assert_not_called()

    def test_quota_exhausted_skips_retry(self):
        self.rt.group_profile.allow = Mock(return_value=(False, 'full'))
        self.assertIsNone(self.retry())
        self.rt._ask.assert_not_called()

    def test_failures_fall_back(self):
        for reply in ((None, '', False), (ModelResult(ok=False, error_code='timeout'), '', False),
                      (ModelResult(ok=True, text=''), '', False), RuntimeError('boom')):
            self.replies = [reply]
            self.assertIsNone(self.retry())
            self.assertNotIn(self.msg.session.as_text(), self.rt.prompt_builder.leak_hint)

    def test_dropped_output_is_retried_and_rendered(self):
        # 渲染层丢了整条（这里用「写稿备忘」）→ 重问，拿到干净的就渲染出来
        memo = '风格：口语\n字数：30\n- 构思：吐槽一下'
        self.replies = [self.good('哼，才不是什么进化呢～')]
        out = self.rt._retry_if_dropped(self.msg, 'passive', dict(self.rt.config), 0, self.result, memo)
        self.assertEqual('哼，才不是什么进化呢～', out[1])
        self.assertIn('进化', out[3].text)
        self.assertEqual([True], self.hint_seen)

    def test_dropped_output_retry_still_dropped_or_disabled(self):
        memo = '风格：口语\n字数：30\n- 构思：吐槽一下'
        self.replies = [self.good(memo)]
        self.assertIsNone(self.rt._retry_if_dropped(self.msg, 'passive', dict(self.rt.config), 0, self.result, memo))
        cfg = dict(self.rt.config, leak_retry_enabled=False)
        self.assertIsNone(self.rt._retry_if_dropped(self.msg, 'passive', cfg, 0, self.result, memo))
        self.assertIsNone(self.rt._retry_if_dropped(self.msg, 'passive', dict(self.rt.config), 0, self.result, '  '))
        self.assertEqual(1, self.rt._ask.call_count)

    def test_hint_is_added_to_prompt_only_when_set(self):
        builder = self.rt.prompt_builder
        session = self.msg.session.as_text()
        plain = '\n'.join(m['content'] for m in builder.build(self.msg) if m['role'] == 'system')
        builder.leak_hint[session] = True
        hinted = '\n'.join(m['content'] for m in builder.build(self.msg) if m['role'] == 'system')
        builder.leak_hint.pop(session)
        self.assertNotIn('输出要求（重发）', plain)
        self.assertIn('输出要求（重发）', hinted)


if __name__ == '__main__':
    unittest.main()
