# -*- encoding: utf-8 -*-
"""指令登记表的契约测试：匹配规则、权限与适用范围、菜单/帮助与表的一致性。

为什么要有：指令系统出问题的表现通常不是报错，而是「菜单里写了但敲了没反应」「管理指令忘了限权限」
「有的指令能加空格有的不能」。这些都能在这里从结构上钉死——菜单、权限名单、帮助都从同一张表生成，
所以只要表本身合规，它们就不可能互相对不上。
"""

from __future__ import annotations

import copy
import os
import tempfile
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_cmdreg_tests_'))

from newGeYi.memory import immersion as immersion_mod  # noqa: E402
from newGeYi.routing import command_menus  # noqa: E402
from newGeYi.routing.command_registry import (  # noqa: E402
    FREE,
    ID,
    MASTER,
    NONE,
    NOT_HANDLED,
    OPTIONAL,
    Command,
    Registry,
    fold,
    squash,
)
from newGeYi.routing.command_table import COMMANDS, GROUP_STORY_SWITCH_DENY, IMMERSION_GROUP_DENY  # noqa: E402
from newGeYi.routing.commands import REGISTRY, CommandRouter  # noqa: E402

CONFIG = {
    'triggers': ['歌伊'], 'worldbook_enabled': True, 'active_enabled': True, 'active_shadow': True,
    'memory_curator_enabled': True, 'image_enabled': True, 'voice_enabled': True, 'private_enabled': True,
    'immersion_enabled': True, 'narrator_enabled': True, 'private_companion_mode': 'natural',
    'sponsor_tier1_ids': [], 'sponsor_tier2_ids': [],
}


class _Store:
    def __init__(self):
        self.data = {}

    def get_setting(self, key, default=None):
        return self.data.get(key, default)

    def set_setting(self, key, value):
        self.data[key] = value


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


class _Runtime:
    def __init__(self, master=False, admin=False):
        self.config = copy.deepcopy(CONFIG)
        self.store = _Store()
        self.permissions = _Perms(master, admin)
        self.replies = []
        self.gateway = None
        self.video_context = None

    def reply(self, msg, text):
        self.replies.append(text)


def make_router(master=False, admin=False, stubs=None):
    runtime = _Runtime(master, admin)
    router = CommandRouter(runtime)
    calls = []
    for name in stubs or ():
        setattr(router, name, (lambda n: lambda msg, *a, **k: calls.append((n, a)) or '<%s>' % n)(name))
    return router, runtime, calls


def send(text, *, master=False, admin=False, group=False, stubs=None):
    router, runtime, calls = make_router(master, admin, stubs)
    handled = router.try_handle(_Msg(text, group))
    return handled, '\n'.join(runtime.replies), calls, runtime


# ================================================================ 表本身

