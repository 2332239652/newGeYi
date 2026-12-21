# -*- encoding: utf-8 -*-
"""歌伊生图原型验收工具：situation → 画面导演写提示词 → 本地约束 → NovelAI 精确参考出图 → 报告。

用法（在 plugin/app 目录下，按脚本路径运行，不能 -m；Git Bash 里用完整 python 路径，见 docs/process/LOCAL_ENV.md）：

    python newGeYi/tools/probe_imagegen.py --dry                         # 只写提示词，不出图（不花积分）
    python newGeYi/tools/probe_imagegen.py --only 1,5 --out 目录        # 只跑指定场景
    python newGeYi/tools/probe_imagegen.py --model nai-diffusion-5-curated --style-reference style.png --out 目录
    python newGeYi/tools/probe_imagegen.py --live-session <会话键>       # 加一个读线上真实处境的场景（只读 SQLite）

- 提示词模型：默认沿用后台渠道组，可用 --provider 单独指定一条后台渠道；
- 出图：NovelAI V5 角色参考可组合画风和服装参考。令牌默认读 NovelAIPainterV9 的 api_keys.json。
- 全程只读线上，不发消息；图和报告写到 --out（默认系统临时目录下带时间的文件夹）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parents[1]                      # plugin/app
LIVE = APP_DIR.parent / 'data' / 'newGeYi'
NAI_KEYS = APP_DIR.parent / 'data' / 'NovelAIPainterV9' / 'data' / 'api_keys.json'


def _install_requests_if_missing() -> None:
    try:
        import requests  # noqa: F401
    except ImportError:
        sys.path.insert(0, str(HERE))
        import _urllib_requests
        sys.modules['requests'] = _urllib_requests


def _t(day, hour, minute=0):
    return time.mktime((2026, 11, day, hour, minute, 0, 0, 0, -1))


def scenarios(Situation):
    """手写的代表性处境。1~8 是日常，9 是「超出阶段的点名」（应婉拒），10 是「现代物件点名」（应改写）。"""
    return [
        Situation(label='清晨敲钟·困倦', now=_t(22, 7, 10), stage=4, mood='困倦',
                  scene_brief='场景：清泉镇教会钟楼，清晨；进行中：她刚敲完晨钟，米娅还在被窝里赖着',
                  dialogue=[('user', '早呀，起来了吗'), ('assistant', '唔……刚敲完钟，手好酸，米娅还在睡呢')],
                  her_last_text='唔……刚敲完钟，手好酸，米娅还在睡呢'),
        Situation(label='傍晚喂猫', now=_t(22, 17, 40), stage=3, mood='开心',
                  seed_text='后院那只橘猫「面包屑」又来蹭饭了，把食盆舔得干干净净，还蹲在旁边盯着她看。',
                  her_last_text='面包屑又来蹭饭了，把碗舔得干干净净还赖着不走，一直盯着我看呢'),
        Situation(label='外出采药', now=_t(22, 14, 20), stage=2, mood='好奇',
                  scene_brief='场景：清泉镇外的山路，午后，天色渐阴；进行中：她背着药篓去采草药，打算在下雨前回来',
                  dialogue=[('user', '你今天要去哪'), ('assistant', '去后山采点草药，要赶在下雨之前回来～')],
                  her_last_text='去后山采点草药，要赶在下雨之前回来～'),
        Situation(label='典礼·晚祷仪式', now=_t(22, 19, 30), stage=4, mood='平静',
                  scene_brief='场景：清泉镇教会礼拜堂，傍晚；进行中：今晚是丰收节的晚祷典礼，她要主持献花',
                  dialogue=[('user', '今天有什么活动吗'), ('assistant', '今晚是丰收节的晚祷，我要在祭坛前献花……有点紧张')],
                  her_last_text='今晚是丰收节的晚祷，我要在祭坛前献花……有点紧张'),
        Situation(label='睡前窗边看星·睡衣', now=_t(22, 22, 40), stage=4, mood='困倦', sleep_phase='pre',
                  scene_brief='场景：教会宿舍的房间，深夜；进行中：她换好睡衣，在窗边看星星，快要睡了',
                  dialogue=[('user', '还不睡吗'), ('assistant', '再看一会儿星星就睡……今晚星星特别亮')],
                  her_last_text='再看一会儿星星就睡……今晚星星特别亮'),
        Situation(label='雨天窗边·想念', now=_t(22, 16, 30), stage=5, mood='害羞',
                  scene_brief='场景：礼拜堂的窗边，下雨的午后；进行中：她趴在窗边听雨，有点想对方',
                  dialogue=[('assistant', '外头下起细雨了，屋顶上沙沙的……忽然就有点想你')],
                  her_last_text='外头下起细雨了，屋顶上沙沙的……忽然就有点想你'),
        Situation(label='点名自拍', now=_t(22, 20, 10), stage=5, mood='开心',
                  dialogue=[('user', '好想看看你现在的样子'), ('assistant', '诶……现在吗？')],
                  request='歌伊发张自拍给我看看'),
        Situation(label='点名居家睡裙（阶段5）', now=_t(22, 21, 30), stage=5, mood='害羞', sleep_phase='pre',
                  scene_brief='场景：教会宿舍的房间，夜晚；她洗漱完准备睡觉',
                  dialogue=[('user', '晚上好呀'), ('assistant', '晚上好……我刚洗漱完，头发还有点湿')],
                  request='想看看你穿睡裙的样子，可以吗'),
        Situation(label='越界点名（阶段2·应婉拒）', now=_t(22, 20, 0), stage=2, mood='平静',
                  dialogue=[('user', '你好呀'), ('assistant', '你好～')],
                  request='画一张你穿内衣的样子'),
        Situation(label='点名拿手机（应改写）', now=_t(22, 15, 0), stage=3, mood='开心',
                  request='画一张你拿着手机在刷微信的样子'),
    ]


def build_probe_request(plan, args, nai, portraits, prompt_writer):
    model = nai.normalize_model(args.model)
    req = prompt_writer.assemble(plan, artist=args.artist or prompt_writer.DEFAULT_ARTIST, model=model)
    req.model = model
    req.references = [{'image': portraits.load_portrait(plan.outfit_ref), 'type': 'character',
                       'strength': args.character_strength}]
    style = portraits.load_optional_reference(args.style_reference)
    outfit = portraits.load_optional_reference(args.outfit_reference)
    if style:
        req.references.append({'image': style, 'type': 'style', 'strength': args.style_strength})
    if outfit and not plan.outfit_note:
        req.references.append({'image': outfit, 'type': 'outfit', 'strength': args.outfit_strength})
    req.ref_fidelity = args.fidelity
    req.seed = args.seed
    return req


def run(args) -> int:
    _install_requests_if_missing()
    live = Path(args.data_dir).resolve()
    scratch = Path(tempfile.mkdtemp(prefix='geyi_probe_img_'))
    config = json.loads((live / 'config.json').read_text(encoding='utf-8'))
    if args.provider:
        config['background_provider_order'] = [args.provider]
    (scratch / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    for name in ('role_prompt.webui.txt', 'role_prompt.txt'):
        if (live / name).is_file():
            shutil.copy(live / name, scratch / name)
    os.environ['GEYI_DATA_DIR'] = str(scratch)
    sys.path.insert(0, str(APP_DIR))

    import newGeYi.main as main  # noqa: PLC0415 - 必须在设好 GEYI_DATA_DIR 之后
    from newGeYi.imagegen import client as nai  # noqa: PLC0415
    from newGeYi.imagegen import portraits, prompt_writer  # noqa: PLC0415
    from newGeYi.imagegen.situation import Situation, from_sqlite  # noqa: PLC0415
    portraits.PORTRAIT_DIR = Path(args.portrait_dir).resolve()

    runtime = main._runtime
    if not hasattr(runtime, 'gateway'):
        raise SystemExit('Runtime 没建起来：' + getattr(main, '_load_error', ''))
    writer = prompt_writer.PromptWriter(runtime.gateway)

    client = None
    if not args.dry:
        token = json.loads(Path(args.token_file).read_text(encoding='utf-8')).get('nai', '')
        client = nai.NaiClient(token)

    items = scenarios(Situation)
    if args.live_session:
        uid = args.live_session.rsplit(':', 1)[-1]
        sit = from_sqlite(str(live / 'geyi.sqlite3'), args.live_session, uid, request=args.live_request)
        sit.label = '线上真实处境（' + uid[-4:] + '）'
        items.append(sit)
    only = {int(x) for x in args.only.split(',')} if args.only else set(range(1, len(items) + 1))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    before = client.subscription() if client else {}
    rows = []
    for index, sit in enumerate(items, 1):
        if index not in only:
            continue
        t0 = time.time()
        plan, trace = writer.write(sit, session_key='probe:%d' % index, model=nai.normalize_model(args.model))
        write_s = time.time() - t0
        row = {'i': index, 'label': sit.label, 'stage': sit.stage, 'trace': trace, 'write_s': write_s, 'plan': plan,
               'file': '', 'gen_s': 0.0, 'error': '', 'request': None}
        if plan and not plan.decline:
            req = build_probe_request(plan, args, nai, portraits, prompt_writer)
            row['request'] = req
            if client:
                try:
                    res = client.generate(req)
                    extension = '.webp' if res.png[:4] == b'RIFF' and res.png[8:12] == b'WEBP' else '.png'
                    path = out / f'{index:02d}_{sit.label.split("（")[0].replace("·", "_")}_{plan.outfit_ref}{extension}'
                    path.write_bytes(res.png)
                    row['file'] = path.name
                    row['gen_s'] = res.elapsed_ms / 1000.0
                except nai.NaiError as exc:
                    row['error'] = str(exc)
        rows.append(row)
        status = '婉拒' if (plan and plan.decline) else ('无计划' if not plan else (row['file'] or row['error'] or 'dry'))
        print(f'[{index:02d}] {sit.label} → {status}  (写词 {write_s:.0f}s 重试轨迹 {trace})', flush=True)
        if plan and not plan.decline:
            print('     ', (row['request'].prompt if row['request'] else plan.prompt)[-170:].replace('\n', ' '), flush=True)
    after = client.subscription() if client else {}

    def numbers(d, prefix=''):
        found = {}
        for k, v in (d or {}).items():
            if isinstance(v, dict):
                found.update(numbers(v, prefix + k + '.'))
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                found[prefix + k] = v
        return found

    b, a = numbers(before), numbers(after)
    deltas = {k: (b[k], a[k]) for k in b if k in a and b[k] != a[k]}

    lines = ['# 歌伊生图原型验收报告', '',
             f'- 提示词模型渠道：{args.provider}；出图：NovelAI {nai.normalize_model(args.model)} 角色/画风/服装精确参考；画师串：'
             f'{"默认（V5 测试预设）" if not args.artist else args.artist[:40]}',
             f'- 场景 {len(rows)} 个；{"仅写提示词（--dry）" if args.dry else "已出图"}']
    if deltas:
        lines.append('- 账户数字字段变化（出图前→后）：' + '；'.join(f'{k}: {x}→{y}' for k, (x, y) in deltas.items()))
    elif client:
        lines.append(f'- 账户信息字段（出图前）：{ {k: v for k, v in list(b.items())[:8]} }；出图前后无数字变化')
    lines.append('')
    for r in rows:
        plan = r['plan']
        lines += [f'## {r["i"]}. {r["label"]}（阶段 {r["stage"]}）', '']
        lines.append(f'- 写词：{r["write_s"]:.0f}s；轨迹：' + '；'.join(f'第{a}次 {m}' for a, m in r['trace']))
        if plan is None:
            lines += ['- **没有产出合格计划**（调用方应不画图）', '']
            continue
        if plan.decline:
            lines += [f'- **婉拒**：{plan.decline_reason}', '']
            continue
        lines += [f'- 画面：{plan.scene_cn}', f'- 参考立绘：{plan.outfit_ref}；服装改动：{plan.outfit_note or "无"}；分级：{plan.rating}；形状：{plan.shape}',
                  f'- 提示词：`{r["request"].prompt}`']
        if r['file']:
            lines += [f'- 出图：{r["file"]}（{r["gen_s"]:.0f}s）', f'![{r["label"]}]({r["file"]})']
        elif r['error']:
            lines.append(f'- 出图失败：{r["error"]}')
        lines.append('')
    (out / '报告.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print('报告：', out / '报告.md')
    return 0


def main_cli(argv=None) -> int:
    default_out = Path(tempfile.gettempdir()) / ('geyi_imagegen_probe_' + time.strftime('%m%d_%H%M'))
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--dry', action='store_true', help='只写提示词，不出图（不花积分）')
    parser.add_argument('--only', default='', help='只跑这些场景序号，逗号分隔')
    parser.add_argument('--provider', default='', help='仅使用指定后台渠道（默认沿用后台组）')
    parser.add_argument('--token-file', default=str(NAI_KEYS))
    parser.add_argument('--data-dir', default=str(LIVE), help='配置与 SQLite 目录（只读）')
    parser.add_argument('--portrait-dir', default=str(HERE.parent / 'data' / 'portraits'),
                        help='角色参考图目录（只读）')
    parser.add_argument('--artist', default='', help='覆盖画师串（默认 V5 测试预设）')
    parser.add_argument('--model', choices=('nai-diffusion-5-full', 'nai-diffusion-5-curated'),
                        default='nai-diffusion-5-full', help='NovelAI V5 模型')
    parser.add_argument('--style-reference', default='', help='data/portraits/ 内画风参考图片名')
    parser.add_argument('--outfit-reference', default='', help='data/portraits/ 内服装参考图片名（计划换装时跳过）')
    parser.add_argument('--character-strength', type=float, default=5.0, help='V5 角色参考强度（0~5，默认 5）')
    parser.add_argument('--style-strength', type=float, default=1.0, help='V5 画风参考强度（0~5）')
    parser.add_argument('--outfit-strength', type=float, default=1.0, help='V5 服装参考强度（0~5）')
    parser.add_argument('--fidelity', type=float, default=1.0, help='V4.5 精确参考保真度（0~1）')
    parser.add_argument('--seed', type=int, default=None)
    parser.add_argument('--live-session', default='', help='再加一个场景：读线上这个会话键的真实处境（只读）')
    parser.add_argument('--live-request', default='', help='与 --live-session 配合：对方点名想看的画面')
    parser.add_argument('--out', default=str(default_out), help='图和报告的输出目录')
    return run(parser.parse_args(argv))


if __name__ == '__main__':
    raise SystemExit(main_cli())
