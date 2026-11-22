# -*- encoding: utf-8 -*-
"""赞助档位：把「谁赞助了、赞助到哪一档」收在一处。

为什么单独一个模块（2026-11-08）
--------------------------------
以前只有一份 `sponsor_ids` + 一个额度，表达不了两档赞助。更要紧的是：**不能把
同一套判断复制到四个地方**。现在需要读档位的至少有四处——

  1. `runtime/private_gate.py`：按档给私聊额度、按档免掉拥挤期收紧；
  2. `memory/curator.py`：二档的记忆不参与容量裁剪；
  3. `relationship/service.py`：二档的记忆召回条数有下限；
  4. `routing/commands.py`：状态/菜单里显示档位。

四处各写一遍 `if uid in cfg.get('sponsor_tier2_ids') or ...`，迟早会不一致，
而且改一档的规则要改四个文件。所以这里只放**纯函数**：只读 config，不碰数据库、
不碰运行时对象，谁都能直接 import 用，不需要接线。

档位约定
--------
**累计关系：2 档包含 1 档的全部权益。**

    0 = 普通用户
    1 = 「请歌伊吃一天饭」  6 元/月
    2 = 「帮歌伊租半个月房子」20 元/月

老配置里的 `sponsor_ids` 没有档位概念，统一按 **1 档** 处理——行为与 2.9.10 完全一致，
不需要迁移。默认三份名单都是空、两档额度也是 0，所以这个功能**默认全关**，不影响任何人。

到期（2026-11-21 起，按月计）
----------------------------
赞助有时限：配置里的 `sponsor_expiry` 是 `{QQ: 'YYYY-MM-DD'}`，日期是**最后一个有效日**（含当天，本地时区）。

- 过期**不删名单**，只是不再享受权益：所有判断（档位、额度、记忆保护、召回下限、内测、鸣谢）
  都经过 `tier_of`，它在过期时返回 0；续费直接加月数即可，名单与历史不丢；
- 没有到期记录的名单成员 = 长期有效（老配置与手工写入的人保持原样）；
- 现有赞助者统一记为迁移当天起一个月，见 `migrate_expiry`，只在加载时做一次；
- 加月数按日历月：1-31 加一个月落在月末（2-28/29），续费从「当前到期日」顺延，已过期的从今天起算；
- 命令与面板共用 `plan_member` / `plan_remove`，规则只写这一处。
"""

from __future__ import annotations

import calendar
import time
from datetime import date

# 两档的对外名字（状态、菜单、面板共用，别在别处再写一遍）
TIER_NAMES = {
    1: '一档·请歌伊吃一天饭',
    2: '二档·帮歌伊租半个月房子',
}

# 额度键：档位 → 配置键。加档位只改这张表。
_QUOTA_KEYS = {
    1: 'private_daily_quota_sponsor_tier1',
    2: 'private_daily_quota_sponsor_tier2',
}

# 名单键：档位 → 配置键
_ID_KEYS = {
    1: 'sponsor_tier1_ids',
    2: 'sponsor_tier2_ids',
}

# 没有档位概念的旧名单：一律当 1 档
_LEGACY_KEY = 'sponsor_ids'


def _num(config: dict, key: str, default: float = 0) -> float:
    try:
        return float(config.get(key, default) or 0)
    except (TypeError, ValueError):
        return float(default)


def id_set(config: dict, key: str) -> set:
    """读一份 QQ 号名单。只认列表/元组/集合，元素允许脏值（数字/None 混合），坏的忽略。

    为什么**不接受**裸字符串/裸数字：配置被手改坏时最常见的就是这个（`"sponsor_ids": "123"`），
    当成单元素列表处理会让"配置坏了"看起来像"配好了"，而这类静默误解最难排查。
    宁可返回空集，让人一眼看出没生效。
    """
    raw = config.get(key)
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(x).strip() for x in raw if str(x).strip()}


