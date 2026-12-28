# 歌伊公开版打包

仅在已经脱敏的公开仓库运行。不要把运行状态、个人配置、私人立绘或密钥提交到 Git。测试时使用 Python 3.11、requests 和 Pillow。安装包需要中文字体才能渲染中文卡片。

1. 核对 app.json、config.py、README.md、CHANGELOG.md 同版，svn 比前次发布大。公开仓库目录名为 newGeYi。更新 olivos-plugin.json 和 market/ 里的合成示例。
2. 在仓库根目录运行 `python tools/run_webui_tests.py`、`python tools/market/build.py ../dist` 和 `python tools/market/smoke.py ../dist/newGeYi.opk`。构建读取 Git 跟踪文件，新增文件需先纳入版本管理。产物在仓库外，包含安装包、SHA-256、Release 文案和市场登记草案。
3. 在最新 OlivOSPluginHub 的独立工作目录仅加入 `plugins/newGeYi/entry.json`。以与该仓库同级的 dist 为例，执行 `python scripts/validate_entry.py plugins/newGeYi/entry.json --offline --manifest-dir ../dist/manifests --asset-fixture-dir ../dist`。已有条目升级时要先合并历史版本，不能直接覆盖原有发布记录。
4. GitHub Actions 的 GeYi OPK 工作流可手动执行预检，只上传构建产物。推送 main 上经过审核的 vX.Y.Z 标签后才创建 GitHub Release，上传裸 newGeYi.opk 和校验文件。不要重用已有版本号。打包器来自 olivos-plugin-developer 1.4.0，授权见本目录 LICENSE。
5. 市场投稿独立人工确认。以真正上传的附件为准，从同次工作流产物取 entry.json，复核下载文件大小与摘要。正式提交前使用当前市场仓库运行 `python scripts/validate_entry.py plugins/newGeYi/entry.json`。通过后在市场仓库只提交这一份 JSON。工作流没有跨仓库写权限，不会自行创建市场 PR。

论坛、主页和赞助链接不参与插件运行。插件引用的第三方资产沿用各自授权。
