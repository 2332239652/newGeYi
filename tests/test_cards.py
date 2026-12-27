# -*- encoding: utf-8 -*-
"""图片卡片：数据模型、渲染器、发送与降级、与指令路由的集成。

核心承诺：**指令永远不会因为画图而失灵**——关了开关、要文字版、没装 Pillow、缺字体、画图报错、
适配器拒绝图片，每一种都退回文字；并且「指令名 文字」这个变体和原指令受同一套权限约束。
画图相关的测试在没有 Pillow / 中文字体的环境里自动跳过。
"""

from __future__ import annotations

import copy
import os
import re
import tempfile
import time
import types
import unittest
from pathlib import Path

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_cards_tests_'))

from newGeYi.config import get_state_dir  # noqa: E402
from newGeYi.presentation import card_renderer, card_sender  # noqa: E402
from newGeYi.presentation.cards import Card, Entry, Row, Section  # noqa: E402
from newGeYi.routing.command_table import ADMIN_MENU_DENY  # noqa: E402
from newGeYi.routing.commands import CommandRouter  # noqa: E402
from newGeYi.routing.commands_cards import row_from_line  # noqa: E402
from newGeYi.routing.gateway_status import status_data  # noqa: E402
from newGeYi.tests.test_gateway_failover import ask, build  # noqa: E402

CAN_DRAW = card_renderer.available()
needs_pillow = unittest.skipUnless(CAN_DRAW, '需要 Pillow 和中文字体')


def sample_card(entries: int = 3, text: str = '') -> Card:
    return Card('测试卡片', '副标题', [
        Section(title='渠道', note='一行说明', entries=[
            Entry(title='foo', left=str(i), subtitle='model-%d' % i, meta='优先级%d' % i, badges=[('正常', 'ok')])
            for i in range(1, entries + 1)]),
        Section(title='键值', rows=[Row('标签', '值', 'ok'), Row('另一个', '读取失败', 'bad')]),
        Section(title='记录', lines=['第一行', '第二行'], paragraph='一段正文。')], footer='页脚提示', text=text)


# ================================================================ 数据模型

class CardModelTest(unittest.TestCase):
    def test_text_is_the_commands_original_output_when_given(self):
        self.assertEqual('原来的文字', sample_card(text='原来的文字').to_text())

    def test_structural_fallback_text_contains_every_piece_of_content(self):
        text = sample_card().to_text()
        for word in ('测试卡片', '副标题', '渠道', '一行说明', 'foo', 'model-2', '优先级3', '正常', '标签: 值',
                     '读取失败', '第二行', '一段正文。', '页脚提示'):
            self.assertIn(word, text)

    def test_line_count_grows_with_content(self):
        self.assertLess(sample_card(2).line_count(), sample_card(20).line_count())


class RowParsingTest(unittest.TestCase):
    def test_label_value_line(self):
        self.assertEqual(Row('API Key', '已配置（5 个渠道）', 'ok'), row_from_line('API Key: 已配置（5 个渠道）'))

    def test_side_by_side_pairs_are_merged_into_one_row(self):
        row = row_from_line('私聊: 开 | 被动: 开 | 主动: 关')
        self.assertEqual('私聊 / 被动 / 主动', row.label)
        self.assertEqual('开 / 开 / 关', row.value)

    def test_tones(self):
        self.assertEqual('bad', row_from_line('记忆库: 读取失败').tone)
        self.assertEqual('warn', row_from_line('API Key: 3/5 个渠道已配置，缺 a、b').tone)
        self.assertEqual('ok', row_from_line('队列: 空闲').tone)
        self.assertEqual('', row_from_line('触发词: 歌伊').tone)

    def test_line_without_label_is_kept(self):
        self.assertEqual('一整句没有冒号的话', row_from_line('一整句没有冒号的话').value)


# ================================================================ 渲染器

