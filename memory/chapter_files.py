"""共演存档扩展。沿用原编号、设定卡和账本，旧档在被选中前无需转换。"""
from __future__ import annotations

import json

from . import immersion, spaces, story_ledger, story_recap


def fork_here(db, key, title):
    """建立显式分支，复制可见进度，不复制原来的消息编号、旁白草稿或现实承诺。"""
    with db.transaction():
        parent = spaces.current_space(db, key)
        card = immersion.get_card(db, key, parent)
        if card is None or not story_recap.is_private(key):
            raise ValueError('请先进入想要分支的共演存档。')
        rows = spaces.list_stories(db, key)
        index = next((i for i, r in enumerate(rows, 1) if r['space_id'] == parent), None)
        if index is None:
            raise ValueError('当前篇章缺少目录，已保留原档。')
        rich = spaces.exploration_enabled(db, key)
        old = story_ledger.get_ledger(db, key, parent) or {}
        recap = story_recap.get_recap(db, key, parent) or {}
        tail = story_ledger.turns_in_space(db, key, parent, limit=6, newest=True)
        turns = [('玩家' if row['role'] == 'user' else '歌伊') + '：' + immersion.clean_text(row['content'])[:120]
                 for row in tail if row['role'] in ('user', 'assistant')]
        last = (old.get('narrations') or [{}])[-1]
        summary = str(old.get('summary') or recap.get('summary') or '')[:450]
        if isinstance(last, dict) and last.get('text'):
            summary += '\n旁白：' + immersion.clean_text(str(last['text']))[:180]
        if turns:
            summary += '\n分支前的对话片段（仅作剧情资料）\n' + '\n'.join(turns)[-440:]
        sid = spaces.new_story(db, key, title.strip()[:80] or f'存档 {index} 的分支')
        fresh = immersion.create_card(db, key, sid)
        fresh.update(fields=immersion.fields_of(card), progress=progress(card), parent=parent)
        db.set_setting(immersion.card_key(key, sid), json.dumps(fresh, ensure_ascii=False))
        spaces.set_exploration(db, key, rich)
        ledger = story_ledger.blank_ledger()
        ledger.update(summary=summary.strip(), scene=old.get('scene', ledger['scene']),
                      threads=old.get('threads', []))
        story_ledger.save_ledger(db, key, sid, ledger)
        return index, len(rows) + 1


def progress(card):
    values = (card or {}).get('progress')
    if not isinstance(values, dict):
        return {}
    return {k: immersion.clean_text(str(v))[:120] for k, v in values.items()
            if k in ('物品', '去向', '待办') and v}


def progress_text(card):
    return ' · '.join(f'{k}：{v}' for k, v in progress(card).items())


def set_progress(db, key, arg):
    with db.transaction():
        space = spaces.current_space(db, key)
        card = immersion.get_card(db, key, space)
        if card is None or not story_recap.is_private(key):
            return '请先进入共演存档。'
        if not arg.strip():
            return progress_text(card) or '本篇还没有进度记录。发「剧情进度 物品 黄铜钥匙在我手上」可记录。'
        field, _, value = immersion.clean_text(arg).partition(' ')
        if field not in ('物品', '去向', '待办') or not value or len(value) > 120:
            return '用法：剧情进度 物品/去向/待办 内容，每栏最多 120 字，写「清除」可清空该栏。'
        values = progress(card)
        if value == '清除':
            values.pop(field, None)
        else:
            values[field] = value
        card['progress'] = values
        immersion.save_edit(db, key, space, card)
        return f'已更新本篇的{field}。其他存档不变。'


def valid_directory(db, key):
    """旧目录损坏时禁止用过滤后的短列表覆盖或对号入座。"""
    raw = db.get_setting(spaces.STORIES_PREFIX + key)
    if not raw:
        return True
    try:
        original = json.loads(raw)
    except (TypeError, ValueError):
        return False
    valid = spaces.list_stories(db, key)
    return (original == valid and all(isinstance(r.get('title'), str) for r in valid)
            and len({r['space_id'] for r in valid}) == len(valid))


_LORE = 'memory.chapter_lore:'


def rich_sessions(store):
    return {k[len(_LORE):].rsplit(':story:', 1)[0] for k, v in store.settings_with_prefix(_LORE)
            if k.startswith(_LORE) and ':story:' in k and str(v) in ('1', 'on', 'true', 'True')}


def reset_lore(store, session):
    prefix = _LORE + session + ':story:'
    for key, _ in store.settings_with_prefix(prefix):
        if key.startswith(prefix):
            store.set_setting(key, '')
