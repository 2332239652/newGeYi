# 歌伊 newGeYi v2.28.4 · 通用 AI 对话框架

**newGeYi 是为 OlivOS 打造的通用 AI 对话框架。** 歌伊是随附的示例角色。换上你的人设和世界书，接入一个模型渠道，就能让同一个角色在群里接话、在私聊里陪你续写故事。

- **群聊能跟上多人对话。** 几个人轮流插话时，按发言人和上下文衔接追问，结合长期记忆找回聊过的人和事。
- **私聊可以像玩 GAL 一样推进剧情。** 从日常聊天切到共演，开启旁白、积累好感、分开存档。下次读档，从上次的场景继续。
- **让角色发来自拍和语音。** 按需配置图片理解、NovelAI 生图和语音服务，也可以只用文字。
- **给运营者留足控制权。** 通过可视化面板管理模型渠道，分开配置前台对话和后台记忆整理，支持渠道故障转移。

**OPK 安装**　下载 Release 的 `newGeYi.opk`，放入 OlivOS 的 `plugin/app/` 后重载。不要与同名目录版同时启用。升级前备份 `plugin/data/newGeYi/`，持久立绘请放在该目录的 `portraits/`，至少提供 `standard.jpg`。包内不含私人立绘、API 凭据和运行数据。请先设置自己的管理员和模型渠道，核实访问权限与用量再开放群聊。使用前告知用户本地记忆及第三方模型处理方式。

发 `歌伊菜单` 查看常用指令，私聊发 `歌伊私聊菜单` 查看存档、旁白和陪聊设置。详见[更新记录](CHANGELOG.md)。