@needs_pillow
class RendererTest(unittest.TestCase):
    def test_pop_palette_and_compact_layout(self):
        import io

        from PIL import Image
        ctx = card_renderer._Ctx()
        entries = [Entry('歌伊状态'), Entry('今日用量')]
        height = card_renderer._section_height
        self.assertEqual(height(ctx, Section(entries=entries)), height(ctx, Section(entries=entries[:1])))
        long = Entry('本群其他AI 添加 <QQ> <昵称> | 删除 <QQ> | 清空')
        self.assertGreater(height(ctx, Section(entries=[entries[0], long])), height(ctx, Section(entries=entries)))
        with Image.open(io.BytesIO(card_renderer.render(sample_card())[0])) as page:
            colors = {rgb for _, rgb in page.getcolors(page.width * page.height)}
            for color in ('FF6B6B', 'FFE66D', '4ECDC4', 'A78BFA', '1A1A1A'):
                self.assertIn(tuple(bytes.fromhex(color)), colors)

    def test_real_menus_fit_without_clipping(self):
        import io

        from PIL import Image

        from newGeYi.tests.test_menu_split import MenuSplitTest
        router = MenuSplitTest()._router(master=True, admin=True)
        for menu_fn, cap in ((router._card_menu, 1), (router._card_private_menu, 2), (router._card_admin_menu, 2)):
            card = menu_fn(None)
            self.assertLessEqual(len(card_renderer._paginate(card_renderer._Ctx(), card)), cap)
            for data in card_renderer.render(card):
                with Image.open(io.BytesIO(data)) as page:
                    self.assertLessEqual(page.height, card_renderer.MAX_PAGE_H)

    def test_renders_a_png_of_the_expected_width(self):
        pages = card_renderer.render(sample_card())
        self.assertEqual(1, len(pages))
        self.assertTrue(pages[0].startswith(b'\x89PNG'))
        import io

        from PIL import Image
        self.assertEqual(card_renderer.W, Image.open(io.BytesIO(pages[0])).width)

    def test_long_content_is_split_into_pages_in_order_without_losing_entries(self):
        ctx = card_renderer._Ctx()
        card = Card('长', '', [Section(title='条目', entries=[
            Entry(title='第%d条' % i, body='说明文字' * 8) for i in range(1, 41)])])
        pages = card_renderer._paginate(ctx, card)
        self.assertGreater(len(pages), 1)
        titles = [e.title for page in pages for sec in page for e in sec.entries]
        self.assertEqual(['第%d条' % i for i in range(1, 41)], titles)
        self.assertTrue(pages[1][0].title.endswith('（续）'))
        for page in pages:
            height = card_renderer.HEAD_H + sum(card_renderer._section_height(ctx, s) for s in page)
            self.assertLessEqual(height, card_renderer.MAX_PAGE_H)

    def test_page_count_is_capped_and_the_hint_goes_on_the_last_page(self):
        card = Card('超长', '', [Section(title='条目', entries=[
            Entry(title='第%d条' % i, body='说明文字' * 8) for i in range(1, 400)])])
        self.assertEqual(card_renderer.MAX_PAGES, len(card_renderer.render(card, more_hint='还有更多')))

    def test_every_page_is_a_valid_image(self):
        import io

        from PIL import Image
        entries = [Entry(title='x%d' % i, body='字' * 40) for i in range(60)]
        card = Card('分页', '', [Section(title='条目', entries=entries)])
        for data in card_renderer.render(card):
            Image.open(io.BytesIO(data)).load()

    def test_symbols_missing_from_the_main_font_fall_back_to_symbol_fonts(self):
        body = card_renderer._font('body', 14)
        for ch in '✅⚠🔕❌♥':
            font, _ = card_renderer._pick('body', 14, ch)
            self.assertIsNot(body, font, '%s 没有回退到符号字体，会显示成方块' % ch)
        for ch in '▲●中a':
            self.assertIs(body, card_renderer._pick('body', 14, ch)[0], ch)

    def test_wrapping_never_breaks_a_number_or_an_english_word(self):
        ctx = card_renderer._Ctx()
        text = '今日 token: 2,481,330（输入 2,362,888 + 输出 118,442｜缓存命中 878,000，37.2%）'
        for width in (260, 300, 340, 420):
            lines = ctx.wrap(text, 14, width, 'bold')
            self.assertTrue(any('37.2%' in line for line in lines), (width, lines))
            self.assertTrue(any('2,481,330' in line for line in lines), (width, lines))

    def test_a_single_overlong_word_is_still_wrapped(self):
        ctx = card_renderer._Ctx()
        lines = ctx.wrap('a' * 300, 14, 200)
        self.assertGreater(len(lines), 1)
        self.assertEqual('a' * 300, ''.join(lines))

    def test_missing_fonts_raise_card_unavailable(self):
        old_dirs = card_renderer.FONT_DIRS

        def clear():
            for fn in (card_renderer._font, card_renderer._covers, card_renderer._pick, card_renderer._char_w):
                fn.cache_clear()

        card_renderer.FONT_DIRS = ('/nonexistent/',)
        clear()
        try:
            self.assertFalse(card_renderer.available())
            with self.assertRaises(card_renderer.CardUnavailable):
                card_renderer.render(sample_card())
        finally:
            card_renderer.FONT_DIRS = old_dirs
            clear()
        self.assertTrue(card_renderer.available())


