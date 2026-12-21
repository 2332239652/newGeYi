# -*- encoding: utf-8 -*-
"""私聊回应的闸门：触发词 / 防连发 / 每日限额。

为什么需要（2026-11-05 骰主反馈「私聊多了并发好像有点扛不住了」）：
- 私聊以前是「每一句都回」。调度器只有 6 个 worker，被一群人同时私聊时，
  每条消息都要排队 + 一次模型调用，延迟叠起来就表现为"她不说话了"。
- 群聊有 `group_quota` 兜着，私聊一个闸都没有——补上同样性质的三道：
  ① **触发词**：可以设成"只在叫到名字/触发词时才回"，其余消息只当没看见；
  ② **防连发**：同一个人两条回复之间留最小间隔，窗口内连刷直接丢；
  ③ **每日限额**：单人每天最多回几条 + 全体私聊每天最多回几条（后者才是真正管并发的）。

设计取舍
--------
- **丢弃，不排队**：队列里排着的消息等她有空了照样要花一次模型调用，
  挡不住并发，只会把延迟变成"突然回一句十分钟前的话"。
- **在提交前记账**（`commit`），队列满/提交失败时不扣额度：
  否则"队列满被丢"会把额度白吃掉，用户到的是一条都没回、额度却没了。
- 全部状态走 `settings` 表（和 group_profile 一致），重启不丢；
  跨天自动归零，不需要定时清理。

计数单位：**十分位整数**（2026-11-27）
--------------------------------------
剧情探索（世界书增量）模式下每次回复按 **1.2 条**计，普通回复 1 条，所以「已用」不再是整数。
内部一律用「十分位整数」存（普通 10、探索 12），因为浮点累加会出现 0.30000000000000004
这类漂移，而额度判断是 `已用 + 本次权重 <= 上限`，漂移一丁点就会多挡或少挡一条。

**回滚兼容**（重要）：旧键 `priv.use:<会话>` / `priv.gday` 仍然按 `YYYYMMDD:整数` 写，
值取十分位的整数部分（向下取整）。这样旧版本代码 `int(value)` 照样解析得出来，
回滚当天只会看到「比实际略少」的用量（不会凭空归零、更不会反过来把额度用光）。
精确值另存在 `priv.use10:<会话>` / `priv.gday10`；新代码优先读它，读不到（升级当天）
就把旧键的整数乘 10 当起点——升级与回滚两个方向都不丢账。
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time

from . import sponsors

logger = logging.getLogger('newGeYi.private_gate')

# 一次回复的权重，单位十分位：普通 1 条 = 10，剧情探索 1.2 条 = 12。
WEIGHT_NORMAL10 = 10
WEIGHT_EXPLORE10 = 12


def _today() -> str:
    return time.strftime('%Y%m%d')


def format_tenths(value10: int) -> str:
    """十分位整数 → 给人看的条数：整数不带小数点，12.6 这种保留一位。"""
    value = max(0, int(value10))
    if value % 10 == 0:
        return str(value // 10)
    return '%d.%d' % (value // 10, value % 10)


def _limit_tenths(limit: float) -> int:
    """限额（条）→ 十分位。<=0 表示不限，照旧返回 0。"""
    if limit <= 0:
        return 0
    return int(round(limit * 10))


def _counter_transaction(store):
    """额度读改写的事务边界；store 没有 transaction()（离线假表）时退化为直写。"""
    factory = getattr(store, 'transaction', None)
    if factory is None:
        logger.warning('store 没有 transaction()，额度记账不做事务保护')
        return contextlib.nullcontext()
    return factory()


class PrivateGate:
    """私聊三道闸。所有判断都是本地字符串/整数运算，0 延迟、0 调用。"""

    def __init__(self, store, config: dict):
        self.store = store
        self.config = config
        # 剧情探索开关的会话级读取（由 Runtime 注入，见 runtime/story_switch.py）。
        # 不注入时一律按普通 1 条计，旧调用方与测试行为不变。
        self.exploration_lookup = None
        # 「最后一次额度检查 → 入队 → 记账」必须是一段临界区：
        # 两个会话同时卡在额度边上时，若各自先查后写，就都会通过、一起超卖。
        self._quota_lock = threading.RLock()

    # ---------- 配置读取（都允许脏值） ----------
    def _num(self, key: str, default: float) -> float:
        try:
            return float(self.config.get(key, default) or 0)
        except (TypeError, ValueError):
            return float(default)

    def trigger_only(self) -> bool:
        return bool(self.config.get('private_trigger_only', False))

    def trigger_words(self) -> list[str]:
        words = list(self.config.get('triggers') or []) + \
            list(self.config.get('private_trigger_extra') or [])
        name = str(self.config.get('assistant_name') or '').strip()
        if name:
            words.append(name)
        out: list[str] = []
        for word in words:
            text = str(word).strip()
            if text and text not in out:      # 去重：triggers 和 assistant_name 常常是同一个词
                out.append(text)
        return out

    def hit_trigger(self, text: str) -> bool:
        body = str(text or '')
        return any(word in body for word in self.trigger_words())

    # ---------- 状态读写 ----------
    def _key(self, name: str, session_key: str) -> str:
        return 'priv.%s:%s' % (name, session_key)

    def _last_at(self, session_key: str) -> float:
        try:
            return float(self.store.get_setting(self._key('last', session_key)) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _burst(self, session_key: str) -> tuple[int, float]:
        """返回 (窗口内条数, 窗口起点)。存成 `count:start` 一行，省一次往返。"""
        raw = str(self.store.get_setting(self._key('burst', session_key)) or '')
        try:
            count, start = raw.split(':', 1)
            return int(count), float(start)
        except (ValueError, AttributeError):
            return 0, 0.0

    def _day_counter(self, key: str, today: str) -> int:
        raw = str(self.store.get_setting(key) or '')
        day, _, value = raw.partition(':')
        if day != today:
            return 0
        try:
            return int(value or 0)
        except ValueError:
            return 0

    def _legacy_key(self, kind: str, session_key: str = '') -> str:
        return self._key('use', session_key) if kind == 'user' else 'priv.gday'

    def _tenths_key(self, kind: str, session_key: str = '') -> str:
        return self._key('use10', session_key) if kind == 'user' else 'priv.gday10'

    def _counter10(self, kind: str, session_key: str = '', today: str | None = None) -> int:
        """读十分位计数，能把「同日回滚后旧版本加的整条」算回来。

        三种情形：
        1. 精确键是今天的 → 以它为准；
        2. 精确键缺失/隔天，但旧整数键是今天的 → 按整点换算（升级当天）；
        3. 精确键是今天的，但旧整数键更大（说明中途回滚跑过旧代码，它只加旧键）→
           把超出的整数条数按 10 补回精确值，避免升级回来时把那段用量抹掉。
        """
        today = today or _today()
        precise = 0
        raw = str(self.store.get_setting(self._tenths_key(kind, session_key)) or '')
        day, _, value = raw.partition(':')
        if day == today:
            try:
                precise = max(0, int(value or 0))
            except ValueError:
                precise = 0
        legacy = self._day_counter(self._legacy_key(kind, session_key), today) * 10
        if legacy <= 0:
            return precise
        if precise <= 0:
            return legacy
        floored = precise // 10
        if legacy // 10 > floored:
            return precise + (legacy - floored * 10)
        return precise

    def _write10(self, kind: str, session_key: str, day: str, value10: int) -> None:
        value10 = max(0, int(value10))
        self.store.set_setting(self._tenths_key(kind, session_key), '%s:%d' % (day, value10))
        # 旧键写整数部分：旧版本代码 int() 解析得到「不比实际多」的用量，回滚不会误挡。
        self.store.set_setting(self._legacy_key(kind, session_key), '%s:%d' % (day, value10 // 10))

    def used_today10(self, session_key: str) -> int:
        return self._counter10('user', session_key)

    def used_global10(self) -> int:
        return self._counter10('global')

    def used_today(self, session_key: str) -> int:
        """今日已用（整条，向下取整）。保留给面板/旧调用方的整型口径。"""
        return self.used_today10(session_key) // 10

    def used_today_global(self) -> int:
        return self.used_global10() // 10

    @contextlib.contextmanager
    def quota_guard(self):
        """把「检查额度 → 入队 → 记账」包成一段临界区。

        只包记账与入队判定，**不要**把发送/模型调用放进来——那是 I/O，
        会把所有私聊会话拖在同一个锁上。
        """
        with self._quota_lock:
            yield

    def run_gated(self, msg, submit) -> tuple[bool, str]:
        """在临界区里跑「算权重 → 检查 → 入队 → 记账」。

        `submit` 是真正把消息塞进队列的零参函数：返回 True 才记账，
        没进队列不扣额度（这是本项目一直以来的约定：不能白吃额度）。
        返回 `(是否已入队, 没入队的原因)`；原因 `'queue'` 表示闸门放行了但队列没收。
        """
        cost10 = self.cost10_for(msg)
        with self.quota_guard():
            allowed, why = self.allow(msg, cost10=cost10)
            if not allowed:
                return False, why
            if not submit():
                return False, 'queue'
            self.commit(msg.session.as_text(), cost10)
            return True, ''

    # ---------- 权重（剧情探索 1.2） ----------
    def exploration_by_key(self, session_key: str) -> bool:
        """这个会话现在是剧情探索模式吗（读不到就当没有，按普通计）。"""
        lookup = self.exploration_lookup
        if not callable(lookup):
            return False
        try:
            return bool(lookup(session_key))
        except Exception:  # noqa: BLE001 - 开关读不出来不能挡住回复
            logger.debug('读取剧情探索开关失败', exc_info=True)
            return False

    def exploration_on(self, msg) -> bool:
        """这一轮是不是剧情探索——优先用消息上冻结的值（整轮不变）。"""
        flag = getattr(msg, 'story_mode_enabled', None)
        if flag is not None:
            return bool(flag)
        try:
            return self.exploration_by_key(msg.session.as_text())
        except Exception:  # noqa: BLE001 - 没有 session 的消息按普通计
            return False

    def cost10_for(self, msg) -> int:
        """这一次回复要扣多少（十分位）：剧情探索 1.2 条，其余 1 条。

        调用方在**入口**算一次、把结果一路传到 `allow()` 与 `commit()`，
        这样同一次回复的两个动作永远用同一个权重（中途开关变了也不会扣出半条账）。
        被动回复用它（消息刚入站，`story_mode_enabled` 就是这一轮的真相）。
        """
        return WEIGHT_EXPLORE10 if self.exploration_on(msg) else WEIGHT_NORMAL10

    def cost10_by_key(self, session_key: str) -> int:
        """按会话**此刻**的开关算权重。

        主动搭话手里那条消息可能是半小时前入站的缓存，它身上的
        `story_mode_enabled` 早就过时了；真正要扣的额度得看现在开没开探索。
        """
        return WEIGHT_EXPLORE10 if self.exploration_by_key(session_key) else WEIGHT_NORMAL10

    # ---------- 判断 ----------
    def allow(self, msg, *, check_trigger: bool = True,
              cost10: int | None = None) -> tuple[bool, str]:
        """检查私聊限制。主动搭话没有对应的入站触发词，可略过该项。

        额度判断用 `已用 + 本次权重 <= 上限`：剧情探索按 1.2 条扣，
        所以「刚好卡在上限前」的那一轮也会被挡住，不会出现 5.5/5 这种超卖。
        `cost10` 由调用方冻结后传入；不传就按这条消息自己判（旧调用方兼容）。
        """
        session_key = msg.session.as_text()

        # ① 触发词模式：没叫她就只当没看见（消息仍会进记忆缓冲，她知道你在说啥）
        if check_trigger and self.trigger_only() and not (getattr(msg, 'mentioned_bot', False)
                                                          or self.hit_trigger(getattr(msg, 'text', ''))):
            return False, 'trigger'

        # ② 防连发：两条回复之间留最小间隔
        min_interval = self._num('private_min_interval', 0)
        if min_interval > 0:
            last = self._last_at(session_key)
            if last and (time.time() - last) < min_interval:
                return False, 'interval'

        # ③ 防连发：窗口内条数超限（刷屏/连续追问）
        window = self._num('private_burst_window', 0)
        burst_max = self._num('private_burst_max', 0)
        if window > 0 and burst_max > 0:
            count, start = self._burst(session_key)
            if time.time() - start <= window and count >= burst_max:
                return False, 'burst'

        cost = max(0, int(cost10)) if cost10 is not None else self.cost10_for(msg)

        # ④ 单人每日限额。2026-11-07 起分两段：
        #   平时按 private_daily_quota；全局用量超过「总量×squeeze_at」之后，
        #   单人上限临时压到 private_quota_squeeze —— 保证晚来的人也还有得聊。
        #   为什么要这样：11-06 实测 12 个人 317 条，前两名吃掉 50.5%，
        #   全局限额一打满，后面来的人一条都排不上（不是总量不够，是分配不均）。
        uid = getattr(msg, 'sender_id', '')
        user_limit10 = _limit_tenths(self._effective_user_quota(uid))
        if user_limit10 > 0 and self.used_today10(session_key) + cost > user_limit10:
            return False, 'quota_user'

        # ⑤ 全体私聊每日限额（真正管并发的那个闸）
        #   2026-11-11：**两档赞助者不受全局限额约束**。爱发电承诺写的是
        #   「全员挤爆的时段对你不再收紧」，只在单人额度上免收紧是不够的——
        #   全局 400 一打满，赞助者照样一条都排不上，承诺就成了空话。
        global_limit10 = _limit_tenths(self._num('private_daily_quota_global', 0))
        if (global_limit10 > 0 and self.used_global10() + cost > global_limit10
                and not self.is_sponsor(uid)):
            return False, 'quota_global'
        return True, ''

    def squeezed(self) -> bool:
        """现在是不是处在「拥挤收紧」状态（全局用量过了阈值）。"""
        global_quota = self._num('private_daily_quota_global', 0)
        squeeze_at = self._num('private_quota_squeeze_at', 0)
        squeeze = self._num('private_quota_squeeze', 0)
        if global_quota <= 0 or squeeze <= 0 or not 0 < squeeze_at <= 1:
            return False
        return self.used_global10() >= _limit_tenths(global_quota) * squeeze_at

    def sponsor_ids(self) -> set:
        """全部支持者（两档 + 旧名单的并集），只用于「是不是赞助者」这类粗判断。

        档位判定一律走 `sponsors.tier_of`，别在这里再写一遍名单比较。
        """
        return sponsors.all_sponsors(self.config)

    def is_sponsor(self, sender_id: str) -> bool:
        return sponsors.is_sponsor(self.config, sender_id)

    def sponsor_tier(self, sender_id: str) -> int:
        return sponsors.tier_of(self.config, sender_id)

    def _effective_user_quota(self, sender_id: str = '') -> float:
        """当前生效的单人上限。0 表示不限。

        赞助者走 `sponsors.quota_for()`（两档各有一个额度键），而且**不受拥挤期收紧影响**——
        人家赞助是为了稳定，不能一挤就被压到 35。

        2026-11-08 分档后这里只负责「两档都是赞助、都免收紧」，具体额度归 sponsors.py，
        免得一个额度规则散在两个文件里。
        """
        quota = self._num('private_daily_quota', 0)
        sponsor_quota = sponsors.quota_for(self.config, sender_id)
        if sponsor_quota > 0:
            return max(quota, sponsor_quota)
        if quota <= 0:
            return 0
        if self.squeezed():
            return min(quota, self._num('private_quota_squeeze', 0))
        return quota

    def commit(self, session_key: str, cost10: int | None = None) -> None:
        """真正排进队列之后才记账（提交失败不扣额度）。

        `cost10` 是这一次回复的权重（十分位）：普通 10、剧情探索 12。
        调用方把 `allow()` 用的同一个值传进来；不传（旧调用方/测试）按普通 1 条计，
        行为与以前一模一样。
        """
        cost = WEIGHT_NORMAL10 if cost10 is None else max(0, int(cost10))
        now = time.time()
        try:
            self.store.set_setting(self._key('last', session_key), str(now))
            window = self._num('private_burst_window', 0)
            count, start = self._burst(session_key)
            if window <= 0 or now - start > window:
                count, start = 0, now
            self.store.set_setting(self._key('burst', session_key), '%d:%.0f' % (count + 1, start))
        except Exception:  # noqa: BLE001 - 记账失败不能挡住回复
            logger.exception('私聊闸门记账失败（连发）')

        try:
            # 单人 + 全局两个计数放在同一个 SQLite 事务里：全局计数所有人共用，
            # 读改写若不在一个事务内，两个人同时 commit 时后写的会把前一个的一条抹掉。
            with _counter_transaction(self.store):
                day = _today()  # 等到写锁后取一次日期，所有读写使用同一天。
                used10 = self._counter10('user', session_key, day)
                global10 = self._counter10('global', today=day)
                self._write10('user', session_key, day, used10 + cost)
                self._write10('global', '', day, global10 + cost)
        except Exception:  # noqa: BLE001
            logger.exception('私聊闸门记账失败（额度）')

    def reset(self, session_key: str = '') -> None:
        """清掉状态（换天/手动重置用）。不传 session 就只清全局计数。"""
        try:
            with self.quota_guard(), _counter_transaction(self.store):
                if session_key:
                    for name in ('use', 'use10', 'last', 'burst'):
                        self.store.set_setting(self._key(name, session_key), '')
                    return
                self.store.set_setting('priv.gday', '')
                self.store.set_setting('priv.gday10', '')
        except Exception:  # noqa: BLE001
            logger.exception('私聊闸门重置失败')

    def user_usage_text(self, session_key: str) -> str:
        """给**用户自己**看的今日额度（不含全体用量，别把服务器负载摊给所有人）。

        2026-11-10 骰主反馈："大家希望私信可以查看今日额度次数"。
        以前只有骰主的「私聊用量」能看到，普通用户被限额挡住时完全不知道为什么没回。
        """
        uid = str(session_key).rsplit(':', 1)[-1] if session_key else ''
        used10 = self.used_today10(session_key)
        quota = self._effective_user_quota(uid)
        quota10 = _limit_tenths(quota)
        tier = self.sponsor_tier(uid)
        exploring = self.exploration_by_key(session_key)
        lines = ['【今日私聊额度】']
        if quota10 > 0:
            left10 = max(0, quota10 - used10)
            # 「还能聊几条」按当前权重换算成**实际能回的条数**：
            # 剩下 0.8 条的额度是回不了一句话的，写成「还能聊 0.8 条」只会让人以为还能聊。
            per_reply10 = WEIGHT_EXPLORE10 if exploring else WEIGHT_NORMAL10
            left_replies = left10 // per_reply10
            lines.append('已用 %s / %s 条，今天还能聊 %d 条'
                         % (format_tenths(used10), format_tenths(quota10), left_replies))
            if tier:
                lines.append('（赞助者·%s：每天 %s 条，拥挤期也不收紧）'
                             % (sponsors.TIER_NAMES.get(tier, '档位未知'),
                                format_tenths(quota10)))
            elif self.squeezed():
                lines.append('（现在人多，单人额度临时收紧到 %s 条）' % format_tenths(quota10))
            else:
                lines.append('（每天 0 点重置）')
            if left10 <= 0 or left10 < per_reply10:
                lines.append('今天聊得够多啦，先省点 token，明天 0 点再继续～')
        else:
            lines.append('目前没有设置每日上限，放心聊就好～')
        if exploring:
            lines.append('（剧情探索中：每次回复按 1.2 条计）')
        if self.trigger_only():
            lines.append('（现在是触发词模式：叫我名字才会应～）')
        return '\n'.join(lines)

    def usage_text(self, session_key: str = '') -> str:
        """给面板/命令看的一行摘要。"""
        lines = []
        uid = str(session_key).rsplit(':', 1)[-1] if session_key else ''
        quota = self._effective_user_quota(uid)
        quota10 = _limit_tenths(quota)
        gquota = self._num('private_daily_quota_global', 0)
        gquota10 = _limit_tenths(gquota)
        if session_key:
            used10 = self.used_today10(session_key)
            if quota10 > 0:
                tags = ''
                tier = self.sponsor_tier(uid)
                if tier:
                    tags = '，赞助者（%s）' % sponsors.TIER_NAMES.get(tier, '档位未知')
                elif self.squeezed():
                    tags = '，拥挤期已收紧'
                tip = '（限额 %s%s）' % (format_tenths(quota10), tags)
            else:
                tip = '（未设单人限额）'
            lines.append('本会话今日私聊回复 %s 条%s' % (format_tenths(used10), tip))
        used_global10 = self.used_global10()
        if gquota10 > 0:
            lines.append('全体私聊今日 %s 条（限额 %s，已用 %.0f%%）%s' % (
                format_tenths(used_global10), format_tenths(gquota10),
                used_global10 / gquota10 * 100,
                ' ⚠ 拥挤期：单人上限已压到 %s'
                % format_tenths(_limit_tenths(self._num('private_quota_squeeze', 0)))
                if self.squeezed() else ''))
        else:
            lines.append('全体私聊今日 %s 条（未设总限额）' % format_tenths(used_global10))
        if session_key and self.exploration_by_key(session_key):
            lines.append('模式：剧情探索（每次回复按 1.2 条计）')
        if self.trigger_only():
            lines.append('模式：只在命中触发词时回应（%s）' % '、'.join(self.trigger_words()))
        elif not (session_key and self.exploration_by_key(session_key)):
            lines.append('模式：私聊每句都回')
        return '\n'.join(lines)