> 项目维护者的公开主页在爱发电：[gemiabyss](https://ifdian.net/a/gemiabyss)。感谢支持。

---

**需要联网搜索或 B 站视频互动？** 同时安装 [歌伊的 B 站漫游](https://github.com/search?q=geyi-bili-wanderer+in%3Aname&type=repositories)，参见[联网问答与安装说明](docs/MODEL_SEARCH.md)。只用聊天、记忆和世界书时，单装本体即可。

## 目录

- [1. 快速开始](#1-快速开始)
- [2. 功能总览：按需选配](#2-功能总览按需选配)
- [3. 选配指南：我想要什么，该开哪些](#3-选配指南我想要什么该开哪些)
- [4. 模型渠道配置](#4-模型渠道配置)
- [5. 角色设定、世界书与素材](#5-角色设定世界书与素材)
- [6. 常用指令](#6-常用指令)
- [7. 数据、隐私与安全](#7-数据隐私与安全)
- [8. 开发与测试](#8-开发与测试)
- [9. 文档索引与版本记录](#9-文档索引与版本记录)

---

## 1. 快速开始

**环境**：OlivOS（QQ / OneBot）、Python 3.11+、至少一个 OpenAI 或 Anthropic 兼容的模型 API。依赖以宿主 OlivOS 环境为准（需要 `requests`）；
市场包声明 requests、urllib3 和 Pillow，图片卡片还需要中文字体。

1. 已安装 OPK 请跳过本步。使用源码安装时，把本仓库目录放到 OlivOS 的 `plugin/app/newGeYi/`（目录名必须是 `newGeYi`）。
2. 第一次启动会在 `plugin/data/newGeYi/` 下生成 `config.json`（默认配置）。也可以先把 [`config.example.json`](config.example.json) 复制为
   `plugin/data/newGeYi/config.json`（示例只列常用项；其中 `voice_enabled=false`、`daily_call_budget`/`daily_output_token_budget` 的保守值与代码默认值不同，其余未列出的键用代码默认值，完整默认值见 `config.py`），再填写：
   - `providers[0]` 的 `endpoint` / `model` / `api_key`（密钥也可以不写进文件，改用环境变量，见 [第 4 节](#4-模型渠道配置)）；
   - `owner_ids`：你自己的 QQ 号（骰主/管理员，能用管理指令）。
3. 在 OlivOS 里「重载插件」。在群里发 `歌伊菜单`、`歌伊状态` 确认在线；对她说话（含触发词「歌伊」或 @ 她）试试回复。
4. 想可视化改配置：发 `面板地址` 拿本地调试台地址，或在 OlivOS 1.0+ 的「插件页面」里打开「歌伊调试台」（见 [docs/WEBUI.md](docs/WEBUI.md)）。
   配置页每一项都有说明，保存即生效，不需要重载。

> **运行数据都在 `plugin/data/newGeYi/`**（配置、SQLite 数据库、网页改过的角色设定）。升级插件只覆盖 `plugin/app/newGeYi/`，**不要动数据目录**。

---

## 2. 功能总览：按需选配

图例：✅ 默认开启　⬜ 默认关闭　💲 会产生外部调用费用　🔧 需要额外准备

### 核心（建议保持开启）

| 功能 | 作用 | 默认 | 主要开关 | 说明 |
|---|---|---|---|---|
| 被动回复 | 被 @ 或叫到名字时回复 | ✅ | `passive_enabled` `triggers` | 群聊与私聊 |
| 群聊主动搭话 | 在群里偶尔自然插话 | ✅（影子模式） | `active_enabled` `active_shadow` | 影子模式只记录“本来会说什么”，不真发；确认频率合适后用 `主动影子关` 放行 |
| 多渠道模型网关 | 按优先级路由、故障转移、熔断、手动切换、前后台分离 | ✅ | `providers` `failover` | [第 4 节](#4-模型渠道配置)、[docs/CIRCUIT_BREAKER_v2.9.16.md](docs/CIRCUIT_BREAKER_v2.9.16.md) |
| 长期记忆 | 事实 / 印象 / 群摘要 / 自身记忆，可查看与删除 | ✅ | `memory_enabled` `memory_curator_enabled` | 后台模型整理，成本低；私聊记忆单独开关见下 |
| 共同经历与约定 | 把“一起做过的事 / 答应过的事”分开记住并自然提起 | ✅ | `memory_episodes_enabled` | 指令：`共同经历` `我的约定` |
| 输出安全审计 | 拦路径/密钥泄露、思考泄露、上游报错外泄 | ✅ | `reply_audit_enabled` `meta_leak_guard_enabled` | 命中即整条不发或重问，见 [docs/META_LEAK.md](docs/META_LEAK.md) |
| 自我保护静默 | 遇到骚扰/谩骂可自行退场 | ✅ | `rest_enabled` | 骰主可 `解除静默` |

### 私聊陪伴与关系

| 功能 | 作用 | 默认 | 主要开关 | 说明 |
|---|---|---|---|---|
| 私聊 | 开放私聊对话 | ⬜ | `private_enabled` | 打开前先看 [第 7 节](#7-数据隐私与安全)的数据说明 |
| 私聊记忆 | 私聊内容进入长期记忆 | ⬜ | `memory_private_enabled` | 涉及持久化用户数据，按需打开 |
| 好感度 / 关系阶段 | 六阶段（陌生→特别的人）限制亲密程度，数值由代码持有、模型改不了 | ⬜ | `galgame_enabled` `galgame_shadow` | 先开影子模式观察评分，再放行；难度可在调试台调，见 [docs/GALGAME_UX_UPGRADE_v2.11.md](docs/GALGAME_UX_UPGRADE_v2.11.md) |
| 主动私聊 | 心动及以上的用户，她偶尔主动来找；升段剧情主动开场 | ⬜ | `private_active_enabled` | 默认同意、可「主动私聊关」退出；文案由模型随机小事发挥，失败退回固定文案，见 [docs/PRIVATE_ACTIVE.md](docs/PRIVATE_ACTIVE.md) |
| 作息（休眠） | 睡前犯困收尾，睡着后只应一句 | ⬜ | `sleep_enabled` `sleep_window` | [docs/SLEEP.md](docs/SLEEP.md) |

### 世界观与剧情

| 功能 | 作用 | 默认 | 主要开关 | 说明 |
|---|---|---|---|---|
| 世界书 | 关键词触发的设定条目，支持阶段门槛 / 范围 / 每日谈资 | ⬜ | `worldbook_enabled` | 内容在 `data/worldbook.json`（随包附带完整设定） |
| 剧情模式 | 调整世界书背景的丰富程度 | ✅ | `剧情模式开/关` | 开启共演请用 `开始共演 名称`。群内调整需要管理权限 |
| 沉浸模式 | 玩家扮演自设角色与她共演；亲密尺度仍随好感阶段 | ✅（仅私聊） | `immersion_enabled` | [docs/IMMERSION_MODE.md](docs/IMMERSION_MODE.md) |
| 旁白 | 沉浸里的“跑团主持人”，推进剧情，每日有次数上限 | ✅（仅私聊） | `narrator_enabled` `narrator_daily_limit` | [docs/NARRATOR.md](docs/NARRATOR.md) |
| 篇章小结 | 离开篇章时留一份小结，回日常也记得“演过的故事” | ✅ | `story_recap_enabled` | [docs/STORY_RECAP.md](docs/STORY_RECAP.md) |

### 多媒体（按需）

| 功能 | 作用 | 默认 | 主要开关 | 额外准备 |
|---|---|---|---|---|
| 图片理解 | 能看群里/私聊发的图 | ✅ | `image_enabled` | 渠道模型需支持视觉 |
| 表情包 | 回复里按时机插入表情图 | ✅ | `emote_enabled` | 🔧 仓库带了一套作者自用的示例表情（`data/emote/`，清单 `data/emotes.json`），建议换成你自己的；`加载表情包 <文件夹>` 会把名字对得上的图复制到 `plugin/data/newGeYi/emote/`（升级不丢） |
| 伴生语音 | 回复末尾附日语原声语音 | ✅（没部署 TTS 网关就发不出） | `voice_enabled` `voice_gateway_url` | 🔧 自备 TTS 网关；不用就 `voice_enabled=false` |
| **生图** | 用户发「自拍 / 画图」，用角色立绘做精确参考出图 | ⬜ | `image_gen_enabled` | 💲🔧 NovelAI 积分站 token + 角色立绘 + Pillow，见 [生图一节](#生图可选) |
| 主动配图 | 主动私聊后按概率带一张日常图，不占用户额度 | ⬜ | `image_proactive_enabled` | 同上，先测完用户指令再开 |

### 运营与扩展

| 功能 | 作用 | 默认 | 主要开关 | 说明 |
|---|---|---|---|---|
| 赞助档位与额度 | 两档赞助者的私聊额度/记忆保护/生图额度，按月计时，到期自动失效 | ⬜（名单为空） | `sponsor_tier1_ids` `sponsor_tier2_ids` `sponsor_expiry` | [docs/SPONSOR_EXPIRY.md](docs/SPONSOR_EXPIRY.md)；调试台有「赞助」页，管理指令 `赞助加/续/删` |
| 调试台 | 查看会话/记忆/调用统计，改配置、改角色设定、管理赞助 | ✅ | `panel_local_enabled` | [docs/WEBUI.md](docs/WEBUI.md) |

---

## 3. 选配指南：我想要什么，该开哪些

下面每个场景给出**在 `config.json` 里改的最小配置**（没写的键保持默认）。配置也都能在调试台里改。

### A. 只想要一个会聊天的群聊角色（最小可用）

```json
{
  "providers": [{"name": "main", "endpoint": "https://api.example.com/v1/chat/completions",
                 "model": "your-model", "api_key": "", "priority": 1, "protocol": "openai", "kinds": ["chat"]}],
  "owner_ids": ["你的QQ号"],
  "triggers": ["角色名"]
}
```

被动回复、记忆、图片理解、输出审计都按默认工作；群聊主动搭话处于影子模式，不会打扰群友。

### B. 再加上私聊陪伴 + 好感度

```json
{ "private_enabled": true, "memory_private_enabled": true,
  "galgame_enabled": true, "galgame_shadow": true, "worldbook_enabled": true }
```

建议流程：先开 `galgame_shadow`（评审照跑、记流水，但分数不生效）观察几天，再发 `关系影子关` 放行。
给后台任务（记忆提炼 / 场景纸条 / 好感评审）配一个**便宜的后台渠道**（`kinds` 写 `["memory_curate","scene","affection"]`），聊天渠道和后台渠道互不拖累，见 [第 4 节](#4-模型渠道配置)。

### C. 想要剧情玩法（沉浸模式 + 旁白）

[私聊共演与存档](docs/IMMERSION_MODE.md)的用法如下。

1. 发 `开始共演 雾港`，按提示填写设定，再发 `共演状态` 查看当前模式和存档。
2. 用 `剧情进度 物品 黄铜钥匙` 记录重要物品，用 `从这里分支` 试另一条路线。新分支带走设定、进度、摘要和近期片段，原存档保留。
3. 发 `回日常` 暂停共演。之后发 `看存档` 查编号，用 `继续存档 1` 续接对应篇章。旧版编号仍然有效。
4. 只想重新开始对话时用 `清空上下文`。确认 `忘了我` 涉及长期记忆和私聊剧情存档，操作前请阅读确认提示。


在 B 的基础上不需要额外配置：私聊里发 `沉浸模式开`，用 `设定角色 / 设定场景 / 设定关系 / 设定约定` 写设定，再用 `旁白 想发生的事` 推进。
想限制成本：调 `narrator_daily_limit`（每人每天旁白次数）。

### D. 想让她主动来找人

```json
{ "private_enabled": true, "galgame_enabled": true, "private_active_enabled": true }
```

只对「心动」及以上阶段的用户生效，默认间隔 3 天 / 2 天、夜间 23:00–08:00 不打扰、连续 2 次没回应就停；用户随时发 `主动私聊关` 退出。
上线前请先确认你接受“她会真的给用户发消息”。想先看效果，用 `tools/probe_private_active.py` 做真模型验收（只生成文案，不会发给任何人）。

### E. 想要生图（可选）

见下一节。

### F. 想关掉某些东西

| 想关 | 配置 |
|---|---|
| 群聊主动搭话 | `active_enabled: false` |
| 语音 | `voice_enabled: false` |
| 表情包 | `emote_enabled: false` |
| 沉浸 / 旁白 | `immersion_enabled: false` / `narrator_enabled: false` |
| 本地调试台 | OlivOS 1.0+ 自动使用原生插件页面；旧版可通过 `panel_local_enabled: false` 关闭回环地址面板 |
| 跨插件消息感知 | 默认关闭；需要时在 `config.json` 中设 `cross_plugin_observer_enabled: true` 并重载插件 |

### 生图（可选）

流程：画面导演（后台模型）读取“她此刻的处境”（时间、作息、关系阶段、最近对话、状态纸条）写 NovelAI V5 提示词 → 本地规则校验（分级/世界观/按阶段分档）→ 用 V5 Full 或 Curated，并将角色参考与可选画风、服装参考组合出图 → 转 JPEG 发送。
群聊里的图只出普通级；带私密感的衣着只在私聊里按好感阶段放行；内衣款默认任何阶段都不画（`image_allow_intimate`）。

**需要准备：**

1. **NovelAI 开放接口 token**（`uai_` 开头，积分站生成）：写进环境变量 `GEYI_NAI_TOKEN`，或配置 `image_nai_api_key`，
   或把 `{"nai": "<token>"}` 放进 `plugin/data/NovelAIPainterV9/data/api_keys.json`（与同作者的画图插件共用）。
2. **角色立绘**：把 `standard.jpg`（必需）、可选的 `travel.jpg` / `ceremony.jpg` / `casual.jpg` 放进 `plugin/data/newGeYi/portraits/`（源码版也支持包内 `data/portraits/`），见 [data/portraits/README.md](data/portraits/README.md)。
   **没有 `standard.jpg` 时生图不会开放。** 仓库不附带任何角色立绘。
3. 换成自己的角色后，修改 `imagegen/portraits.py`（四款服装描述与适用场景）和 `imagegen/prompt_writer.py` 开头 `SYSTEM_PROMPT` 里对角色与世界观的描述，
   然后用 `python tools/probe_imagegen.py --dry`（只写提示词，不花积分）和不带 `--dry` 的版本**亲眼看图**验收。

**模型与参考：**默认使用 `nai-diffusion-5-full`，可在调试台「歌伊生图」中切换 `nai-diffusion-5-curated` 或兼容选项 `nai-diffusion-4-5-full`。`image_style_reference` 与 `image_outfit_reference` 可填写 `data/portraits/` 内图片文件名；角色立绘始终作为 Character Reference，另两类可组合。画面计划要求换装时跳过服装参考，避免参考图与剧情要求冲突。V5 角色/画风/服装强度各自为 0–5。

**开关与额度：**

```json
{ "image_gen_enabled": true,
  "image_gen_group_enabled": true,
  "image_gen_model": "nai-diffusion-5-full",
  "image_style_reference": "",
  "image_outfit_reference": "",
  "image_weekly_quota_tier1": 40, "image_weekly_quota_tier2": 40 }
```

用户指令：`歌伊自拍`、`歌伊画图 <想看的画面>`、`歌伊画图额度`。**仅赞助者可用**（每周 40 张（一档二档同额，周一零点重置），骰主不限，额度按发指令的人计）；
没有可顺着画的上下文时，「自拍」会画一张简单的房间自拍占位。`image_gen_group_enabled=false` 可以只在私聊开放；角色处在作息睡眠时段（非管理员）或自我保护静默期时不接生图；主动配图一律只出普通级，每人每天最多一张。每张约 5 积分（精确参考）、耗时约 20–40 秒，走独立线程池，不占聊天线程。
全部配置键见 [docs/IMAGEGEN.md](docs/IMAGEGEN.md) 和调试台「歌伊生图」分组。

---

## 4. 模型渠道配置

两种方式：

- **单渠道**（简单）：`api_endpoint` / `api_key` / `fast_model`。`providers` 为空时使用。
- **多渠道**（推荐）：`providers` 数组，按 `priority` 从小到大尝试，掉线时自动故障转移，连续失败进入熔断冷却。每个渠道：

```json
{
  "name": "main-chat",
  "endpoint": "https://api.example.com/v1/chat/completions",
  "model": "your-chat-model",
  "protocol": "openai",
  "priority": 1,
  "timeout": 30,
  "kinds": ["chat"],
  "api_key": ""
}
```

要点：

- `protocol`：`openai`（`/v1/chat/completions`）或 `anthropic`（`/v1/messages`）。
- **前后台分离**：`kinds` 含 `chat` 的渠道服务前台（聊天、主动搭话、旁白、生图提示词）；含 `memory_curate` / `scene` / `affection` 的渠道服务后台（记忆提炼、场景纸条、好感评审）。
  两条通道各自故障转移、互不影响；后台任务建议用便宜的模型。`background_provider_order` 可指定后台渠道顺序。
- **管理员账号**也可以用环境变量 `GEYI_OWNER_IDS`（逗号分隔）提供。
- **密钥不要写进仓库**：`api_key` 留空，用环境变量 `GEYI_KEY_<渠道名大写>`（渠道名里的非字母数字会换成下划线，例如渠道 `main-chat` 对应 `GEYI_KEY_MAIN_CHAT`），或单渠道的 `GEYI_API_KEY`。
- **兜底渠道**（`failover.last_resort_provider`）必须是非主力渠道，全部掉线时才会用。
- **成本上限**：代码里的 `daily_call_budget` / `daily_output_token_budget` 默认几乎不限（作者自己的部署值），示例配置给了保守的 500 次 / 10 万 token，请按自己的预算调整；调试台「用量」页能看每天实际消耗。
- **思考型模型**（带推理的模型）的推理 token 也计入输出上限，写一句短话都可能要上千 token：全局的 `fast_max_tokens`（默认 8192）以及各功能自己的 `*_max_tokens`（例如 `private_active_llm_max_tokens`、`narrator_max_tokens`）都别设太小，否则正文会被截断。
- 管理指令：`渠道状态`、`切换渠道 <名称/序号>`、`切换渠道 自动`。

---

## 5. 角色设定、世界书与素材

- **角色设定**：包内 `data/role_prompt.txt` 包含歌伊完整人设。部署前请将两处 `0000000000` 和两处「示例昵称」替换为自己的 QQ 号和昵称，并同步修改世界书中的昵称。运行时优先读 `plugin/data/newGeYi/role_prompt.webui.txt`
  （调试台“角色”页保存的就是它），没有才读包内文件；改完发 `重载设定`。
- **世界书**：`data/worldbook.json`（完整世界书）。条目支持关键词触发、`min_stage`/`max_stage`（阶段门槛，低阶段不会进 prompt）、
  `scope`（private/group）、`topic`（每日谈资池）。开启需要 `worldbook_enabled: true`，改完发 `世界书重载`。
- **表情包**：`data/emotes.json`（名称 → 文件 → 使用时机）+ 图片。查找顺序是状态目录 `plugin/data/newGeYi/emote/`、OlivOS 释放目录、包内 `data/emote/`。仓库自带的 22 张是作者自用的示例，换成自己的：改 `emotes.json`，再 `加载表情包 <文件夹>`（按文件名匹配，复制到状态目录），之后 `表情包状态` 检查缺漏。
- **立绘**（仅生图用）：`data/portraits/`，见上。
- 提示词和世界书是你的产品内容，请自行修改；包内已替换个人标识。

---

## 6. 常用指令

> 信息量大的回复（`歌伊状态`、`渠道状态`、各种菜单、`我的记忆`……）会以**图片**发出；指令后面加「文字」可看文字版，如 `渠道状态 文字`。详见 `docs/CARDS.md`。

**独立玩法：** `猜画菜单` · `帮我选菜单`，可直接发 `猜画` 或 `帮我选 火锅 寿司`。

**任何人：** `歌伊菜单` · `歌伊状态` · `我的记忆` / `删除记忆 <序号>` / `忘了我` · `共同经历` / `我的约定` · `叫我 <名字>` · `世界书状态` · `剧情模式开/关` · `歌伊自拍` / `歌伊画图 <画面>` / `歌伊画图额度`

**私聊里（发 `歌伊私聊菜单` 看全部）：** `关系`（看她现在怎么看你，不给数字）· `今日额度` · `新建剧情 / 续接剧情 / 剧情篇章 / 剧情回顾` ·
`沉浸模式开/关` `沉浸状态` `设定角色/场景/关系/约定 <内容>` · `旁白 <想发生什么>` `旁白 继续` `旁白 重来` `撤回旁白` `剧情摘要` ·
`主动私聊开/关` `主动私聊状态` · `陪聊模式 热情/自然/专注` `暂时安静` / `恢复陪聊` `陪聊状态`

**骰主（`owner_ids` 里的人，或 OlivaDice 骰主名单里的人；发 `歌伊管理菜单` 看全部）：** `渠道状态` / `切换渠道 <名称/序号/自动>` · `关系系统开/关` `关系影子开/关` `关系详情 <QQ>` `关系设置 <QQ> <0-5>` ·
`主动影子开/关` `主动观察` · `赞助名单` `赞助加 <QQ> [1/2] [月数]` `赞助续 <QQ> <±月数>` `赞助删 <QQ>` · `休眠开/关` · `语音状态` · `表情包状态` · `面板地址` · `解除静默` · `重载设定` `世界书重载`

**群管或骰主：** `本群被动开/关` `本群主动开/关` · `查看群背景` / `设置群背景 <文本>` · `本群其他AI 添加/删除/列表/清空` · `ai过滤 高/低/关`

---

## 7. 数据、隐私与安全

- **全部数据存本机**：`plugin/data/newGeYi/` 下的 SQLite 数据库 + `config.json`。没有任何遥测，唯一的外部调用是你配置的模型 / NovelAI / TTS 接口。
- **用户数据**：记忆、关系（好感）流水、对话记录都会持久化。用户发 `忘了我` 可清除自己的记忆与关系数据；管理员可 `导出记忆`。
  启用私聊、私聊记忆、好感度前，请先确认你的数据保留与告知方式合规。
- **密钥**：`config.json` 会含渠道密钥，**不要提交或外发**（仓库 `.gitignore` 已排除）。优先用环境变量。
- **调试台**：OlivOS 1.0+ 使用宿主认证的原生插件页面。旧版本地面板只监听 `127.0.0.1`，访问路径带每次启动随机令牌。
  不要把调试台端口映射到公网。
- **内容风险**：QQ 对机器人内容和图片有风控。输出审计、生图的分级规则都是在降低风险，但不能替代你对角色设定和运营场景的判断。
  生图默认只出普通级，内衣款默认不画。
- **主动行为**：主动私聊、主动配图会真的给用户发消息，默认关闭；打开前先用离线验收工具看效果。

---

## 8. 开发与测试

```powershell
# 全量离线测试（首选入口）：用临时隔离状态目录，缺 requests 时自动注入离线桩；不需要真实密钥
python tools/run_webui_tests.py

# 好感度状态机模拟：各类玩家要几天（在 plugin/app 目录下运行，并先把 GEYI_DATA_DIR 指向临时目录，原因见下一条）
set GEYI_DATA_DIR=%TEMP%\geyi_sim
python -m newGeYi.tools.simulate_affection
```

- **导入即副作用**：`import newGeYi` 会在模块级构造运行时并写默认配置。临时脚本在 import 前**必须先设 `GEYI_DATA_DIR`** 指向临时目录。
- 真模型验收工具（只读配置、不发消息）：`tools/probe_private_active.py`（主动私聊文案）、`tools/probe_imagegen.py`（生图画面导演 + 出图）。
- 目录：`context/` 提示词与上下文 · `memory/` 记忆/世界书/篇章 · `relationship/` 好感度 · `routing/` 命令与路由 · `runtime/` 运行时与调度 ·
  `providers/` 模型网关 · `presentation/` 渲染与审计 · `imagegen/` 生图 · `voice/` 语音 · `webui/` 调试台 · `storage/` SQLite · `tests/` 测试 · `docs/` 说明文档。
- 版本规则：小升级加最后一位，新增模块/功能块加倒数第二位；`config.PLUGIN_VERSION` 与 `app.json` 的 `version` 必须一致。

---

## 9. 文档索引与版本记录

文档：[docs/WEBUI.md](docs/WEBUI.md) 调试台 · [docs/IMMERSION_MODE.md](docs/IMMERSION_MODE.md) 沉浸模式 · [docs/NARRATOR.md](docs/NARRATOR.md) 旁白 ·
[docs/STORY_RECAP.md](docs/STORY_RECAP.md) 篇章小结 · [docs/PRIVATE_ACTIVE.md](docs/PRIVATE_ACTIVE.md) 主动私聊 · [docs/IMAGEGEN.md](docs/IMAGEGEN.md) 生图 ·
[docs/SPONSOR_EXPIRY.md](docs/SPONSOR_EXPIRY.md) 赞助时限 · [docs/SLEEP.md](docs/SLEEP.md) 作息 · [docs/META_LEAK.md](docs/META_LEAK.md) 思考泄露防护 ·
[docs/CUSTOM_ALIAS.md](docs/CUSTOM_ALIAS.md) 自定义称呼 · [docs/PRIVATE_MEMORY_SHARE.md](docs/PRIVATE_MEMORY_SHARE.md) 私聊记忆共享 ·
渠道故障转移系列：[熔断](docs/CIRCUIT_BREAKER_v2.9.16.md) · [软降级](docs/FAILOVER_SOFT_HOLD_v2.9.14.md) · [手动切换](docs/FAILOVER_MANUAL_PRIORITY_v2.9.15.md) · [兜底策略](docs/FALLBACK_POLICY_v2.9.17.md)

### 近期更新（完整记录见 [CHANGELOG.md](CHANGELOG.md)）

- **v2.17.x**　生图：「歌伊自拍 / 歌伊画图」+ 主动配图，画面导演 + NovelAI 精确参考，赞助额度；自拍先找上下文、没有就画房间占位；世界书补充条目。
- **v2.16.0**　生图原型：画面导演、立绘三款、锚点标签与验收工具。
- **v2.15.x**　周期性主动私聊改为「随机小事 + 模型发挥」+ 本地校验；思考泄露：规则回声识别 + 重问 + 取台词。
- **v2.14.x**　前后台模型路由彻底分离；升心动的「雷声里的那扇门」事件；普通剧情模式不再拦住升段开场白。
- **v2.13.0**　心动及以上主动私聊、升段剧情主动发起、补触发巡检。
- **v2.12.x**　旁白（沉浸篇章里的跑团主持人）；共同经历/约定治理；修复私聊记忆提炼整批作废。
- **v2.11.0**　沉浸模式、篇章小结、赞助按月计时。
- **v2.10.x**　共同经历与约定记忆；私聊好感度复读判定修复。
- **v2.9.x**　关系系统、作息、渠道熔断与软降级、赞助档位、调试台。

## 许可

本项目维护者有权授权的原创部分采用 [MIT + No Capture（MITNC-1.1）](LICENSE)。这是源码可用许可证。第 2 条定义的排除方以外的用户可按条款商用、修改和再分发。复制或再分发时须保留版权声明、完整许可证、SPDX 标识及相关署名和权利管理信息。此前发布的副本仍适用发布时的许可。

第三方内容沿用各自的授权。此前按 MIT 发布的版本保留原授权。
