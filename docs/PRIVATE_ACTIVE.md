# 心动及以上主动私聊 + 升段剧情主动发起（v2.13.0，2026-11-21）

## 需求

1. 好感度 4–5 级（心动／特别的人）偶尔主动找用户私聊：心动大约三天一次，特别的人两天一次。
2. 用户**第一次触及升段门槛**的半小时后，主动发起第一次升段剧情尝试。
3. 排查：心动门槛改到 170 后网页没同步、是否生效；升段剧情能否正常运行。

## 排查结论

- **170 从未写进任何配置**：线上 `config.json`、历史备份里心动门槛一直是 190；网页显示 190 是对的。
  网页**没有**数组类配置（门槛/有效日/每日加分）的编辑控件，所以从网页也改不了。本次补了控件，并把线上改成 `[0, 15, 50, 110, 170, 280]`。
- **旧的主动私聊从未真正发出过**：线上开关关着；候选人只来自内存缓存（重载即清空）；还要求用户显式「允许主动私聊」；没有记忆的人直接否决。
  本次改成直接查关系表，默认同意（可退出）。
- **升段剧情能跑**：线上已有 D×2、E×1 完成记录；C/D/E/F/B 五个事件用模拟走通；事件 G 没挂在任何阶段（没有触发入口）。

## 行为

### 周期性主动私聊（`routing/private_active.py`）

候选人 = 关系表里阶段 ≥ `private_active_min_stage`（默认 4）的人。逐项否决（任何一项不过就不发）：

| 否决 | 含义 |
|---|---|
| disabled / consent | 总开关关；用户发过「关闭主动私聊」（`privactive.consent:<会话>` = '0'） |
| exempt_or_locked / story_space | 主人豁免、降级冷却中、人在剧情篇章里 |
| circuit | 连续 2 次主动没回应（用户回话后恢复） |
| quiet / daily_limit / busy | 23:00–08:00、当天已发满、人正在聊（最近沉默不足 `min_silence_hours`）、休眠中 |
| interval | 距上次主动不足间隔：心动 72 小时、特别的人 48 小时 |

文案：2.15.0 起心动及以上由模型发挥（见下节「模型发挥」）；模型不可用或校验不过时退回固定模板
（有约定/经历用 `TEMPLATES`，否则按日期轮换 `GENERIC_TEMPLATES`）。

### 模型发挥（`routing/private_active_compose.py`，v2.15.0）

流程：`planner.decide` 照旧过完所有闸门并选出模板与记忆（用 `material` 参数把选中的约定/经历原文带出来）→
`ProactiveComposer.compose` 抽种子、拼提示词、调前台模型 → `validate` 校验 → 通过则发模型的话，否则发 `decide` 给的模板。
生成发生在持锁复核之前：生成期间对方来了新消息或状态变了，复核会丢掉这条计划。

- **种子库** `SEEDS`：`(id, 事实, 时段)`，只写事实不写台词，全部取自世界书（清泉镇、教会日常、朋友），不引入远方；
  同一个人最近用过的 8 个不重复（`privactive.seeds:<会话>`）。要加种子直接往 `SEEDS` 里加一行（id 唯一）。
- **提示词**：角色设定 + 当前阶段的关系块 + 本次任务（时段、沉默多久、种子、素材、写作要求）；user 里放最近 8 条日常对话
  （只取 `chat` 空间）和她最近 4 条主动发过的话（`privactive.texts:<会话>`，防重复）。
- **校验失败的处理**：带原因重写一次（共 2 次调用）；仍不合格或网关失败 → 退回模板。拦截原因写 warning 日志。
- 只对阶段 ≥4 的周期性搭话生效；**升段剧情开场白不经过模型**。
- 开关/参数：`private_active_llm_enabled` / `_max_chars` / `_max_tokens`。关掉就和 2.14.1 的行为完全一致。
- 校验只拦明显越界，拦不住「语气有点油」这类主观问题。

### 升段剧情主动发起

- `_try_advance` 挂起升段事件时写入 `event_started_at`（= 第一次触及门槛）、`pa_event_attempts=0`。
- `decide_event`：`event_started_at + 30 分钟` 到点且还没发生过事件回合 → 用 `stages.EVENT_OPENERS[事件]` 的开场白私聊；
  没接住则 `max(上次尝试, 最近活跃, 开始)+24 小时` 再试，最多 3 次。
- 对方回话后，评审 `event_done` 需要 `event_turns ≥ 1`（主动开场算一回合），超过 6 回合未完成按超时收尾——沿用原有升段逻辑，不另起炉灶。
- 只对目标阶段 ≥ `private_active_event_min_target_stage`（4）的升段主动发起；升到朋友/亲近仍等用户自己来聊。
- 否决项同上，另有 event_stage_low / no_event / event_clock_unset / event_attempts_exhausted / event_not_due / recently_active。

### 补触发（`RelationshipService.sweep_event_starts`）

事件原本只在用户**下一次被评分**时才挂起。门槛调低后，分数已越线但不说话的人永远不会「触及门槛」。
巡检每 10 分钟扫一次，把这类人的事件挂起（只挂事件、不升段；主人/冷却中/今天刚升段的跳过），30 分钟计时从挂起时刻起算。
关闭：`private_active_event_sweep=false`。

## 配置键

| 键 | 默认 | 说明 |
|---|---|---|
| `private_active_enabled` | False（线上 True） | 总开关 |
| `private_active_min_stage` | 4 | 周期性主动的最低阶段 |
| `private_active_interval_hours_stage4` / `stage5` | 72 / 48 | 心动 / 特别的人的间隔（小时） |
| `private_active_event_min_target_stage` | 4 | 升段剧情主动发起的最低目标阶段 |
| `private_active_event_delay_minutes` | 30 | 触及门槛后第一次尝试的延迟 |
| `private_active_event_retry_hours` | 24 | 再次尝试间隔 |
| `private_active_event_max_attempts` | 3 | 最多尝试次数 |
| `private_active_event_sweep` | True | 补触发巡检 |
| `private_active_llm_enabled` | True | 周期性主动私聊由模型发挥；关=纯固定文案 |
| `private_active_llm_max_chars` / `_max_tokens` | 80 / 3000 | 生成长度上限（超字数判不合格）/ 请求 max_tokens |
| `private_active_min_silence_hours` / `daily_limit` / `quiet_start` / `quiet_end` / `tick_seconds` | 6 / 1 / 23 / 8 / 60 | 既有项 |

全部进了 WebUI 白名单；配置页「好感度难度」「私聊主动搭话」两组可改。

## 用户命令

`主动私聊开` / `主动私聊关` / `主动私聊状态`（私聊菜单；旧叫法「允许主动私聊」「关闭主动私聊」仍可用）。**默认同意**：到了心动及以上就可能被主动找，不想被打扰发「关闭主动私聊」。

## 注意

- `EVENT_OPENERS`（`relationship/stages.py`）与主动话术池是**占位文案**，等骰主润色。
- 主动私聊借用合成消息 + 伪事件（`Runtime.make_proactive_event`）走正常私聊管线，所以日限额、回复审计、落库、记账与普通回复一致。
- 回滚：`private_active_enabled=false` 即停；已挂起的事件仍留在关系表，用户下次来聊时照常走原有升段流程。