# ================================================================ 发送与降级

class _Runtime:
    def __init__(self, **cfg):
        self.config = {'card_image_enabled': True, **cfg}
        self.replies: list[str] = []
        self.accept = True

    def reply(self, msg, text):
        self.replies.append(text)
        return types.SimpleNamespace(accepted=self.accept, error='' if self.accept else 'rejected')


def cards_dir() -> Path:
    return get_state_dir() / card_sender.OUT_DIRNAME


class SenderTest(unittest.TestCase):
    def test_switch_off_sends_text(self):
        rt = _Runtime(card_image_enabled=False)
        self.assertFalse(card_sender.send_card(rt, None, sample_card(text='文字版')))
        self.assertEqual(['文字版'], rt.replies)

    def test_plain_request_sends_text_even_when_images_are_on(self):
        rt = _Runtime()
        self.assertFalse(card_sender.send_card(rt, None, sample_card(text='文字版'), plain=True))
        self.assertEqual(['文字版'], rt.replies)

    @needs_pillow
    def test_image_is_sent_as_a_cq_code_and_the_file_exists(self):
        rt = _Runtime()
        self.assertTrue(card_sender.send_card(rt, None, sample_card(text='文字版')))
        self.assertEqual(1, len(rt.replies))
        self.assertTrue(rt.replies[0].startswith('[CQ:image,file=file:///'), rt.replies[0])
        self.assertNotIn('OP:image', rt.replies[0])                      # 只有 CQ 码在两种消息模式下都能显示成图片
        self.assertTrue(any(cards_dir().glob('card_*.png')))

    @needs_pillow
    def test_multi_page_cards_send_one_image_per_page_in_order(self):
        rt = _Runtime()
        entries = [Entry(title='x%d' % i, body='字' * 40) for i in range(60)]
        card = Card('分页', '', [Section(title='条目', entries=entries)])
        self.assertTrue(card_sender.send_card(rt, None, card))
        self.assertGreater(len(rt.replies), 1)
        names = [r.rsplit('_', 1)[1] for r in rt.replies]
        self.assertEqual(sorted(names), names)                          # 页码递增 -> 发送顺序正确

    def test_render_errors_fall_back_to_text(self):
        old = card_sender.card_renderer.render
        card_sender.card_renderer.render = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
        try:
            rt = _Runtime()
            self.assertFalse(card_sender.send_card(rt, None, sample_card(text='文字版')))
            self.assertEqual(['文字版'], rt.replies)
        finally:
            card_sender.card_renderer.render = old

    def test_missing_pillow_or_fonts_fall_back_to_text(self):
        old = card_sender.card_renderer.render

        def unavailable(*a, **k):
            raise card_renderer.CardUnavailable('没有字体')

        card_sender.card_renderer.render = unavailable
        try:
            for _ in range(2):                                          # 第二次不再重复打日志，但仍要发文字
                rt = _Runtime()
                self.assertFalse(card_sender.send_card(rt, None, sample_card(text='文字版')))
                self.assertEqual(['文字版'], rt.replies)
        finally:
            card_sender.card_renderer.render = old

    @needs_pillow
    def test_adapter_rejecting_the_first_image_falls_back_to_text(self):
        rt = _Runtime()
        rt.accept = False
        self.assertFalse(card_sender.send_card(rt, None, sample_card(text='文字版')))
        self.assertEqual('文字版', rt.replies[-1])

    def test_old_image_files_are_cleaned_up(self):
        out = cards_dir()
        out.mkdir(parents=True, exist_ok=True)
        old = out / 'card_1_old_1.png'
        old.write_bytes(b'x')
        stamp = time.time() - card_sender.KEEP_SECONDS - 60
        os.utime(old, (stamp, stamp))
        fresh = out / 'card_9_new_1.png'
        fresh.write_bytes(b'x')
        card_sender._cleanup(out)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())


# ================================================================ 与指令路由的集成

CONFIG = {
    'triggers': ['歌伊'], 'worldbook_enabled': True, 'active_enabled': True, 'active_shadow': True,
    'memory_curator_enabled': True, 'image_enabled': True, 'voice_enabled': True, 'private_enabled': True,
    'sponsor_tier1_ids': [], 'sponsor_tier2_ids': [], 'card_image_enabled': True,
}


