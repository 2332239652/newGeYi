# -*- encoding: utf-8 -*-
"""运行时数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SessionKey:
    bot_hash: str
    platform: str
    sdk: str
    session_type: str
    host_id: str = ''
    target_id: str = ''

    def as_text(self) -> str:
        parts = (self.bot_hash, self.platform, self.sdk, self.session_type, self.host_id, self.target_id)
        return ':'.join(part or '-' for part in parts)


@dataclass(frozen=True)
class IncomingMessage:
    session: SessionKey
    message_id: str
    sender_id: str
    sender_name: str
    text: str
    raw_text: str
    is_group: bool
    mentioned_bot: bool
    event: Any = field(compare=False, hash=False, repr=False)
    proc: Any = field(compare=False, hash=False, repr=False)
    # 由 Runtime 分配的进程内到达序号，用于实时上下文的因果截断
    arrival_seq: int = 0
    # 发送者是否为机器人/其他插件账号（防「机器人互相引用」的刷屏循环）
    sender_is_bot: bool = False
    # 命令处理后冻结空间及代际，排队和模型返回时据此拦截过期任务。
    memory_space_id: str = ''
    space_generation: int = 0
    # 对应的用户 L0 证据；0 表示本条消息没有进入记忆缓冲。
    memory_record_id: int = 0
    # 私聊防抖已把原始用户轮写入 turns；process_job 不再重复添加合并文本。
    history_pre_recorded: bool = False
    coalesced_messages: tuple = ()
    # 旁白任务的模式（narrate / auto / redo / retract）；普通消息为空。见 runtime/narrator.py。
    narrator_mode: str = ''
    # 入口接收时刻，用来区分排队的旧消息与对已发送回复的后续回应。
    received_at: float = 0.0


@dataclass(frozen=True)
class ModelRequest:
    messages: list[dict[str, str]]
    model: str
    temperature: float = 0.7
    max_tokens: int = 500
    request_id: str = ''


@dataclass(frozen=True)
class ModelResult:
    ok: bool
    text: str = ''
    model: str = ''
    input_tokens: int = 0
    output_tokens: int = 0
    # 命中前缀缓存的输入 token（渠道不报就是 0）。只做观测，不参与任何逻辑。
    cached_tokens: int = 0
    # 本次响应里**是否存在**缓存字段（显式 0 也算）。用来区分「没命中」和「渠道没上报」，
    # 否则界面上两者都显示 0%，看不出该改提示词还是该换渠道。
    cache_reported: bool = False
    latency_ms: int = 0
    error_code: str = ''
    error_message: str = ''


@dataclass(frozen=True)
class RenderedReply:
    text: str
    emote: str = ''
    mention_current_user: bool = False
    voice_payload: tuple[str, str] | None = None  # (emotion, japanese_text)
    # 自我保护：模型要求「这个群我先待不下去」，非空即为原因（可能没有正文）
    rest_reason: str = ''
