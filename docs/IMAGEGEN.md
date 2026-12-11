# 歌伊生图（v2.16.0 原型 → v2.17.0 接入运行时，2026-11-22）

**状态：运行时已接入 NovelAI V5，默认关闭**（`image_gen_enabled=false`）。默认模型为 V5 Full，可切换 V5 Curated；V4.5 Full 保留兼容。画面生成在 `imagegen/`，接入层在 `runtime/image_service.py`，验收工具 `tools/probe_imagegen.py`。

## 骰主定下的口径（2026-11-22）

- 画面里有歌伊就**必须**带参考图生图以保证角色一致，积分消耗不计较；外观交给 **NovelAI 精确参考**（Character Reference），
  避免把修女服换成常规款式。四款立绘：`standard` 标准修女服 / `travel` 出行服 / `ceremony` 典礼礼服 / `casual` 蓝白连衣裙常服（`data/portraits/*.jpg`，由原图缩到 ≤1024×1536）。
- 提示词**不用固定词表**，靠提示词约束 + 本地硬规则兜底；歌伊不是很公开，风险管控适度。
- 尺度基本健全，可按好感度放行带一点私密感的居家衣着，但不超过大众级审核界限；额度主要由赞助控制（尚未实现）。

## 结构

```
Situation(此刻的处境) ──► PromptWriter(后台模型, kind=image_prompt) ──► ScenePlan(JSON)
                              │ validate(本地硬规则，不过带原因重写一次，仍不过 → 不画)
                              ▼
                      assemble(画师串 + rating + 明确的临时换装 + 画面；负面词按分级加固)
                              ▼
                  NaiClient.generate(+ V5 Full/Curated 与角色、画风、服装组合精确参考) ──► PNG
```

- `situation.py`：`Situation`（时间、作息、阶段、心情、状态纸条、最近对话、她刚说的话、今天的小事、对方点名的画面）+ `from_sqlite`（只读取线上真实处境，评估用）。
- `prompt_writer.py`：`SYSTEM_PROMPT`（画面导演）、`parse_plan` / `validate` / `assemble` / `PromptWriter`。输出 JSON：
  `decline`（超出阶段的点名 → 用歌伊口吻婉拒，不画）、`outfit_ref`（选哪款立绘）、`outfit_note`（**只有真换了衣服才写**）、`rating`、`shape`、`prompt`、`negative`、`scene_cn`。
- `portraits.py`：四款立绘与适用场景。
- `client.py`：积分站开放接口客户端，移植自 NovelAIPainterV8（`/v1/ai/generate-image` + `director_reference_*`，参考图先贴黑底画布，POST 不重放，连接失败才换备用域名）。
  支持 `nai-diffusion-5-full`、`nai-diffusion-5-curated`，以及兼容选项 `nai-diffusion-4-5-full`；V5 的角色、画风、服装参考可以同请求组合，`outfit` 映射为 API 的 `costume` 类型，V4.5 继续使用旧 fidelity 语义。
  不读写任何密钥文件，token 由调用方传入。
- `image_prompt` 走后台模型渠道组，按后台排序和故障转移配置选用渠道。已有后台渠道无需补配调用类型。
- 画面导演模板只描述写词任务，分级和内容规则由计划校验处理。

## 画风选择

| 编号 | 画风 |
|---|---|
| 1 | 高饱和 |
| 2 | 图鉴 09 |
| 3 | 社区 A |

发「歌伊自拍 1」或「歌伊画图 2 在窗边喝茶」可为本次请求选画风。自拍也接受「歌伊自拍1」。省略编号时使用当前默认画风。

## 模型与组合参考

- 默认模型：`nai-diffusion-5-full`；调试台「歌伊生图」的 `image_gen_model` 支持 V5 Full、V5 Curated 和 V4.5 Full 兼容选项。
- 画面导演可以在休息日、闲逛、茶歇等轻松场景选用 `casual`。缺少常服图时回退到标准修女服。无上下文的自拍仍选标准款。
- 角色始终采用 `outfit_ref` 对应的 `data/portraits/` 立绘。可选 `image_style_reference` 与 `image_outfit_reference` 也填写该目录下文件名，允许与角色参考同时提交；V5 角色参考使用最高强度 5；可选画风和服装参考保持 1。V4.5 兼容模式的角色参考强度为 1。
- 人物身份、外貌、体型、饰品和立绘服装全部由精确参考提供。提示词写动作、表情、构图、场景和画风。
- `outfit_note` 非空代表情境明确的临时换装，此时省略配置的服装参考，避免它与明确换装要求冲突。V5 服装参考由客户端映射到 API 的 `costume` 描述；V4.5 仍按旧 character reference 兼容处理。
- 角色与画风参考仍参与图像生成的实际积分计费，模型选择不会改变 quota 记账规则；验收出图前使用 `tools/probe_imagegen.py --dry` 先看提示词与组合配置。

## 本地硬规则（`validate`）

- **硬禁止**（任何阶段）：裸体/露点/性相关词/未成年向标签（loli、shota、child…）。
- **现代物件**：手机、电脑、屏幕、相机、selfie ——她的世界没有；点名「自拍」写成面向镜头的近景，点名「拿手机刷微信」被改写成「读信」。
- **按阶段分档**：≤3 只能 `general`、日常衣着；4（心动）起允许 `sensitive` 档的睡裙/泳装/吊带；5（特别的人）起允许内衣款睡衣一类（词表见 `_TIER_*`）。
  带私密感的衣着必须标 `sensitive`；`rating:` 标签和画师串由代码加，不让模型写。