class _Perms:
    def __init__(self, master=False, admin=False):
        self.master, self.admin = master, admin

    def is_master(self, msg):
        return self.master

    def is_group_admin(self, msg):
        return self.admin


class _Session:
    target_id = '10001'

    def as_text(self):
        return 'h:qq:onebot:private:-:10001'


class _Msg:
    def __init__(self, text, is_group=False):
        self.text, self.is_group, self.sender_id = text, is_group, '10001'
        self.session = _Session()
        self.sender_is_bot = False


class _Store:
    def get_setting(self, key, default=None):
        return default


def make_runtime(master=False, admin=False, gateway=None, **cfg):
    runtime = _Runtime(**{**copy.deepcopy(CONFIG), **cfg})
    runtime.permissions = _Perms(master, admin)
    runtime.store = _Store()
    runtime.video_context = None
    runtime.gateway = gateway
    return runtime


def two_lane_gateway():
    front, _, _, _ = build(status=500)
    back, _, _, _ = build(status=500)
    for _ in range(3):                                                  # 打挂前几个渠道，让状态里有不可用的
        ask(front)
    return types.SimpleNamespace(foreground=front, background=back, current_summary=lambda: 'p1')


def run(text, **kw):
    runtime = make_runtime(**kw)
    handled = CommandRouter(runtime).try_handle(_Msg(text, kw.get('group', False)))
    return handled, runtime.replies


class RouterIntegrationTest(unittest.TestCase):
    @needs_pillow
    def test_card_commands_reply_with_an_image_by_default(self):
        handled, replies = run('渠道状态', master=True, gateway=two_lane_gateway())
        self.assertTrue(handled)
        self.assertTrue(replies[0].startswith('[CQ:image,file=file:///'), replies)
        handled, replies = run('歌伊菜单')
        self.assertTrue(replies[0].startswith('[CQ:image,file=file:///'), replies)

    def test_plain_suffix_gives_the_original_text(self):
        gateway = two_lane_gateway()
        for text in ('渠道状态 文字', '渠道状态文字', '渠道状态 文本', '渠道 状态 文字'):
            handled, replies = run(text, master=True, gateway=gateway)
            self.assertTrue(handled, text)
            self.assertIn('【前台对话渠道】', replies[0], text)
            self.assertNotIn('CQ:image', replies[0])
        handled, replies = run('歌伊菜单 文字')
        self.assertIn('--- 歌伊菜单', replies[0])

    def test_the_plain_variant_is_bound_by_the_same_permissions(self):
        """「渠道状态 文字」不能成为绕过权限的后门。"""
        handled, replies = run('渠道状态 文字', gateway=two_lane_gateway())
        self.assertEqual('这个只有骰主或主人能用哦~', replies[0])
        handled, replies = run('歌伊管理菜单 文字', group=True)
        self.assertEqual(ADMIN_MENU_DENY, replies[0])
        handled, replies = run('歌伊私聊菜单 文字', group=True)
        self.assertIn('私聊', replies[0])
        self.assertNotIn('旁白', replies[0])

    def test_switch_off_sends_text_for_every_card_command(self):
        handled, replies = run('歌伊菜单', card_image_enabled=False)
        self.assertIn('--- 歌伊菜单', replies[0])
        self.assertNotIn('CQ:image', replies[0])

    def test_channels_without_structured_data_fall_back_to_text(self):
        plain_gw = types.SimpleNamespace(
            foreground=types.SimpleNamespace(status_text=lambda: '前台文字'),
            background=types.SimpleNamespace(status_text=lambda: '后台文字'), current_summary=lambda: 'x')
        handled, replies = run('渠道状态', master=True, gateway=plain_gw)
        self.assertIn('前台文字', replies[0])
        self.assertNotIn('CQ:image', replies[0])

    def test_only_card_commands_get_the_plain_suffix(self):
        handled, _ = run('忘了我 文字')
        self.assertFalse(handled)                                       # 普通指令不认「文字」后缀，不会被误吃


