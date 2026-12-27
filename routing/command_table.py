# -*- encoding: utf-8 -*-
"""指令登记表：普通用户、私聊玩法、群管指令（骰主指令在 command_table_admin.py）。

**新增或修改指令只改这里**：叫法、参数形式、谁能用、在哪用、一句话简介、出现在哪张菜单，一条登记全包。
规则与字段含义见 command_registry.py 的文档。写法约定：
- `names` 用 `|` 分隔，第一个是主叫法（菜单里显示），其余是别名（照常能用，菜单不列）；
- 一组「开/关」之类的孪生指令，只给第一条写 `menu`/`usage`，另一条不上菜单（菜单里合并成一个「xxx开/关」）；
- `summary` 是菜单里的一句话（简短）；`detail` 是「歌伊帮助 xxx」里的详细说明。都是写给用户看的：
  说清楚「会发生什么」，不写实现；**公开文案不写赞助档位和张数**（test_sponsor_tiers 会拦）。
"""

from __future__ import annotations

from .command_registry import FREE, GROUP, GROUP_ADMIN, ID, OPTIONAL, PRIVATE, Command
from .command_table_admin import ADMIN

IMMERSION_GROUP_DENY = '沉浸模式目前只支持私聊哦～想演一段只属于我们的故事，私聊我试试吧。'
# 注意：这是给玩家看的逐字文案，2026-11-17 由 lead 审核定稿，不要再润色。
GROUP_STORY_SWITCH_DENY = (
    '群里的剧情篇章是大家共用的，要群管或骰主才能开启、切换或暂停哦～想一个人开新篇章的话，可以私聊我试试。'
)
OTHER_AI_CMD = '本群其他AI'
AI_FILTER_CMD = 'ai过滤'
OTHER_AI_PRIVATE_HINT = f'「{OTHER_AI_CMD}」是群设置，请在群聊中使用。'
AI_FILTER_PRIVATE_HINT = f'「{AI_FILTER_CMD}」是群设置，请在群聊中使用。'
PRIVATE_MENU_IN_GROUP = '这些是私聊里的玩法，私聊我发「歌伊私聊菜单」就能看到啦～'
ADMIN_MENU_DENY = '这个菜单是群管和骰主用的哦～想看我能做什么，发「歌伊菜单」。'
NARRATOR_GROUP_DENY = IMMERSION_GROUP_DENY.replace('沉浸模式', '旁白')

# 三种陪聊模式的真实差别来自 runtime/private_turns.classify_private_turn：
#  - 任何模式下，明确的请求（「歌伊在吗」「帮我…」「你觉得呢」）都会回；
#  - 专注：只有被 @ / 叫名字 / 明确请求才回；
#  - 自然（默认）：按内容打分，提问、流露情绪（累、难过、想你…）、回答我刚问的问题时接话；
#  - 热情：门槛更低，在自然的基础上，稍长的话（18 字以上）或连着发了几句也接。「嗯」「好的」这类简短回应在各模式都不接。
COMPANION_MODES = {'热情': 'warm', '自然': 'natural', '专注': 'focused'}
COMPANION_LABEL = {value: key for key, value in COMPANION_MODES.items()}
COMPANION_INTRO = {
    'warm': '热情：你说得稍长、或者连着发了几句，我也会接话。',
    'natural': '自然（默认）：你提问、说心事、回答我刚问的问题时我会接；只回「嗯」「好的」我就不打扰了。',
    'focused': '专注：只有你叫我、@我、问我或请我帮忙时我才回，其余时候安静陪着。',
}
COMPANION_DETAIL = (
    '陪聊模式决定我在私聊里什么时候接话。发「陪聊模式 热情」「陪聊模式 自然」「陪聊模式 专注」切换：\n'
    + '\n'.join(COMPANION_INTRO[m] for m in ('warm', 'natural', 'focused'))
    + '\n（不管哪种模式，你叫我名字、请我帮忙时我都会回。）'
)


def C(cid: str, names: str, handler: str, **kw) -> Command:
    return Command(id=cid, names=tuple(names.split('|')), handler=handler, **kw)


IMAGE_STYLE_HELP = '1 高饱和、2 图鉴 09、3 社区 A、4 ask1、5 anmi1、6 强光影、7 动画画风。省略编号时用默认画风。'