class TableIntegrityTest(unittest.TestCase):
    def test_every_handler_exists_on_the_router(self):
        for cmd in COMMANDS:
            self.assertTrue(callable(getattr(CommandRouter, cmd.handler, None)),
                            '指令 %s 登记的处理函数 %s 不存在' % (cmd.id, cmd.handler))

    def test_menu_commands_have_sections_and_are_not_legacy(self):
        for cmd in COMMANDS:
            if cmd.menu:
                self.assertIn(cmd.menu, ('main', 'private', 'admin'), cmd.id)
                self.assertTrue(cmd.section, '%s 上了菜单却没有分区' % cmd.id)
                self.assertFalse(cmd.legacy, '%s 是过时功能，不该上菜单' % cmd.id)

    def test_menus_show_every_menu_command(self):
        """菜单从表生成：表里标了上菜单的指令，一条都不会漏。"""
        for menu, render in (('main', command_menus.compact_lines), ('private', command_menus.rich_lines),
                             ('admin', command_menus.compact_lines)):
            text = '\n'.join(render(REGISTRY, menu))
            for cmd in COMMANDS:
                if cmd.menu == menu:
                    self.assertIn(cmd.display(), text, '%s 菜单少了 %s' % (menu, cmd.id))

    def test_every_menu_section_is_ordered_explicitly(self):
        """新增分区忘了写进显示顺序，菜单仍会显示（排最后），但应当补上顺序。"""
        for menu, order in command_menus.SECTIONS.items():
            used = {cmd.section for cmd in COMMANDS if cmd.menu == menu}
            self.assertEqual(set(), used - set(order), '%s 菜单有分区没写进 command_menus.SECTIONS' % menu)

    def test_immersion_field_commands_match_the_card_fields(self):
        names = {cmd.bind[0] for cmd in COMMANDS if cmd.handler == '_cmd_immersion_field'}
        self.assertEqual(set(immersion_mod.FIELD_COMMANDS), names)

    def test_public_copy_never_mentions_sponsor_tiers_or_counts(self):
        """骰主定的规矩：给普通用户看的文案不写赞助档位和张数。"""
        for cmd in COMMANDS:
            if cmd.who == 'everyone':
                text = cmd.summary + cmd.detail + cmd.usage
                for word in ('档位', '张数', '一档', '二档', '每日张'):
                    self.assertNotIn(word, text, '%s 的公开文案提到了 %s' % (cmd.id, word))

    def test_master_only_list_is_derived_from_the_table(self):
        router, _, _ = make_router()
        owner_texts = ('重载设定', '赞助加 1', '设置key abc', '切换渠道 x', '休眠开', '测试语音', '解除静默',
                       '语音开', '关系系统开', '主动观察')
        for text in owner_texts:
            self.assertTrue(router._is_owner_cmd(text), text)
        # 「重置上下文」已并入大家都能用的「清空上下文」（群里仍需群管/骰主），不再是仅骰主指令
        for text in ('歌伊菜单', '我的记忆', '叫我 小明', '本群被动开', '关系', '重置上下文'):
            self.assertFalse(router._is_owner_cmd(text), text)

    def test_duplicate_names_are_rejected_at_build_time(self):
        a = Command(id='a', names=('开关',), handler='h')
        b = Command(id='b', names=('开 关',), handler='h')            # 去掉空白后与 a 相同
        with self.assertRaises(ValueError):
            Registry([a, b])


# ================================================================ 统一的匹配规则

def mini(*commands):
    return Registry(commands)


class MatchingPolicyTest(unittest.TestCase):
    def match(self, registry, text, is_group=False):
        hit = registry.match(text, is_group=is_group)
        return None if hit is None else (hit.command.id, hit.arg)

    def test_no_arg_commands_ignore_whitespace_width_and_case(self):
        reg = mini(Command(id='x', names=('剧情模式开', 'AI开关'), handler='h'))
        for text in ('剧情模式开', '剧情模式 开', '剧情 模式开', '剧情模式　开', ' 剧情模式开 ', 'ai开关', 'ＡＩ 开关'):
            self.assertEqual(('x', ''), self.match(reg, text), text)
        self.assertIsNone(self.match(reg, '剧情模式开启'))
        self.assertIsNone(self.match(reg, '剧情模式开x'))

    def test_free_args_need_a_separator_so_chat_is_not_eaten(self):
        reg = mini(Command(id='alias', names=('叫我',), handler='h', args=FREE))
        for text in ('叫我 小明', '叫我：小明', '叫我:小明', '叫我　小明', '叫我  小明'):
            self.assertEqual(('alias', '小明'), self.match(reg, text), text)
        self.assertIsNone(self.match(reg, '叫我起床'))                  # 正常说话，不能被吃掉
        self.assertIsNone(self.match(reg, '叫我'))                      # FREE 必须带参数

    def test_optional_args_allow_the_bare_name(self):
        reg = mini(Command(id='m', names=('陪聊模式',), handler='h', args=OPTIONAL))
        self.assertEqual(('m', ''), self.match(reg, '陪聊模式'))
        self.assertEqual(('m', '热情'), self.match(reg, '陪聊模式 热情'))
        self.assertEqual(('m', '热情'), self.match(reg, '陪聊 模式：热情'))   # 名字内部的空白也容忍
        self.assertIsNone(self.match(reg, '陪聊模式热情'))

    def test_id_args_may_hug_the_name(self):
        reg = mini(Command(id='d', names=('删除记忆',), handler='h', args=ID))
        for text in ('删除记忆1', '删除记忆 1', '删除记忆：1', '删除记忆:1'):
            self.assertEqual(('d', '1'), self.match(reg, text), text)
        self.assertEqual(('d', ''), self.match(reg, '删除记忆'))
        self.assertIsNone(self.match(reg, '删除记忆啦'))

    def test_args_keep_the_users_original_characters(self):
        reg = mini(Command(id='alias', names=('叫我',), handler='h', args=FREE))
        self.assertEqual(('alias', 'Ａ君'), self.match(reg, '叫我：Ａ君'))   # 归一只用于识别指令名，参数取原文

    def test_per_command_separators(self):
        reg = mini(Command(id='img', names=('歌伊画图',), handler='h', args=OPTIONAL, seps=' :,'))
        self.assertEqual(('img', '夜景'), self.match(reg, '歌伊画图，夜景'))
        reg2 = mini(Command(id='x', names=('叫我',), handler='h', args=FREE))
        self.assertIsNone(self.match(reg2, '叫我，小明'))               # 默认不认逗号

    def test_longer_name_wins_and_user_vs_admin_forms_coexist(self):
        reg = mini(Command(id='user', names=('群聊记忆重置',), handler='h'),
                   Command(id='admin', names=('群聊记忆重置',), handler='h', args=FREE, who=MASTER),
                   Command(id='share', names=('群聊记忆',), handler='h'))
        self.assertEqual(('user', ''), self.match(reg, '群聊记忆重置'))
        self.assertEqual(('admin', '123'), self.match(reg, '群聊记忆重置 123'))
        self.assertEqual(('share', ''), self.match(reg, '群聊记忆'))

    def test_fold_keeps_indices_aligned(self):
        for text in ('叫我：小明', 'ＡＩ过滤', '…测试', '㈱x', 'İx'):
            self.assertEqual(len(text), len(fold(text)), text)
        self.assertEqual('剧情模式开', squash(' 剧情 模式　开 '))