class CardContentTest(unittest.TestCase):
    """图片版的内容不能比文字版少：状态类卡片从文字行解析而来，这里逐行核对。"""

    def router(self, **kw):
        return CommandRouter(make_runtime(**kw))

    def test_status_card_contains_every_text_line(self):
        router = self.router()
        lines = ['--- 歌伊状态 v1 ---', 'API Key: 已配置（5 个渠道）', '私聊: 开 | 被动: 开 | 主动: 关',
                 '队列: 空闲', '触发词: 歌伊']
        router._status_lines = lambda msg: lines
        card = router._card_status(None)
        self.assertEqual('\n'.join(lines), card.to_text())              # 降级文字 = 原文字，一字不差
        rows = card.sections[0].rows
        self.assertEqual(len(lines) - 1, len(rows))
        joined = ' '.join(r.label + ' ' + r.value for r in rows)
        for line in lines[1:]:
            for part in line.split(' | '):
                label, _, value = part.partition(': ')
                self.assertIn(value, joined, line)

    def test_usage_card_keeps_all_lines_and_labels_them(self):
        router = self.router()
        lines = ['今日合计 100 tokens（输入 80 + 输出 20）', '调用 3/999 次（成功 3 / 失败 0），输出 20/99 tokens',
                 '输入里缓存命中 10（12.5%）', '其中主动搭话触发 1 次', '按场景: 群聊 2 次 / 50 · 私聊 1 次 / 50',
                 '按用途: 被动 3次/100']
        router._usage_lines = lambda msg: lines
        card = router._card_usage(None)
        labels = [r.label for r in card.sections[0].rows]
        self.assertEqual(['今日合计', '调用次数', '缓存命中', '主动搭话', '按场景', '按用途'], labels)
        self.assertEqual('\n'.join(lines), card.to_text())

    def test_the_real_status_and_usage_text_still_come_from_the_same_lines(self):
        router = self.router()
        router._status_lines = lambda msg: ['--- 歌伊状态 ---', '队列: 空闲']
        self.assertEqual('--- 歌伊状态 ---\n队列: 空闲', router._cmd_status(None))
        router._usage_lines = lambda msg: ['今日合计 1 tokens']
        self.assertEqual('今日合计 1 tokens', router._cmd_usage(None))

    def test_menu_cards_list_exactly_the_commands_of_their_menu(self):
        router = self.router()
        for method, menu in ((router._card_menu, 'main'), (router._card_private_menu, 'private')):
            card = method(None)
            shown = {e.title for sec in card.sections for e in sec.entries}
            expected = {c.display() for c in router.registry.commands if c.menu == menu}
            self.assertEqual(expected, shown, menu)
        admin = router._card_admin_menu(None)
        self.assertEqual('当前状态', admin.sections[0].title)
        shown = {e.title for sec in admin.sections for e in sec.entries}
        self.assertEqual({c.display() for c in router.registry.commands if c.menu == 'admin'}, shown)

    def test_gateway_structured_status_agrees_with_its_text(self):
        """status_data 和 status_text 是同一份状态的两种写法，渠道数、当前、健康状况必须一致。"""
        gw = two_lane_gateway().foreground
        data, text = status_data(gw), gw.status_text()
        self.assertTrue(data['configured'])
        for row in data['rows']:
            self.assertIn(row['name'], text)
            self.assertIn(row['model'], text)
            self.assertEqual('不可用' in text.split(row['name'] + ' |')[1].split('\n')[0], not row['healthy'])
        # 渠道行形如「1. 名称 | …」；以日期开头的切换记录不算
        channel_lines = [line for line in text.splitlines() if re.match(r'\d+\. ', line)]
        self.assertEqual(['← 当前' in line for line in channel_lines], [row['current'] for row in data['rows']])

    def test_channel_card_marks_unhealthy_and_current_channels(self):
        router = self.router(gateway=two_lane_gateway())
        card = router._card_channels(None)
        self.assertIn('不可用', card.subtitle)
        front = card.sections[0]
        self.assertEqual('前台对话渠道', front.title)
        badge_texts = [text for e in front.entries for text, _ in e.badges]
        self.assertIn('不可用', badge_texts)
        self.assertEqual(1, badge_texts.count('当前'))
        self.assertTrue(card.to_text().startswith('【前台对话渠道】'))


MEMORY_TEXT = '\n'.join([
    '【歌伊的小本本 · 记忆档案】', '🌟 歌伊对你的私聊印象（3 天前更新，共 4 版）：', '  是个很认真的人，喜欢夜里聊天。',
    '📝 记住的事（共 2 条）：', '  1. 喜欢热可可', '  2. 养了一只橘猫', '💡 提示：发送「删除记忆 <序号>」可删除单条～'])
EPISODE_TEXT = '\n'.join([
    '【我的约定 · 当前会话/篇章 · 仅本人】', '12（未完成）：周六一起看日落', '9（已完成）：还书',
    '—— 待确认的提议（共 1 条，只显示最近 1 条）——', '15：下个月逛集市', '提议还不算数：要明确答应才成立。',
    '管理：删除约定 ID / 纠正约定 ID 内容'])
