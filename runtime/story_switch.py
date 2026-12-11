# -*- encoding: utf-8 -*-
"""运行期的剧情探索开关 + 篇章提醒接线。

为什么单独一个模块：这两件事都要在多处被读到，而且都**不能**让
`runtime/app.py` 再长——它已经在棘轮基线顶上（行数不许再增）。

剧情探索的语义（2026-11-27 改回「世界书增量」）
----------------------------------------------
它不再是一条独立的剧情线，只是「检索更多世界书条目」的开关，状态存在
`memory.exploration:<会话>`；真正需要一个篇章的是**沉浸**（有设定卡）。
旧库的 `story_mode:<会话>` 由 `ensure_exploration_space()` 一次性迁移，
所以这里读开关一律走 `memory.spaces`，不再自己判断旧键。
"""

from __future__ import annotations

import logging

from ..memory.chapter_reminder import maybe_send as maybe_send_chapter_reminder
from ..memory.spaces import ensure_exploration_space, exploration_enabled, snapshot_space

logger = logging.getLogger('newGeYi.story_switch')


def exploration_reader(store):
    """给 `PrivateGate` 用的会话级读取器：绑好 store，之后每轮调用零分配。"""
    def read(session_key: str) -> bool:
        return exploration_enabled(store, session_key)

    return read


def freeze(store, session_key: str) -> dict:
    """入口处冻一次「这一轮在哪个空间 + 探索开关」。

    迁移、快照、开关在**同一个事务**里取：否则迁移刚把空间搬到日常、
    这一轮却还拿着旧篇章号，回复会落到一个已经不属于它的空间里。
    """
    with store.transaction():
        ensure_exploration_space(store, session_key)
        state = snapshot_space(store, session_key)
        state['story_mode_enabled'] = exploration_enabled(store, session_key)
    return state


def maybe_chapter_reminder(runtime, msg) -> None:
    """篇章过长 / 久久不结束的提醒。

    只在「回复已经发出去、并且已经落库」之后调（`process_job` 提交完证据之后）：
    提醒是附加动作，失败不许影响已发出的回复和好感结算。
    """
    try:
        maybe_send_chapter_reminder(runtime, msg)
    except Exception:  # noqa: BLE001 - 提醒失败不影响已经发出去的那句话
        logger.exception('篇章提醒失败（不影响本轮回复）')