# ================================================================ 权限与适用范围（真实的 CommandRouter）

class PermissionAndScopeTest(unittest.TestCase):
    def test_master_only_commands_are_denied_to_everyone_else(self):
        for text in ('重载设定', '赞助加 123', '好感度开', '休眠 关', '测试语音'):
            handled, reply, calls, _ = send(text, stubs=['_cmd_reload', '_cmd_sponsor_add', '_cmd_relation_admin',
                                                        '_cmd_sleep_toggle', '_cmd_voice_test'])
            self.assertTrue(handled, text)
            self.assertEqual('这个只有骰主或主人能用哦~', reply, text)
            self.assertEqual([], calls, '%s 没权限却执行了' % text)

    def test_master_runs_them(self):
        handled, reply, calls, _ = send('重载设定', master=True, stubs=['_cmd_reload'])
        self.assertTrue(handled)
        self.assertEqual([('_cmd_reload', ())], calls)

    def test_bare_word_of_an_arg_command_is_just_chat_for_non_masters(self):
        """「休眠时间」光一个词不带参数：普通人当作聊天，不回「只有骰主」。"""
        handled, reply, _, _ = send('休眠时间')
        self.assertFalse(handled)
        handled, reply, _, _ = send('休眠时间 23:30-07:00')
        self.assertTrue(handled)
        self.assertIn('骰主', reply)

    def test_group_admin_commands(self):
        stubs = ['_cmd_group_passive']
        handled, reply, calls, _ = send('本群被动开', group=True, stubs=stubs)
        self.assertEqual('这个只有骰主或主人能用哦~', reply)
        handled, reply, calls, _ = send('本群被动开', group=True, admin=True, stubs=stubs)
        self.assertEqual([('_cmd_group_passive', (True,))], calls)
        handled, reply, calls, _ = send('本群 被动 关', group=True, admin=True, stubs=stubs)   # 空格不敏感
        self.assertEqual([('_cmd_group_passive', (False,))], calls)

    def test_private_only_commands_are_ignored_in_groups_or_hinted(self):
        handled, reply, _, _ = send('陪聊模式 热情', group=True)
        self.assertFalse(handled)                                       # 没有 wrong_place：当作没这条指令
        handled, reply, _, _ = send('沉浸状态', group=True)
        self.assertEqual(IMMERSION_GROUP_DENY, reply)                   # 有 wrong_place：明确指路
        handled, reply, _, _ = send('歌伊私聊菜单', group=True)
        self.assertIn('私聊', reply)

    def test_group_only_commands_hint_in_private(self):
        handled, reply, _, _ = send('本群其他AI 列表', master=True)
        self.assertIn('请在群聊中使用', reply)

    def test_shared_story_switching_needs_admin_only_in_groups(self):
        stubs = ['_cmd_story_mode_toggle']
        handled, reply, calls, _ = send('剧情模式开', group=True, stubs=stubs)
        self.assertEqual(GROUP_STORY_SWITCH_DENY, reply)                # 逐字文案，不得改
        self.assertEqual([], calls)
        handled, reply, calls, _ = send('剧情模式开', group=False, stubs=stubs)    # 私聊是本人自己的空间
        self.assertEqual([('_cmd_story_mode_toggle', (True,))], calls)
        handled, reply, calls, _ = send('剧情模式 关', group=True, admin=True, stubs=stubs)
        self.assertEqual([('_cmd_story_mode_toggle', (False,))], calls)

    def test_handler_can_decline_with_not_handled(self):
        router, runtime, _ = make_router(stubs=[])
        router._cmd_trigger_list = lambda msg: NOT_HANDLED
        self.assertFalse(router.try_handle(_Msg('查看触发词')))
        self.assertEqual([], runtime.replies)

    def test_bots_are_not_treated_as_image_commands(self):
        router, runtime, _ = make_router()
        runtime.image_service = object()
        msg = _Msg('歌伊自拍')
        msg.sender_is_bot = True
        self.assertFalse(router.try_handle(msg))