STORY_GATE = {'group_who': GROUP_ADMIN, 'deny_text': GROUP_STORY_SWITCH_DENY}
IMMERSION = {'where': PRIVATE, 'wrong_place': IMMERSION_GROUP_DENY}
NARRATOR = {'where': PRIVATE, 'wrong_place': NARRATOR_GROUP_DENY}

# ---------------------------------------------------------------- 公开菜单：普通用户用得上的

MAIN: tuple[Command, ...] = (
    C('menu.main', '歌伊菜单', '_card_menu', card=True, summary='看我能做什么（这一页）'),
    C('menu.private', '歌伊私聊菜单|私聊菜单', '_card_private_menu', card=True, where=PRIVATE, wrong_place=PRIVATE_MENU_IN_GROUP,
      summary='私聊里更多的玩法：关系、剧情、沉浸、旁白、陪聊'),
    C('menu.admin', '歌伊管理菜单|管理菜单|管理员菜单|群管菜单', '_card_admin_menu', card=True, who=GROUP_ADMIN,
      deny_text=ADMIN_MENU_DENY, summary='群管和骰主的指令'),
    C('status.bot', '歌伊状态|查看状态', '_card_status', card=True, section='状态', menu='main', usage='歌伊状态',
      summary='看我现在的运行情况（渠道、记忆、今日用量）'),
    C('status.usage', '今日用量', '_card_usage', card=True, section='状态', menu='main', summary='看今天用了多少 token'),

    C('help', '歌伊帮助|指令帮助', '_cmd_help', args=OPTIONAL, usage='歌伊帮助 <指令或玩法名>', section='状态', menu='main',
      summary='查某条指令或某个玩法是做什么的',
      detail='发「歌伊帮助 名字」看详细说明，名字可以是指令（如「歌伊帮助 忘了我」）也可以是玩法（如「歌伊帮助 陪聊模式」'
             '「歌伊帮助 旁白」）。\n菜单：歌伊菜单（大家都能用的）、歌伊私聊菜单（私聊里的玩法）。'),

    C('memory.view', '我的记忆|查看记忆|歌伊看我', '_card_memory', card=True, section='个人记忆', menu='main',
      usage='我的记忆 / 查看记忆', summary='看我记住了你的哪些事（带序号，可以删）'),
    C('memory.delete', '删除记忆', '_cmd_delete_memory', args=ID, section='个人记忆', menu='main',
      usage='删除记忆 <序号>', summary='删掉我记住的某几条，序号用空格隔开，如「删除记忆 1 2 14」（序号在「我的记忆」里看）'),
    C('memory.forget', '忘了我', '_cmd_forget_me', bind=(False,), section='个人记忆', menu='main',
      summary='让我忘掉关于你的记忆（要再确认一次）',
      detail='先看清清除范围。私聊确认后会一并删除本会话的剧情存档。只想清理最近对话，可发「清空上下文」。'),
    C('memory.forget_confirm', '确认忘了我|确认忘记我', '_cmd_forget_me', bind=(True,),
      summary='确认忘掉你（配合「忘了我」）'),
    C('memory.remember', '记住', '_cmd_remember', args=FREE, legacy=True,
      summary='【已废除】显式「记住」会带来提示词注入风险，现在正常聊天我会自己记住；发它只会得到一句说明'),

    C('play.menu.sketch', '猜画菜单|你画我猜菜单|我画你猜菜单|歌伊猜画菜单|猜画帮助', '_card_play_menu', bind=('play.sketch',), card=True,
      summary='两分钟抢答，谁先猜中就把谁的名字写在揭晓图上',
      detail='直接发答案就能参与。「单车」和「自行车」都算对，也能猜表情。\n动图不方便看？发「猜画 文字」开一题文字谜语。'),
    C('play.sketch', '猜画|我画你猜|你画我猜|歌伊猜画|歌伊画我猜', '_cmd_sketch', bind=('start',), card=True,
      summary='发起一题，看笔迹猜东西。右上角是答案的字数。',
      detail='发「猜画」，看笔迹动起来。两分钟内直接发答案，谁都能猜。发「提示」换个画法，发「揭晓」看三张对照图，结束后可发「再来一题」。\n笔迹改编自 Google Quick, Draw! 数据集（CC BY 4.0）。'),
    C('play.sketch.hint', '猜画提示|提示|换个画法|再画一遍', '_cmd_sketch', bind=('hint',), card=True,
      usage='提示 / 猜画提示', summary='同一题换个画法，再给一句线索。每题能换两次。'),
    C('play.sketch.show', '猜画揭晓|揭晓|猜画答案|公布答案', '_cmd_sketch', bind=('show',), card=True,
      usage='揭晓 / 猜画揭晓', summary='结束本题，看看同一个东西的三种画法。'),
    C('play.sketch.next', '再来一题', '_cmd_sketch', bind=('next',), card=True,
      summary='猜中或揭晓后接着玩。超时了就重新发「猜画」。'),
    C('play.menu.pick', '帮我选菜单|弹珠菜单|弹珠帮选菜单|弹珠帮我选菜单|歌伊帮我选菜单|帮我选帮助', '_card_play_menu', bind=('play.pick',), card=True,
      summary='每个选项一颗球，先冲线的赢',
      detail='给我 2 到 5 个不同选项，每项最多 8 个字。\n用空格、顿号或「还是」分开。每次发起都会重跑。\n只想看结果？发「帮我选 火锅 烤肉 文字」。'),
    C('play.pick', '帮我选|歌伊帮我选|弹珠帮选', '_cmd_pick', args=OPTIONAL, card=True, accepts_reply=True,
      usage='帮我选 火锅 烤肉 寿司', summary='直接列出选项，看颜色和号码，动图最后公布结果。',
      detail='群友问「今晚吃火锅还是烤肉？」时，长按这条消息点回复，发「帮我选」就行。'),

    C('episode.events', '共同经历', '_card_episodes', card=True, bind=('event',), section='共同记忆', menu='main',
      summary='看我们一起做过的事'),
    C('episode.commitments', '我的约定', '_card_episodes', card=True, bind=('commitment',), section='共同记忆', menu='main',
      summary='看我们答应过彼此的事，哪些还没做'),
    C('episode.delete_event', '删除经历', '_cmd_episode_change', args=ID, bind=('删除', 'event'), section='共同记忆',
      menu='main', usage='删除经历/约定 <ID>', summary='删掉一条记错的经历或约定（ID 在列表里）'),
    C('episode.delete_commitment', '删除约定', '_cmd_episode_change', args=ID, bind=('删除', 'commitment')),
    C('episode.correct_event', '纠正经历', '_cmd_episode_change', args=OPTIONAL, bind=('纠正', 'event'),
      section='共同记忆', menu='main', usage='纠正经历/约定 <ID> <内容>', summary='把记错的经历或约定改成正确的说法'),
    C('episode.correct_commitment', '纠正约定', '_cmd_episode_change', args=OPTIONAL, bind=('纠正', 'commitment')),
    C('episode.complete', '完成约定', '_cmd_episode_change', args=ID, bind=('完成', 'commitment'), section='共同记忆',
      menu='main', usage='完成/取消约定 <ID>', summary='标记某个约定已经做完 / 不做了'),
    C('episode.cancel', '取消约定', '_cmd_episode_change', args=ID, bind=('取消', 'commitment')),

    C('alias.set', '叫我', '_cmd_alias_set', args=FREE, section='称呼', menu='main', usage='叫我 <名字>',
      summary='告诉我该怎么称呼你（群里私聊都用）'),
    C('alias.show', '我的称呼|叫我', '_cmd_alias_show', section='称呼', menu='main', summary='看我现在怎么叫你'),
    C('alias.reset', '称呼重置', '_cmd_alias_reset', section='称呼', menu='main', summary='恢复成默认称呼'),

    C('worldbook.status', '世界书状态', '_cmd_worldbook_status', section='世界书', menu='main',
      summary='看世界书（我的世界与设定）开没开'),
    C('story_mode.status', '剧情模式状态|剧情模式|探索模式|故事模式', '_cmd_story_mode_status', section='世界书', menu='main',
      summary='看「剧情模式」开没开',
      detail='剧情模式（也叫探索模式、故事模式）只管一件事：让我多检索几条世界书里的设定（单轮 3 条 → 6 条）。\n'
             '常驻的【人物档案】不受影响，它本来就一直在。\n'
             '它不建篇章、不动你正在演的剧情。开的时候每轮私聊按 1.2 倍扣额度，群里不受影响。\n'
             '发「剧情模式开」/「剧情模式关」切换（群里要群管或骰主，私聊自己说了算）。'
             '想真的开一段故事，用「沉浸模式开」。'),
    C('story_mode.on', '剧情模式开|开启剧情模式|进入剧情模式|探索模式开|开启探索模式|故事模式开|背景丰富', '_cmd_story_mode_toggle',
      bind=(True,), section='世界书', menu='main', usage='剧情模式开/关', **STORY_GATE,
      summary='开 / 关剧情模式：世界书多带几条设定（群里要群管或骰主）'),
    C('story_mode.off', '剧情模式关|关闭剧情模式|退出剧情模式|探索模式关|关闭探索模式|故事模式关|背景标准', '_cmd_story_mode_toggle',
      bind=(False,), **STORY_GATE),

    C('chat.personal_model', '歌伊模型', '_cmd_personal_model', args=OPTIONAL, seps=' :,',
      section='对话', menu='main', usage='歌伊模型 [编号/默认]',
      summary='有效赞助者可查看或设置个人聊天模型。',
      detail='只影响歌伊回复你的消息；不用时发「歌伊模型 默认」。'),
    C('image.selfie', '歌伊自拍|歌伊拍照|歌伊来张自拍|歌伊发张自拍|歌伊自拍照', '_cmd_image_draw', args=ID,
      bind=(True,), seps=' :,', section='生图', menu='main', usage='歌伊自拍 [画风编号]',
      summary='拍一张自拍。' + IMAGE_STYLE_HELP, detail='例如「歌伊自拍 1」。' + IMAGE_STYLE_HELP),
    C('image.draw', '歌伊画图|歌伊画|歌伊生图|歌伊来张图|歌伊发张图|歌伊拍张照', '_cmd_image_draw', args=OPTIONAL,
      bind=(False,), seps=' :,', section='生图', menu='main', usage='歌伊画图 [画风编号] <想看的画面>',
      summary='按你描述的画面画一张图。' + IMAGE_STYLE_HELP,
      detail='例如「歌伊画图 画风2 在窗边喝茶」，也兼容「歌伊画图 2 在窗边喝茶」。' + IMAGE_STYLE_HELP),
    C('image.outfit', '歌伊换装', '_cmd_image_outfit', args=OPTIONAL, seps=' :,', accepts_image=True,
      section='生图', menu='main', usage='歌伊换装 [想看的画面]', summary='发送服装图给歌伊换装',
      detail='发「歌伊换装 在湖边散步」，等提示后在当前会话发送一张衣服图，也可把指令和衣服图一起发。文字只写想看的画面。'),
    C('image.cancel', '取消自拍|取消画图|歌伊取消生图', '_cmd_image_cancel', section='生图', menu='main',
      summary='取消你在当前会话尚未发送的生图或换装。'),
    C('image.style', '歌伊画风', '_cmd_image_style', args=ID, bind=('choose',), section='生图', menu='main',
      usage='歌伊画风 [画风编号]', summary='查看或设置自己的默认生图画风。',
      detail='例如「歌伊画风 2」设默认；不带编号查看。单次指定的画风优先。' + IMAGE_STYLE_HELP),
    C('image.style.status', '歌伊画风状态', '_cmd_image_style', bind=('choose',)),
    C('image.style.reset', '歌伊画风重置', '_cmd_image_style', bind=('reset',), section='生图', menu='main',
      summary='恢复全局默认生图画风'),
    C('image.quota', '歌伊画图额度|歌伊生图额度|生图额度|画图额度（歌伊）', '_cmd_image_quota',
      section='生图', menu='main', summary='看这周还能让我画几张'),
    C('trigger.list', '查看触发词', '_cmd_trigger_list', section='维护', menu='admin',
      summary='看「叫我名字就会回」的触发词有哪些（任何人都能看，增删需要骰主）'),
)

