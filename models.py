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
    # 「剧情探索」开关（世界书增量）在入口处冻结的值。None = 没冻结过，
    # 各消费方按会话现读；整轮（含重试、排队）都用这一个值，免得中途开关变了
    # 导致这一轮既按剧情算又按日常算。
    story_mode_enabled: bool | None = None
    # 到达时写入的自增行号，清空会话后也不会复用。0 表示未提前写入。
    history_row_id: int = 0
    # 仅在 process_job 内共享，主动升级和重写复用同一次检索。
    search_turn: dict | None = field(default=None, compare=False, hash=False, repr=False)


@dataclass(frozen=True)
class ModelRequest:
    messages: list[dict[str, str]]
    model: str
    temperature: float = 0.7
    max_tokens: int = 500
    request_id: str = ''
    # 调用方附加的小体积观测信封（数值/枚举），随本次 api_calls 落库；
    # 只允许扁平字典，正文与嵌套结构会被 providers/usage_probe.safe_observations 整份丢弃。
    observations: dict | None = None
    # 仅调用方显式请求时，支持此档位的渠道才覆盖原思考设置。
    thinking_effort: str = ''
    preferred_provider: str = ''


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
    # 本次调用的关联 ID（由 ModelRequest.request_id 传播）。成功投递时写进 turns.metadata，
    # 让「一次回复」和「一次 api_calls 记录」能对上号；留空表示调用方没给。
    request_id: str = ''
    # 采集层观测载荷（providers/usage_probe.describe 的产物），只给落库用，业务逻辑不许读。
    usage_obs: dict | None = field(default=None, compare=False, hash=False, repr=False)


@dataclass(frozen=True)
class RenderedReply:
    text: str
    emote: str = ''
    mention_current_user: bool = False
    voice_payload: tuple[str, str] | None = None  # (emotion, japanese_text)
    # 自我保护：模型要求「这个群我先待不下去」，非空即为原因（可能没有正文）
    rest_reason: str = ''