class NamingConventionTest(unittest.TestCase):
    """命名规范（见 AGENTS.md「新增或修改指令」）：一个概念一个名字，开关统一叫「X开/关」。"""

    def test_primary_names_do_not_use_the_old_verb_first_style(self):
        for cmd in COMMANDS:
            self.assertFalse(cmd.names[0].startswith(('开启', '关闭', '进入', '退出')),
                             '%s 的主叫法 %r 应写成「X开/关」，「开启X」只能做隐藏别名' % (cmd.id, cmd.names[0]))

    def test_usage_placeholders_are_bracketed(self):
        """必填写成 <名称>、可选写成 [名称]，不要出现裸的「名称/编号/内容/ID」。"""
        import re
        for cmd in COMMANDS:
            bare = re.sub(r'<[^>]*>|\[[^\]]*\]', '', cmd.usage)
            for word in ('ID', '名称', '编号', '内容', '序号'):
                self.assertNotIn(word, bare, '%s 的用法 %r 里 %s 没有用 <> 或 [] 括起来' % (cmd.id, cmd.usage, word))

    def test_toggle_twins_are_named_x_on_off(self):
        """成对的开/关指令，两条的主叫法只差最后一个字。"""
        by_handler = {}
        for cmd in COMMANDS:
            # 「忘了我 / 确认忘了我」也是 True/False 绑定，但它是「确认」不是「开关」
            if cmd.bind in ((True,), (False,)) and cmd.args == NONE and cmd.handler != '_cmd_forget_me':
                by_handler.setdefault(cmd.handler, []).append(cmd)
        for pair in by_handler.values():
            for cmd in pair:
                self.assertTrue(cmd.names[0].endswith(('开', '关')),
                                '%s 的主叫法 %r 应以「开/关」结尾' % (cmd.id, cmd.names[0]))

    def test_renamed_commands_keep_every_old_name_working(self):
        """兼容承诺：改了规范叫法，老叫法（肌肉记忆）必须继续能用、权限不变。"""
        legacy = {
            '开启私聊': '_cmd_private', '关闭私聊': '_cmd_private', '私聊用量': '_cmd_private_usage',
            '主动搭话开': '_cmd_global_active', '主动搭话关': '_cmd_global_active',
            '搭话观察': '_cmd_active_observe', '搭话影子开': '_cmd_active_shadow', '搭话影子关': '_cmd_active_shadow',
            '好感度开': '_cmd_relation_admin_cmd', '好感度关': '_cmd_relation_admin_cmd',
            '好感度影子开': '_cmd_relation_admin_cmd', '好感度影子关': '_cmd_relation_admin_cmd',
            '开启表情包': '_cmd_emote_toggle', '关闭表情包': '_cmd_emote_toggle', '开启立绘': '_cmd_emote_toggle',
            '关闭立绘': '_cmd_emote_toggle', '立绘状态': '_cmd_emote_status', '立绘重载': '_cmd_emote_reload',
            '开启语音': '_cmd_voice_toggle', '关闭语音': '_cmd_voice_toggle', '.voice status': '_cmd_voice_status',
            '重置上下文': '_cmd_clear_context_user', '剧情模式': '_cmd_story_mode_status',
            '群聊记忆': '_cmd_share_status', '通知测试': '_cmd_test_notify', '歌伊面板': '_cmd_panel_url',
            '允许主动私聊': '_cmd_private_active_set', '关闭主动私聊': '_cmd_private_active_set',
        }
        for old, handler in legacy.items():
            hit = REGISTRY.match(old, is_group=False)
            self.assertIsNotNone(hit, '旧叫法失效：%s' % old)
            self.assertEqual(handler, hit.command.handler, old)

    def test_new_canonical_names_work_and_are_master_only_where_the_old_ones_were(self):
        canonical = ('私聊开', '私聊关', '全局主动开', '主动影子关', '主动观察', '关系系统开', '关系影子关', '表情包开',
                     '语音关')
        for text in canonical:
            handled, reply, _, _ = send(text)
            self.assertEqual('这个只有骰主或主人能用哦~', reply, text)