- 负面词采用画面导演给出的额外词和通用画质词。分级继续写入 `rating:` 标签。

## 实测（2026-11-22，gemini-3.8-flash low 写词 + NAI V4.5 Full 精确参考，832×1216）

以下记录为 V4.5 历史对照，当时使用的文字锚点已移除。

10 个手写处境，9 张出图（1 条越界点名被婉拒）。**每张 5 积分**（2698→2653），写词 5~10s、出图 11~15s，单张总耗时约 20~25s。

| 发现 | 处理 |
|---|---|
| 标准服/典礼服的全身、半身：头纱、领结、金十字、束腰、红斗篷、桂冠、百合都稳 | — |
| **近景会掉细节**：发色变银灰、头纱变贝雷帽、十字变星星、耳朵变尖（第一轮 #6/#7/#10） | 代码加锚点 `1.2::blue hair::, very long hair, green eyes` + 每款最易掉的服装件；负面加 `pointy ears, elf ears, beret`；提示词要求镜头至少 upper body 且让服装可见 |
| **出行服立绘本身发色偏白青**，模型照画（第一轮 #3 画成银发） | 同上的发色锚点；第二轮已是蓝发、服装/法杖/披巾/小白花齐全 |
| 换睡裙：`outfit_note` 能覆盖参考服装，头纱随之去掉；发色在夜景光线下偏紫 | 换衣服时不加服装锚点，只保留发色瞳色 |
| 模型曾「自作主张」给人换睡裙（点名自拍时） | 提示词加「必须有依据才换衣服」 |
| 睡裙/泳装第一次常漏标 `sensitive` | 提示词明确；漏了本地校验会打回重写 |

第二轮（锚点修复后）#3/#6/#7/#10 全部达标：蓝发、头纱+黑蝴蝶结+金十字+领结、无尖耳/贝雷帽。

## 用法

```bash
# 在 plugin/app 目录，按脚本路径运行（不能 -m）
python newGeYi/tools/probe_imagegen.py --dry                  # 只写提示词，不出图（不花积分）
python newGeYi/tools/probe_imagegen.py --only 3,6 --out 目录   # 出图（每张 5 积分）
python newGeYi/tools/probe_imagegen.py --live-session <会话键> --live-request "想看看你现在的样子"   # 读线上真实处境（只读）
```

写词默认沿用后台模型组，可用 `--provider` 指定单条后台渠道。出图 token 默认从画图插件的配置读取。

## 运行时接入（v2.17.0）

| 项 | 规则 |
|---|---|
| 触发 | 私聊/群聊「歌伊自拍」「歌伊画图 <画面>」；「歌伊画图额度」查用量（指令参数由登记表处理，「歌伊画画好看吗」不会误触） |
| 资格 | 仅赞助者：每周额度，二档/一档默认都是 40 张/周（`image_weekly_quota_tier2/tier1`，周一零点重置），到期失效（经 `sponsors.tier_of`）；骰主不限；非赞助者友好提示、不扣额度 |
| 计数 | 用户额度按本地周（周一起算）、主动配图按本地日期，都按人（QQ 号），群聊私聊共用；先占位后生图，失败/婉拒/发送被拒退回（`imagegen/quota.py`） |
| 歌伊主动 | 周期性主动私聊发出后按 `image_proactive_chance`（0.35）带一张日常图；不占用户额度；每人每天最多 `image_proactive_daily_per_user`（1）；失败/婉拒静默；默认关 |
| 尺度 | 群聊阶段按 3 封顶（只出普通级）；主动配图按 3 封顶；私聊按真实阶段（豁免者按 4）；内衣款默认不画（`image_allow_intimate=false`） |
| 并发 | 独立线程池（`image_max_concurrent` 2），排队上限 `image_max_pending` 6，同一人同时一张，冷却 `image_user_cooldown_seconds` 20 秒；睡着/静默期不接 |
| 自拍上下文 | 「歌伊自拍」先找上下文（新鲜状态纸条 / 2 小时内对话 / 她刚说的话 / 主动私聊的小事），有就走画面导演；**都没有就画简单的房间自拍占位**（`prompt_writer.placeholder_plan`，不调写词模型）；「歌伊画图 <画面>」总是走画面导演 |
| 发送 | 先回一句拍照口吻的话（`ACK_SELFIE/ACK_SCENE` 随机，如「📸 等我整理下头纱～」，不说「在画/生图」），画完单独发 JPEG（`[CQ:image,file=file:///…]`，与表情同一条发送路径）；群里 @ 请求者；画完在对话记录里记「给对方发了一张图：…」 |
| 日志 | `生图完成 | 来源=用户/主动 | …尾号 | 阶段 | 立绘 | 分级 | 写词重试 | 耗时 | 画面`；失败原因：`生图失败/生图通道不可用/画面导演没写出合格计划/图片发送被拒` |

## 还没做的

- 旁白配图 / 升段 CG 收藏等入口；
- 全站日上限与积分余额兜底（`/v1/user/subscription` 能读到 `remainingPoints`，积分低于阈值自动停）；
- 发送前的视觉审核（阶段 ≥4 的私密感衣着）、图库预渲染；
- 用户自带参考图及自定义画师串。