EXPIRY_KEY = 'sponsor_expiry'
MIGRATION_FLAG = 'sponsor_expiry_migrated'
# 现有赞助者的统一起算日与时长（2026-11-21 骰主定：11 月 14 日起一个月）
LEGACY_START = date(2026, 11, 14)
LEGACY_MONTHS = 1
MAX_MONTHS = 60


def add_months(day: date, months: int) -> date:
    """按日历月加减；目标月没有这一天就落在月末（1-31 + 1 个月 = 2-28/29）。"""
    index = day.year * 12 + (day.month - 1) + int(months)
    year, month = divmod(index, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def today_of(now: float | None = None) -> date:
    return date.fromtimestamp(time.time() if now is None else float(now))


def parse_day(value) -> date | None:
    """`YYYY-MM-DD` → date；格式不对返回 None（脏数据当没写，绝不猜）。"""
    text = str(value or '').strip()
    if len(text) != 10 or text[4] != '-' or text[7] != '-':
        return None
    try:
        return date(int(text[0:4]), int(text[5:7]), int(text[8:10]))
    except ValueError:
        return None


def expiry_map(config: dict) -> dict:
    """`{uid: date}`。只认字典；日期坏了的条目忽略（等于「没有到期记录」= 长期）。"""
    raw = config.get(EXPIRY_KEY)
    if not isinstance(raw, dict):
        return {}
    out = {}
    for uid, value in raw.items():
        day = parse_day(value)
        if day is not None and str(uid).strip():
            out[str(uid).strip()] = day
    return out


def expiry_of(config: dict, sender_id):
    return expiry_map(config).get(str(sender_id or '').strip())


def is_expired(config: dict, sender_id, now: float | None = None) -> bool:
    day = expiry_of(config, sender_id)
    return day is not None and today_of(now) > day


def raw_tier_of(config: dict, sender_id) -> int:
    """名单里的档位，**不看到期**（面板列表、续费用）。0 = 不在任何名单。"""
    uid = str(sender_id or '').strip()
    if not uid:
        return 0
    if uid in id_set(config, _ID_KEYS[2]):
        return 2
    if uid in id_set(config, _ID_KEYS[1]) or uid in id_set(config, _LEGACY_KEY):
        return 1
    return 0


def tier_of(config: dict, sender_id, now: float | None = None) -> int:
    """这个 QQ 现在在第几档。0 = 普通用户（含已到期）。

    `sender_id` 允许是任何东西（消息对象里偶尔是 int / None），一律转字符串再比。
    所有权益判断都从这里过，所以到期只需要在这一处生效。
    """
    tier = raw_tier_of(config, sender_id)
    if tier and is_expired(config, sender_id, now):
        return 0
    return tier


def is_sponsor(config: dict, sender_id) -> bool:
    return tier_of(config, sender_id) > 0


def all_members(config: dict) -> set:
    """三份名单的并集，**含已到期的**（面板列表、续费用）。"""
    out: set = set()
    for key in (_LEGACY_KEY, _ID_KEYS[1], _ID_KEYS[2]):
        out |= id_set(config, key)
    return out


def all_sponsors(config: dict, now: float | None = None) -> set:
    """当前有效的赞助者（已到期的不算）。"""
    return {uid for uid in all_members(config) if tier_of(config, uid, now) > 0}


def thanks_ids(config: dict) -> list:
    """菜单末尾鸣谢的名单顺序：二档在前、一档在后（二档累计包含一档）。

    去重后按号码排序，保证同一天两处输出**稳定**——菜单是会被人截图对比的，
    每次顺序都不一样会显得像随机抽人。
    """
    out: list = []
    for key in (_ID_KEYS[2], _ID_KEYS[1], _LEGACY_KEY):
        for uid in sorted(id_set(config, key)):
            if uid not in out and tier_of(config, uid) > 0:     # 到期的不再鸣谢
                out.append(uid)
    return out


def mask_id(uid: str) -> str:
    """把 QQ 号脱敏成 `2*****3952`，供公开菜单里的鸣谢使用。

    为什么菜单里不直接写号码：菜单是公开的（群里谁都能发），把支持者的 QQ 号
    原样印出来等于替他们公开账号。留首尾是为了本人能认出自己。
    """
    text = str(uid or '').strip()
    if not text:
        return ''
    if len(text) <= 5:
        return '*' * len(text)
    stars = max(2, len(text) - 5)
    return text[0] + '*' * stars + text[-4:]


def quota_for(config: dict, sender_id) -> float:
    """这个人的赞助额度（0 = 没设 / 不限）。

    读不到档位专属额度时回落旧键 `private_daily_quota_sponsor`——这样 2.9.10 的
    老配置（只写了旧键）在升级后仍然生效，不会突然把赞助者的额度打回 60。
    """
    tier = tier_of(config, sender_id)
    if not tier:
        return 0.0
    value = _num(config, _QUOTA_KEYS[tier], 0)
    if value <= 0:
        value = _num(config, 'private_daily_quota_sponsor', 0)
    return value


def memory_keep(config: dict, sender_id) -> bool:
    """记忆是否免裁剪 —— **只有二档**有。

    意义是「半年后回来，她手里关于你的东西还在」。不改她怎么说话，只保证
    容量兜底不会把赞助者的事实当垃圾挤掉。
    """
    if not config.get('sponsor_memory_keep', True):
        return False
    return tier_of(config, sender_id) >= 2


def protected_ids(config: dict) -> set:
    """记忆免裁剪的 QQ 名单，直接喂给 `SQLiteStore.trim_user_facts(protect_ids=...)`。

    开关关掉时返回空集，裁剪行为与从前完全一致。
    """
    if not config.get('sponsor_memory_keep', True):
        return set()
    # 到期的不再保护：他们的记忆回到普通容量规则（续费后只对之后的裁剪重新生效）
    return {uid for uid in id_set(config, _ID_KEYS[2]) if tier_of(config, uid) >= 2}


def fact_floor(config: dict, sender_id) -> int:
    """记忆召回条数的下限 —— 只有二档有，低于这个数就抬到下限。

    为什么只是「下限」而不是「加成」：`FACT_LIMIT_BY_STAGE` 是随关系阶段长上去的
    （陌生 2 条 → 特别的人 12 条），擅自乘系数会让陌生阶段显得很熟，破坏人设。
    抬一个下限只是「她记得住的条目多一点」，不改变关系阶段本身。
    """
    if tier_of(config, sender_id) < 2:
        return 0
    try:
        return max(0, int(config.get('sponsor_fact_floor', 8) or 0))
    except (TypeError, ValueError):
        return 0


def is_beta(config: dict, sender_id) -> bool:
    """内测优先：二档自动在内，另外还能手加 `beta_ids`（给帮忙测试的朋友）。"""
    uid = str(sender_id or '').strip()
    if uid and uid in id_set(config, 'beta_ids'):
        return True
    return tier_of(config, sender_id) >= 2


def tier_name(config: dict, sender_id) -> str:
    tier = tier_of(config, sender_id)
    return TIER_NAMES.get(tier, '')


# ==================== 到期管理（命令与面板共用）====================

def plan_member(config: dict, uid, tier=None, months=None, expiry=None, now: float | None = None) -> dict:
    """加人 / 续费 / 改档 / 设到期日，返回要写进配置的 `{键: 新值}`（不落盘，调用方负责保存）。

    - `tier`：1 / 2；缺省 = 保持原档，新人按 1 档；
    - `months`：可负（减月）。新人缺省按 1 个月；老人缺省只改档不动到期日。
      加月从「当前到期日」顺延（已过期、长期、新人则从今天起算）；减月从当前到期日往回减；
    - `expiry`（date）：直接指定到期日，优先于 `months`。
    同一个人只出现在一个档位名单里（档位累计，降档后旧权益不能还在）。
    """
    uid = str(uid or '').strip()
    if not uid.isdigit():
        raise ValueError('QQ 号必须是数字')
    if months is not None and not (-MAX_MONTHS <= int(months) <= MAX_MONTHS):
        raise ValueError('月数超出范围（±%d）' % MAX_MONTHS)
    today = today_of(now)
    current = raw_tier_of(config, uid)
    new_tier = 2 if (tier or current or 1) >= 2 else 1
    old_expiry = expiry_of(config, uid)

    new_expiry = old_expiry
    if expiry is not None:
        new_expiry = expiry
    else:
        n = months
        if n is None and not current:
            n = 1                                   # 新人缺省一个月
        if n is not None:
            if n >= 0:
                base = old_expiry if (old_expiry is not None and old_expiry >= today) else today
            else:
                base = old_expiry if old_expiry is not None else today
            new_expiry = add_months(base, int(n))

    changes: dict = {}
    for key in (_LEGACY_KEY, _ID_KEYS[1], _ID_KEYS[2]):
        members = id_set(config, key)
        if key == _ID_KEYS[new_tier]:
            members.add(uid)
        elif uid in members:
            members.discard(uid)
        else:
            continue
        changes[key] = sorted(members)
    table = {k: v.isoformat() for k, v in expiry_map(config).items()}
    if new_expiry is not None:
        table[uid] = new_expiry.isoformat()
    changes[EXPIRY_KEY] = table
    changes[MIGRATION_FLAG] = True       # 一旦走过命令/面板保存，就不再需要启动迁移
    return changes


def plan_remove(config: dict, uid) -> dict | None:
    """把一个人从全部名单和到期表里摘掉；不在名单里返回 None。"""
    uid = str(uid or '').strip()
    changes: dict = {}
    for key in (_LEGACY_KEY, _ID_KEYS[1], _ID_KEYS[2]):
        members = id_set(config, key)
        if uid in members:
            members.discard(uid)
            changes[key] = sorted(members)
    if not changes:
        return None
    table = {k: v.isoformat() for k, v in expiry_map(config).items() if k != uid}
    changes[EXPIRY_KEY] = table
    changes[MIGRATION_FLAG] = True       # 一旦走过命令/面板保存，就不再需要启动迁移
    return changes


def describe(config: dict, now: float | None = None) -> list:
    """全部名单成员的状态行（含已到期）：有效的在前，二档在前，号码为序。"""
    today = today_of(now)
    rows = []
    for uid in all_members(config):
        day = expiry_of(config, uid)
        if day is None:
            status, left = 'permanent', None
        elif today > day:
            status, left = 'expired', (day - today).days
        else:
            status, left = 'active', (day - today).days
        tier = raw_tier_of(config, uid)
        rows.append({'user_id': uid, 'tier': tier, 'tier_name': TIER_NAMES.get(tier, ''),
                     'expires': day.isoformat() if day else None, 'status': status, 'days_left': left})
    order = {'active': 0, 'permanent': 0, 'expired': 1}
    rows.sort(key=lambda r: (order[r['status']], -r['tier'], r['user_id']))
    return rows


def migrate_expiry(loaded: dict, merged: dict) -> dict:
    """一次性迁移：现有赞助者统一记为 11 月 14 日起一个月（到 12 月 14 日）。

    只在磁盘配置里没有 `sponsor_expiry_migrated` 时做，并把标记写进 merged，
    之后任何一次保存都会把它连同到期表一起落盘；已有到期记录的人不动。
    迁移后手工写进名单、没有到期记录的人仍是长期有效，不会被反复迁移。
    """
    if isinstance(loaded, dict) and loaded.get(MIGRATION_FLAG) is True:
        return merged
    table = {k: v.isoformat() for k, v in expiry_map(merged).items()}
    stamp = add_months(LEGACY_START, LEGACY_MONTHS).isoformat()
    for uid in all_members(merged):
        table.setdefault(uid, stamp)
    merged[EXPIRY_KEY] = table
    merged[MIGRATION_FLAG] = True
    return merged
