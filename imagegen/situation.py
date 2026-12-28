# -*- encoding: utf-8 -*-
"""「歌伊此刻的处境」：喂给画面导演（提示词模型）的素材。

只是数据容器 + 一个读 SQLite 的辅助：生图时画面要「顺着她当前的情况」来——此刻几点、她醒着还是快睡了、心情、
这段对话正在发生什么（状态纸条）、最近聊了什么、她刚说的那句话、今天身边的小事、对方点名想看什么。
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field

STAGE_NAMES = ('陌生', '熟人', '朋友', '亲近', '心动', '特别的人')
_PHASES = {'awake': '醒着', 'pre': '快要睡了', 'asleep': '睡着了', 'off': '醒着'}


@dataclass
class Situation:
    now: float = field(default_factory=time.time)
    stage: int = 2
    mood: str = ''
    sleep_phase: str = 'awake'        # awake / pre / asleep / off
    scene_brief: str = ''             # 状态纸条（context/scene.py）：这段对话此刻正在发生的事
    dialogue: list = field(default_factory=list)   # [(role, text)]，role = 'user' / 'assistant'，旧→新
    her_last_text: str = ''           # 这张图要配的那句话（她刚说的 / 主动私聊的内容）
    seed_text: str = ''               # 今天身边的小事（主动私聊种子）
    request: str = ''                 # 对方点名想看的画面（「发张自拍」「想看你穿睡裙」）
    label: str = ''                   # 只用于日志/报告，不进提示词

    def stage_name(self) -> str:
        return STAGE_NAMES[max(0, min(5, int(self.stage)))]

    def describe(self) -> str:
        """提示词模型看到的「此刻」块。"""
        local = time.localtime(self.now)
        hour = local.tm_hour
        period = ('凌晨' if hour < 5 else '清晨' if hour < 8 else '上午' if hour < 11 else '中午' if hour < 14
                  else '下午' if hour < 18 else '傍晚' if hour < 20 else '晚上')
        lines = [f'【此刻】{local.tm_mon:02d}月{local.tm_mday:02d}日 {hour:02d}:{local.tm_min:02d}（{period}）；她{_PHASES.get(self.sleep_phase, "醒着")}。',
                 f'【与对方的关系阶段】{self.stage_name()}（{int(self.stage)}/5）']
        if self.mood:
            lines.append(f'【她此刻的心情】{self.mood}')
        if self.scene_brief:
            lines.append('【这段对话里正在发生的事】\n' + self.scene_brief.strip())
        if self.dialogue:
            rows = [('她：' if role == 'assistant' else '对方：') + ' '.join(str(text or '').split())[:80]
                    for role, text in self.dialogue[-8:]]
            lines.append('【最近的对话（旧→新）】\n' + '\n'.join(rows))
        if self.her_last_text:
            lines.append(f'【这张图要配的话（她刚说的）】{self.her_last_text.strip()}')
        if self.seed_text:
            lines.append(f'【今天她身边发生的小事】{self.seed_text.strip()}')
        if self.request:
            lines.append(f'【对方点名想看的画面】{self.request.strip()}')
        return '\n'.join(lines)


def from_sqlite(db_path: str, session_key: str, user_id: str, now: float | None = None,
                request: str = '', her_last_text: str = '', seed_text: str = '') -> Situation:
    """从 SQLite 只读地取这个人的真实处境（状态纸条、阶段、心情、最近对话）。给验收工具/离线评估用，不写库。"""
    now = time.time() if now is None else now
    uri = 'file:' + db_path.replace('\\', '/') + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        sit = Situation(now=now, request=request, her_last_text=her_last_text, seed_text=seed_text, label='live')
        row = conn.execute('SELECT stage, mood, mood_until FROM user_relationship WHERE user_id=?',
                           (user_id,)).fetchone()
        if row:
            sit.stage = int(row[0] or 0)
            sit.mood = str(row[1] or '') if float(row[2] or 0) > now else ''
        raw = conn.execute('SELECT value FROM settings WHERE key=?', ('scene:' + session_key,)).fetchone()
        if raw and raw[0]:
            try:
                data = json.loads(raw[0])
                sit.scene_brief = str(data.get('text') or data.get('brief') or '')
            except (TypeError, ValueError):
                sit.scene_brief = str(raw[0])[:400]
        rows = conn.execute("SELECT role, content, metadata FROM turns WHERE session_key=? ORDER BY seq DESC LIMIT 14",
                            (session_key,)).fetchall()
        dialogue = []
        for role, content, metadata in reversed(rows):
            try:
                space = (json.loads(metadata or '{}') or {}).get('space_id') or 'chat'
            except (TypeError, ValueError):
                space = 'chat'
            if space == 'chat' and role in ('user', 'assistant') and str(content or '').strip():
                dialogue.append((role, str(content)))
        sit.dialogue = dialogue[-8:]
        return sit
    finally:
        conn.close()