class WhitespaceEndToEndTest(unittest.TestCase):
    def test_toggle_forms_route_identically(self):
        for text in ('剧情模式开', '剧情模式 开', '开启剧情模式', '探索模式 开', '剧情模式：开'):
            handled, _, calls, _ = send(text, master=True, stubs=['_cmd_story_mode_toggle'])
            if text == '剧情模式：开':
                self.assertFalse(handled, text)          # 冒号只用于「指令名 + 参数」，开关类不带参数
                continue
            self.assertEqual([('_cmd_story_mode_toggle', (True,))], calls, text)

    def test_arg_commands_accept_space_or_colon(self):
        for text in ('叫我 小明', '叫我：小明', '叫我:小明'):
            _, _, calls, _ = send(text, stubs=['_cmd_alias_set'])
            self.assertEqual([('_cmd_alias_set', ('小明',))], calls, text)
        handled, _, calls, _ = send('叫我起床', stubs=['_cmd_alias_set'])
        self.assertFalse(handled)


# ================================================================ 陪聊模式与帮助

class CompanionAndHelpTest(unittest.TestCase):
    def test_bare_mode_command_explains_all_three_modes(self):
        _, reply, _, _ = send('陪聊模式')
        for word in ('热情', '自然', '专注', '默认'):
            self.assertIn(word, reply)

    def test_invalid_mode_gets_the_same_explanation(self):
        _, reply, _, runtime = send('陪聊模式 随便')
        self.assertIn('专注', reply)
        self.assertEqual({}, runtime.store.data)                        # 非法参数不改设置

    def test_valid_mode_is_saved_and_described(self):
        _, reply, _, runtime = send('陪聊模式 专注')
        self.assertIn('专注', reply)
        self.assertEqual(['focused'], list(runtime.store.data.values()))

    def test_status_shows_chinese_labels_not_internal_names(self):
        _, reply, _, _ = send('陪聊状态')
        self.assertIn('自然', reply)
        self.assertNotIn('natural', reply)

    def test_help_explains_a_command_and_a_whole_play(self):
        _, reply, _, _ = send('歌伊帮助 陪聊模式')
        self.assertIn('专注', reply)
        _, reply, _, _ = send('歌伊帮助 旁白')
        self.assertIn('撤回旁白', reply)
        _, reply, _, _ = send('歌伊帮助 陪聊')                           # 分区名：列出这个玩法下的指令
        self.assertIn('暂时安静', reply)

    def test_help_hides_master_commands_from_normal_users(self):
        _, reply, _, _ = send('歌伊帮助 设置key')
        self.assertIn('没找到', reply)
        _, reply, _, _ = send('歌伊帮助 设置key', master=True)
        self.assertIn('API Key', reply)

    def test_help_unknown_and_bare(self):
        _, reply, _, _ = send('歌伊帮助 不存在的东西')
        self.assertIn('没找到', reply)
        _, reply, _, _ = send('歌伊帮助')
        self.assertIn('歌伊菜单', reply)

    def test_help_answers_even_when_the_user_adds_arguments(self):
        _, reply, _, _ = send('歌伊帮助 陪聊模式 热情')
        self.assertIn('专注', reply)


class TypeSanityTest(unittest.TestCase):
    def test_none_commands_have_no_matcher_conflicts_with_args_kinds(self):
        kinds = {cmd.args for cmd in COMMANDS}
        self.assertTrue(kinds <= {NONE, FREE, OPTIONAL, ID})


if __name__ == '__main__':
    unittest.main()
