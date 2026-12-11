# 角色立绘（精确参考用）

生图功能（`image_gen_enabled`）用 NovelAI 的「精确参考」锁定角色外貌与服装，需要你自己的角色立绘。
**开源仓库不附带立绘**；没有 `standard.jpg` 时生图功能不会开放。

把参考图放在本目录（可以只放 `standard.jpg`，缺的款式会退回标准款）：

| 文件 | 用途 |
|---|---|
| `standard.jpg` | 标准服装，教会日常、值勤、默认样子（**必需**） |
| `travel.jpg` | 出行服：外出、野外、赶路 |
| `ceremony.jpg` | 礼服：典礼、仪式、节日 |
| `casual.jpg` | 休闲常服：休息日、闲逛、买花、茶歇 |

建议：全身或大半身、背景干净、竖图，长边 ≤ 1536 像素（程序会缩放并贴到黑底画布）。
换成自己的角色后，请同步修改 `imagegen/portraits.py` 里各款的用途描述，
以及 `imagegen/prompt_writer.py` 里 `SYSTEM_PROMPT` 开头对角色和世界观的描述；改完用 `tools/probe_imagegen.py` 看图验收。