# ---------------------------------------------------------------- 私聊菜单：私聊专用的玩法

PRIVATE_PLAY: tuple[Command, ...] = (
    C('relation.view', '关系|好感度', '_cmd_relation', section='关系', menu='private', usage='关系',
      summary='看我现在怎么看你（只给阶段和一句感受，不给分数）'),
    C('quota.my', '今日额度|我的额度|私聊额度|额度', '_cmd_my_quota', section='关系', menu='private', usage='今日额度',
      summary='看你今天私聊还能聊多少'),
    C('share.status', '群聊记忆状态|群聊记忆', '_cmd_share_status', section='记忆', menu='private',
      usage='群聊记忆开/关', summary='私聊里要不要带上我在群里记住的你的事',
      detail='默认情况下，私聊也可能用上我在群里记住的关于你的事。你可以单独决定：\n'
             '· 群聊记忆开：私聊里带上群里的事（跨场合更连贯）\n· 群聊记忆关：私聊和群聊分开，不带\n'
             '· 群聊记忆默认：取消你自己的设置，跟随默认\n· 群聊记忆：看你现在是哪种'),
    C('share.on', '群聊记忆开', '_cmd_share_toggle', bind=(True,), summary='私聊里也用上群里记住的事'),
    C('share.off', '群聊记忆关', '_cmd_share_toggle', bind=(False,), summary='私聊里不带群里的事'),
    C('share.default', '群聊记忆默认|群聊记忆跟随默认|群聊记忆重置', '_cmd_share_default',
      summary='取消你自己的设置，跟随全局默认'),
    C('context.clear', '清空上下文|清除上下文|重置上下文', '_cmd_clear_context_user', section='记忆', menu='private',
      summary='让我忘掉这段对话的上下文、重新开始（长期记忆不受影响）',
      detail='清空的只是「刚才聊到哪儿了」这段短期上下文，已经保存的长期记忆不受影响。群里只有群管或骰主能用。'),

    C('story.where', '共演状态|我的状态|现在什么模式', '_cmd_play_status', section='篇章', menu='private',
      summary='查看当前存档、背景、陪聊和资料范围。发「回日常」暂停共演', **IMMERSION),
    C('story.new', '新建剧情|开始共演', '_cmd_story_open_by', args=OPTIONAL, bind=(False,), section='篇章', menu='private',
      usage='新建剧情 <名称>', summary='开始共演并填写设定卡，也可发「开始共演 名称」', **STORY_GATE),
    C('story.chapters', '剧情篇章|我的剧情|篇章列表|看存档|存档列表', '_cmd_story_chapters', section='篇章', menu='private',
      summary='查看存档和编号，也可发「看存档」',
      detail='篇章＝一段单独记忆的剧情，由沉浸模式管理。在里面经历的事、做的约定都只记在这个篇章里，不会混进日常记忆。\n'
             '离开沉浸时（沉浸模式关、换篇章）会留下一份「小结」，用「剧情回顾」看；日常聊天里我把它当故事，不当现实。\n'
             '· 剧情篇章：看列表（带【沉浸】的是设定卡还在的篇章，【归档·待续接】是早先的普通篇章）\n'
             '· 沉浸模式开 <名称>：新开一篇并写设定卡\n· 续接剧情 <编号>：回到某篇（早先的普通篇章选中后续接就升成沉浸）\n'
             '· 重开剧情 <名称> / 剧情回顾 [编号] / 删除回顾 <编号>'),
    C('story.resume', '续接剧情|继续存档', '_cmd_story_open_by', args=ID, bind=(True,), section='篇章', menu='private',
      usage='续接剧情 <编号>', summary='按编号继续，也可发「继续存档 1」', **STORY_GATE),
    C('story.progress', '剧情进度', '_cmd_play_progress', args=OPTIONAL, section='篇章', menu='private',
      summary='记录物品、去向、待办，如「剧情进度 物品 黄铜钥匙」', **IMMERSION),
    C('story.fork', '剧情分支|从这里分支', '_cmd_play_branch', args=OPTIONAL, section='篇章', menu='private',
      summary='复制当前设定、进度、近期片段开新分支，原档保留', **IMMERSION),
    C('story.reopen', '重开剧情', '_cmd_story_open_by', args=OPTIONAL, bind=(False,), section='篇章', menu='private',
      usage='重开剧情 <名称>', summary='用同一个名字另开一篇新故事（原来那篇原样留着）', **STORY_GATE),
    C('story.recap', '剧情回顾|故事回顾', '_cmd_story_recap', args=OPTIONAL, section='篇章', menu='private',
      usage='剧情回顾 [编号]', summary='看某个沉浸篇章留给日常的「小结」'),
    C('story.recap_delete', '删除回顾', '_cmd_story_recap_delete', args=OPTIONAL, section='篇章', menu='private',
      usage='删除回顾 <编号>', summary='删掉某个篇章的小结，日常里我就不再提起它'),

    C('immersion.on', '沉浸模式开|开启沉浸模式|进入沉浸模式|沉浸开', '_cmd_immersion_entry', args=OPTIONAL, bind=('on',),
      section='沉浸', menu='private', usage='沉浸模式开/关', **IMMERSION,
      summary='开新篇或暂停共演。发「回日常」保留存档',
      detail='沉浸模式：你给自己一个设定（冒险家、猎人……），作为一个真正和我见面、同行、相处的人，和我共演一段故事。\n'
             '开启后会新开一个「沉浸篇章」并挂上设定卡，和日常聊天分开记忆；篇章里我按「共演」说话，亲密程度仍然看真实的好感阶段，'
             '共演是否计入好感，可发「沉浸状态」查看。故事演得太长（40 条回复或过了两天）我会提醒你歇一歇。\n'
             '· 沉浸模式开 [名称]：开始\n· 设定角色 / 设定场景 / 设定关系 / 设定约定（开场约定） 内容：写你的设定卡\n'
             '· 沉浸状态：看设定卡\n· 沉浸模式关：暂停回日常，篇章保留，随时「续接剧情」回来\n'
             '想让故事有人主持，可以配合「旁白」。'),
    C('immersion.off', '沉浸模式关|关闭沉浸模式|退出沉浸模式|沉浸关|回日常|返回日常|暂停共演|结束剧情|退出剧情', '_cmd_immersion_entry', args=OPTIONAL,
      bind=('off',), **IMMERSION, summary='暂停沉浸、回到日常聊天，篇章保留'),
    C('immersion.status', '沉浸状态|沉浸模式|沉浸设定|沉浸模式状态', '_cmd_immersion_entry', bind=('status',),
      section='沉浸', menu='private', **IMMERSION, summary='看你的设定卡和好感结算说明'),
    C('immersion.role', '设定角色', '_cmd_immersion_field', args=OPTIONAL, bind=('设定角色',), section='沉浸',
      menu='private', usage='设定角色/场景/关系/约定 <内容>', **IMMERSION,
      summary='写你的设定卡：你是谁 / 故事在哪 / 和我什么关系 / 约定了什么',
      detail='沉浸设定卡有四项：设定角色（你是谁）、设定场景（故事在哪）、设定关系（你和我是什么关系）、'
             '设定约定（开场的约定，比如「他只是来避雨的旅人」）。\n'
             '例如「设定角色 流浪的猎人，擅长弓箭」。只发「设定角色」会显示当前内容；写「设定角色 清除」可清掉。'
             '每一项字数有上限，超长会被拒绝而不是截断。'),
    C('immersion.scene', '设定场景', '_cmd_immersion_field', args=OPTIONAL, bind=('设定场景',), **IMMERSION),
    C('immersion.relation', '设定关系', '_cmd_immersion_field', args=OPTIONAL, bind=('设定关系',), **IMMERSION),
    C('immersion.promise', '设定约定', '_cmd_immersion_field', args=OPTIONAL, bind=('设定约定',), **IMMERSION),

    C('narrator.say', '旁白', '_cmd_narrator', args=OPTIONAL, section='旁白', menu='private',
      usage='旁白 <想发生什么> | 旁白 继续 | 旁白 重来 [方向]',
      summary='沉浸剧情里的「跑团主持人」，你指挥剧情往哪走', **NARRATOR,
      detail='旁白是沉浸剧情里的「跑团主持人」：你说想发生什么，旁白就写一小段场景把故事往前推，我再接着演。\n'
             '· 旁白 <想发生什么>：例如「旁白 我们坐运麦车去镜湖，傍晚到」（200 字以内）\n'
             '· 旁白 继续：没灵感时让旁白自己往下推进一步\n· 旁白 重来 [新方向]：撤回上一段并重写，不写方向就沿用上次的\n'
             '· 撤回旁白：撤回最近一段\n· 剧情摘要：看「故事至今」和当前场景\n'
             '每人每天次数有限（失败不计次，撤回不退次）。只能在私聊里、且正处在沉浸篇章时用。'),
    C('narrator.retract', '撤回旁白|旁白撤回|撤销旁白', '_cmd_narrator', bind=('撤回',), section='旁白', menu='private',
      **NARRATOR, summary='撤回最近一段旁白'),
    C('story.digest', '剧情摘要', '_cmd_story_digest', section='旁白', menu='private', **NARRATOR,
      summary='看「故事至今」的摘要和当前场景'),

    C('companion.mode', '陪聊模式', '_cmd_companion_mode', args=OPTIONAL, where=PRIVATE, section='陪聊', menu='private',
      usage='陪聊模式 热情/自然/专注', summary='决定我在私聊里什么时候接话（默认「自然」）', detail=COMPANION_DETAIL),
    C('companion.pause', '暂时安静', '_cmd_companion', bind=('pause',), where=PRIVATE, section='陪聊', menu='private',
      summary='我先安静陪着你，不主动接话（发「恢复陪聊」恢复）',
      detail='「暂时安静」之后，我不再主动接你的话，也不会主动私聊你（指令照常能用）。发「恢复陪聊」我再回来。'
             '这个设置只对当前这个私聊生效。'),
    C('companion.resume', '恢复陪聊', '_cmd_companion', bind=('resume',), where=PRIVATE),
    C('companion.status', '陪聊状态', '_cmd_companion', bind=('status',), where=PRIVATE, section='陪聊', menu='private',
      summary='看我现在是陪聊中还是安静，以及当前的陪聊模式'),
    C('private_active.allow', '主动私聊开|允许主动私聊', '_cmd_private_active_set', bind=('允许主动私聊',), where=PRIVATE,
      wrong_place='这个设置请在私聊里调整。', section='陪聊', menu='private', usage='主动私聊开/关',
      summary='好感到「心动」以上，我偶尔会主动找你（默认允许）',
      detail='好感度到「心动」及以上时，我偶尔会主动找你聊几句，也可能在你刚达成某个关系阶段后主动开启一段剧情。'
             '默认允许；嫌打扰就发「主动私聊关」，想再开发「主动私聊开」。发「暂时安静」期间我也不会主动找你。'),
    C('private_active.deny', '主动私聊关|关闭主动私聊', '_cmd_private_active_set', bind=('关闭主动私聊',), where=PRIVATE,
      wrong_place='这个设置请在私聊里调整。'),
    C('private_active.status', '主动私聊状态', '_cmd_private_active_set', bind=('主动私聊状态',), where=PRIVATE,
      wrong_place='这个设置请在私聊里调整。', section='陪聊', menu='private', summary='看主动私聊现在是允许还是关闭'),
)