SPONSOR_TEXT = '\n'.join([
    '--- 赞助档位 ---', '一档：有效 2 人（额度 100）', '  · 10001（小明）  剩 23 天', '  · 10002  已到期 3 天',
    '二档：有效 0 人', '', '加/续：赞助加 <QQ>', '鸣谢文案: （未设置）'])


class ListCardTest(unittest.TestCase):
    def router(self):
        return CommandRouter(make_runtime())

    def test_memory_card_has_impression_facts_and_hint_and_keeps_the_text(self):
        router = self.router()
        router._cmd_view_my_memory = lambda msg: MEMORY_TEXT
        card = router._card_memory(None)
        self.assertEqual(MEMORY_TEXT, card.to_text())
        self.assertEqual('是个很认真的人，喜欢夜里聊天。', card.sections[0].paragraph)
        facts = card.sections[1].entries
        self.assertEqual([('1.', '喜欢热可可'), ('2.', '养了一只橘猫')], [(e.left, e.body) for e in facts])
        self.assertIn('删除记忆 <序号>', card.footer)

    def test_empty_states_stay_plain_text(self):
        router = self.router()
        router._cmd_view_my_memory = lambda msg: '唔……小本本上还是一片空白呢～'
        self.assertEqual('唔……小本本上还是一片空白呢～', router._card_memory(None))
        router._cmd_episode_list = lambda msg, kind: '【我的约定】当前会话和篇章暂无记录。'
        self.assertEqual('【我的约定】当前会话和篇章暂无记录。', router._card_episodes(None, 'commitment'))

    def test_commitment_card_groups_live_items_and_proposals(self):
        router = self.router()
        router._cmd_episode_list = lambda msg, kind: EPISODE_TEXT
        card = router._card_episodes(None, 'commitment')
        self.assertEqual(EPISODE_TEXT, card.to_text())
        self.assertEqual('我的约定', card.title)
        live, proposals = card.sections
        self.assertEqual(['ID 12（未完成）', 'ID 9（已完成）'], [e.title for e in live.entries])
        self.assertEqual('待确认的提议（共 1 条，只显示最近 1 条）', proposals.title)
        self.assertEqual(['ID 15'], [e.title for e in proposals.entries])
        self.assertIn('提议还不算数', proposals.lines[0])
        self.assertTrue(card.footer.startswith('管理：'))

    def test_sponsor_card_lists_every_member_under_their_tier(self):
        router = self.router()
        router._cmd_sponsor_list = lambda msg: SPONSOR_TEXT
        card = router._card_sponsors(None)
        self.assertEqual(SPONSOR_TEXT, card.to_text())
        first, second, notes = card.sections
        self.assertEqual('一档', first.title)
        members = [(e.title, e.aside) for e in first.entries]
        self.assertEqual([('10001（小明）', '剩 23 天'), ('10002', '已到期 3 天')], members)
        self.assertEqual([], second.entries)
        self.assertIn('赞助加', notes.paragraph)

    @needs_pillow
    def test_all_entry_forms_render(self):
        """表格式、标题+正文、纯正文、名字+说明四种条目形态都能画出来。"""
        card = Card('形态', '', [Section(title='全部', entries=[
            Entry(title='表格', left='1', subtitle='副', meta='小', badges=[('正常', 'ok')]),
            Entry(title='标题正文', body='正文' * 30), Entry(title='', left='1.', body='纯正文' * 30),
            Entry(title='名字', aside='说明文字')], lines=['行'], paragraph='段')])
        self.assertTrue(card_renderer.render(card)[0].startswith(b'\x89PNG'))

    def test_new_cards_are_wired_to_the_commands_and_support_the_plain_suffix(self):
        runtime = make_runtime(master=True)
        router = CommandRouter(runtime)
        router._cmd_view_my_memory = lambda msg: MEMORY_TEXT
        router._cmd_sponsor_list = lambda msg: SPONSOR_TEXT
        for text, expected in (('我的记忆 文字', '记忆档案'), ('赞助名单文字', '赞助档位')):
            runtime.replies.clear()
            self.assertTrue(router.try_handle(_Msg(text)), text)
            self.assertIn(expected, runtime.replies[0], text)
            self.assertNotIn('CQ:image', runtime.replies[0])


if __name__ == '__main__':
    unittest.main()
