# 歌伊的联网问答

## 安装与依赖

[newGeYi 本体](../README.md) 管理对话、解析追问并生成回复。[geyi_bili_wanderer](https://github.com/search?q=geyi-bili-wanderer+in%3Aname&type=repositories) 提供 DeepSeek Search / Fetch 客户端、缓存和 B 站视频资料。聊天模型可以使用其他渠道。仅配置本体聊天 API 不会启用联网。

1. 把两个仓库分别放进同一个 OlivOS 进程的 `plugin/app/newGeYi/` 和 `plugin/app/geyi_bili_wanderer/`。下载 ZIP 后请改成这两个目录名，确保各自的 `app.json` 位于目录第一层。
2. 在本体配置中设置聊天模型。在 `plugin/data/geyi_bili_wanderer/config.json` 中设 `web_search_enabled` 为 `true`，填写 `deepseek_search_api_key`。已有配置请只改这两项。搜索无需 B 站 Cookie，也无需开启 `auto_wander_enabled`。
3. 重载两个插件。日志出现「全网感知与B站多模态已挂载至主进程」说明连接成功。密钥是否可用还需实测。若显示「独立运行模式」，请检查本体是否已在同一进程初始化，再重载漫游插件。

**验证**　先问「歌伊查一下上海天气」，再问「歌伊，那明天呢？」。第一次可触发快捷搜索，追问时模型按需补查，已有资料足够时可直接回答。更新前后本体都标为 v2.27.4，请确认本体含 `runtime/model_search.py`，漫游插件含 `core/web_context.py` 和 `core/network_client.py`。

**数据与费用**　快捷搜索会向 DeepSeek 发送查询词和原消息前 120 个字符，网页抓取会发送链接。模型自主补查只提交提取的关键词，仍可能含有误提取的私人信息。请勿提交敏感内容。补查会增加一次模型回答请求，搜索和模型调用可能产生费用。要停用这两条搜索路径和网页抓取，请关闭 `web_search_enabled` 并重载。

## 工作流程

歌伊沿用 geyi_bili_wanderer 挂载的 WebContext 和 web_search_enabled 开关，无需为歌伊本体另配搜索密钥。只有已进入聊天生成流程的消息才会走下面的步骤，群聊发言策略保持不变。

1. 原有快捷词、新闻提问和链接解析继续由 resolve_for_message 处理。资料足够时直接回答。
2. 对于需要核实的问题，模型可以结合当前会话的历史、发言人和引用，单独输出 `[SEARCH:公开关键词]`。例如上文提到上海天气，下一句“明天呢？”可补全成“上海 明天天气”。多人同时聊天、指代不清时应先询问。
3. 本体检查标记格式、常见敏感字段、会话代际和额度。自主搜索只将关键词交给已有的 client.search，取至多三条摘要，作为外部资料附在原问题后。关键词过滤只能覆盖部分敏感信息，仍需注意模型可能误提取。旧快捷规则的参数由漫游插件管理。
4. 每个聊天任务最多新增一次自主检索，主动升级和改写复用该次资料。搜索后增加一次回答请求，沿用模型偏好和群额度。没有结果时要求说明未查实。二次搜索标记不会发到 QQ。未挂载、关闭搜索或主动影子模式时不提供自主搜索。
5. 群聊和私聊中，模型判断对方是在提问或追问时，可按需要展开说明，无需先联网。普通闲聊沿用简短风格。max_reply_chars 和 fast_max_tokens 仍然有效。

## 验证

在 newGeYi 的父目录运行 `python -m unittest newGeYi.tests.test_model_search`。测试使用模拟模型、检索服务和 QQ 发送接口。上线后可用“歌伊查一下上海天气”验证快捷规则，再用“歌伊，那明天呢？”检查上下文关联。日志“自主搜索返回 N 条有效摘要”仅记录结果数量。模型根据上下文决定是否补查，前一轮已有明日预报时可以直接回答。