# ---------------------------------------------------------------- 群管指令（群管或骰主）

GROUP_MANAGE: tuple[Command, ...] = (
    C('group.passive_on', '本群被动开', '_cmd_group_passive', bind=(True,), who=GROUP_ADMIN, section='本群', menu='admin',
      usage='本群被动开/关', summary='本群被点名（@我 / 叫我名字）时，我回不回复'),
    C('group.passive_off', '本群被动关', '_cmd_group_passive', bind=(False,), who=GROUP_ADMIN),
    C('group.active_on', '本群主动开', '_cmd_group_active', bind=(True,), who=GROUP_ADMIN, section='本群', menu='admin',
      usage='本群主动开/关', summary='本群里我要不要在没人叫我时偶尔自己插话'),
    C('group.active_off', '本群主动关', '_cmd_group_active', bind=(False,), who=GROUP_ADMIN),
    C('group.background_view', '查看群背景', '_cmd_group_background_view', who=GROUP_ADMIN, section='本群', menu='admin',
      summary='看给本群设置的背景说明'),
    C('group.background_set', '设置群背景', '_cmd_group_background_set', args=FREE, who=GROUP_ADMIN, section='本群',
      menu='admin', usage='设置群背景 <文本>', summary='告诉我这个群是干什么的、大家的关系，我会据此说话'),
    C('group.other_ai', OTHER_AI_CMD, '_cmd_group_other_ai', args=OPTIONAL, who=GROUP_ADMIN, where=GROUP,
      wrong_place=OTHER_AI_PRIVATE_HINT, section='本群', menu='admin',
      usage=OTHER_AI_CMD + ' 添加 <QQ> <昵称> | 删除 <QQ> | 列表 | 清空',
      summary='登记本群里的其他 AI（机器人）的 QQ 和昵称，避免和它们互相刷屏'),
    C('group.ai_filter', AI_FILTER_CMD, '_cmd_ai_filter', args=OPTIONAL, who=GROUP_ADMIN, where=GROUP,
      wrong_place=AI_FILTER_PRIVATE_HINT, section='本群', menu='admin', usage='ai过滤 高/低/关',
      summary='对本群登记的其他 AI 的发言怎么处理：高＝全拦，低＝限流，关＝只保留名单'),
)

COMMANDS: tuple[Command, ...] = MAIN + PRIVATE_PLAY + GROUP_MANAGE + ADMIN
