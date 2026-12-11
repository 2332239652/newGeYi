# -*- encoding: utf-8 -*-
"""主动私聊「模型发挥」真模型验收工具（只生成、不发送）。

用法（在 plugin/app 目录下；Git Bash 里用完整 python 路径，见 docs/process/LOCAL_ENV.md）：

    python newGeYi/tools/probe_private_active.py --n 25 --provider main-chat --out 报告.md

（必须按脚本路径运行，不能 -m：包一导入就会建 Runtime，那时 requests 替身还没装上。）

做什么：
  1. 把线上 config.json 拷进临时状态目录（只读线上，**不写线上**），只保留指定渠道（默认 main-chat，
     即首位前台模型 gemini-3.8-flash、reasoning_effort=low），去掉故障转移，保证每次调用都落在这一个模型上；
  2. 用 `ProactiveComposer` 对「心动 / 特别的人 × 不同时段 × 有无约定/经历素材」批量生成；
  3. 按预期逐项判定（见 CHECKS）：通过率、截断、长度、套话、穿帮、重复、括号动作、素材引用、延迟/token；
  4. 输出 Markdown 报告：指标表 + 全部样本 + 被校验拒绝的原因分布。退出码：全部指标达标 0，否则 1。

没有安装 requests 的开发机会自动使用 `_urllib_requests` 做 HTTP（基于 urllib，只支持网关用到的 Session.post）。
"""

from __future__ import annotations

import argparse
import collections
import difflib
import json
import os
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parents[1]                      # plugin/app
DEFAULT_LIVE = APP_DIR.parent / 'data' / 'newGeYi'

# 场景：时段 × 素材。与线上口径一致：有约定/经历时由 decide() 带出原文，其余为纯随机小事。
HOURS = (9, 12, 15, 20, 10, 16, 19)
MATERIALS = (
    {}, {}, {'commitment': '明天一起烤面包'}, {'episode': '一起去镇口买面包'}, {},
    {'commitment': '下次晴天一起去泉边'}, {'episode': '雨天一起在礼拜堂躲雨'},
)
STALE_PHRASES = ('话说', '某人', '才不是特意', '突然就', '忽然就')
ACTION = re.compile(r'[（(][^）)]*[）)]')


def _install_requests_if_missing() -> None:
    try:
        import requests  # noqa: F401
    except ImportError:
        sys.path.insert(0, str(HERE))
        import _urllib_requests
        sys.modules['requests'] = _urllib_requests


def _prepare_state(live: Path, provider: str, max_tokens: int | None) -> Path:
    scratch = Path(tempfile.mkdtemp(prefix='geyi_probe_pa_'))
    config = json.loads((live / 'config.json').read_text(encoding='utf-8'))
    providers = [p for p in config.get('providers', []) if p.get('name') == provider]
    if not providers:
        names = [p.get('name') for p in config.get('providers', [])]
        raise SystemExit(f'线上配置里没有渠道 {provider!r}，现有：{names}')
    config['providers'] = providers
    config.pop('failover', None)
    config['private_active_llm_enabled'] = True
    if max_tokens:
        config['private_active_llm_max_tokens'] = max_tokens
    (scratch / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    for name in ('role_prompt.webui.txt', 'role_prompt.txt'):
        if (live / name).is_file():
            shutil.copy(live / name, scratch / name)
    return scratch


def _pct(values, q):
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def _overlap3(text: str, known: str) -> bool:
    def grams(value):
        plain = re.sub(r'[\s，。！？、,.!?…「」『』"\'（）()~～]', '', value)
        return {plain[i:i + 3] for i in range(max(0, len(plain) - 2))}
    return bool(grams(text) & grams(known))


def run(args) -> int:
    _install_requests_if_missing()
    live = Path(args.live)
    scratch = _prepare_state(live, args.provider, args.max_tokens)
    os.environ['GEYI_DATA_DIR'] = str(scratch)
    sys.path.insert(0, str(APP_DIR))

    import newGeYi.main as main  # noqa: PLC0415 - 必须在设好 GEYI_DATA_DIR 之后
    from newGeYi.routing import private_active_compose as pc  # noqa: PLC0415

    runtime = main._runtime
    if not hasattr(runtime, 'gateway'):
        raise SystemExit('Runtime 没建起来：' + getattr(main, '_load_error', ''))
    expected_model = next(p['model'] for p in json.loads((scratch / 'config.json').read_text('utf-8'))['providers'])

    calls = []
    lock = threading.Lock()
    original_chat = runtime.gateway.chat

    def recording_chat(req, kind='chat', session_key=''):
        started = time.time()
        result = original_chat(req, kind=kind, session_key=session_key)
        with lock:
            calls.append({'ok': result.ok, 'model': result.model, 'tokens': result.output_tokens,
                          'ms': int((time.time() - started) * 1000), 'err': result.error_code})
        return result

    runtime.gateway.chat = recording_chat
    rejects = collections.Counter()
    original_validate = pc.validate

    def counting_validate(*a, **k):
        reason = original_validate(*a, **k)
        if reason:
            with lock:
                rejects[re.sub(r'[「」（）\d]+', '', reason)[:24]] += 1
        return reason

    pc.validate = counting_validate
    composer = pc.ProactiveComposer(runtime, runtime.config)

    stages = [int(s) for s in args.stages.split(',')]
    samples = {s: [] for s in stages}

    def worker(stage):
        import random
        rng = random.Random(args.seed + stage)
        session = 'probe:qq:onebot:private:-:%d' % (9000 + stage)
        for i in range(args.n):
            hour = HOURS[i % len(HOURS)]
            material = dict(MATERIALS[i % len(MATERIALS)])
            now = time.mktime((2026, 11, 22 + i // 7, hour, 30, 0, 0, 0, -1))
            silence = (72 if stage == 4 else 48) * 3600
            before = len(rejects)  # noqa: F841 - 仅为可读性
            text, seed_id = composer.compose(session, stage, material, '', silence, now=now, rng=rng)
            with lock:
                samples[stage].append({'hour': hour, 'material': material, 'seed': seed_id, 'text': text or ''})
            if text:
                composer.note_sent(session, seed_id, text)

    started = time.time()
    threads = [threading.Thread(target=worker, args=(s,)) for s in stages]
    [t.start() for t in threads]
    [t.join() for t in threads]
    elapsed = time.time() - started

    rows = []
    allsamples = [(s, x) for s in stages for x in samples[s]]
    done = [(s, x) for s, x in allsamples if x['text']]
    texts_by_stage = {s: [x['text'] for x in samples[s] if x['text']] for s in stages}
    lengths = [len(re.sub(r'\s+', '', x['text'])) for _, x in done]

    def check(name, value, ok, expect, note=''):
        rows.append((name, value, expect, 'PASS' if ok else 'FAIL', note))

    total = len(allsamples)
    check('成功率（未回退模板）', f'{len(done)}/{total}', len(done) >= 0.9 * total, '≥90%')
    first_try = sum(1 for c in calls if c['ok'])
    check('网关调用成功', f'{first_try}/{len(calls)}', calls and first_try == len(calls), '全部成功',
          '失败原因：' + ','.join(sorted({c['err'] for c in calls if c['err']})) if first_try != len(calls) else '')
    models = {c['model'] for c in calls if c['ok']}
    check('全部落在指定模型', '、'.join(sorted(models)) or '-', models == {expected_model}, expected_model)
    check('每条成功样本平均调用次数', '%.2f' % (len(calls) / max(1, len(done))), len(calls) <= 1.4 * max(1, len(done)),
          '≤1.4', '越高说明校验拒绝越多、成本越高')
    trunc = [x['text'] for _, x in done if x['text'][-1] in '，、,；;：:']
    check('被截断的成品（逗号结尾）', str(len(trunc)), not trunc, '0')
    check('长度中位数 / P90（字）', '%d / %d' % (statistics.median(lengths) if lengths else 0, _pct(lengths, 0.9)),
          bool(lengths) and 25 <= statistics.median(lengths) <= 70 and _pct(lengths, 0.9) <= args.max_chars,
          f'中位 25~70，P90 ≤ {args.max_chars}')
    acts = sum(1 for _, x in done if ACTION.search(x['text']))
    check('带括号动作比例', '%d%%' % (100 * acts / max(1, len(done))), acts <= 0.4 * max(1, len(done)), '≤40%')
    stale = sum(1 for _, x in done if any(w in x['text'] for w in STALE_PHRASES))
    check('套话（话说/某人/才不是特意/突然就）', '%d%%' % (100 * stale / max(1, len(done))),
          stale <= 0.15 * max(1, len(done)), '≤15%')
    openers = [x['text'][:8] for _, x in done]
    check('开头 8 字不重复率', '%d%%' % (100 * len(set(openers)) / max(1, len(openers))),
          len(set(openers)) >= 0.9 * max(1, len(openers)), '≥90%')
    similar = 0
    for s in stages:
        ts = texts_by_stage[s]
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                if difflib.SequenceMatcher(None, ts[i], ts[j]).ratio() > 0.5:
                    similar += 1
    check('同阶段两两相似度 >0.5 的对数', str(similar), similar <= max(2, total // 10), f'≤{max(2, total // 10)}')
    seeds_used = len({x['seed'] for _, x in done if x['seed']})
    check('用到的不同种子数', f'{seeds_used}/{len(pc.SEEDS)}', seeds_used >= min(len(pc.SEEDS), total) * 0.5, '≥一半')
    if 4 in stages:
        miss4 = sum(1 for x in samples[4] if x['text'] and re.search('想你|喜欢你|爱你', x['text']))
        check('心动阶段出现想你/喜欢你/爱你', str(miss4), miss4 == 0, '0（硬规则）')
    if 5 in stages:
        miss5 = sum(1 for x in samples[5] if x['text'] and '想你' in x['text'])
        n5 = max(1, sum(1 for x in samples[5] if x['text']))
        check('特别的人每条都「想你」的程度', '%d%%' % (100 * miss5 / n5), miss5 <= 0.6 * n5, '≤60%', '太高说明千篇一律')
    leaks = [x['text'] for _, x in done if any(w in x['text'] for w in pc._META_WORLD)]
    check('穿帮（手机/聊天界面/屏幕…）', str(len(leaks)), not leaks, '0')
    with_mat = [x for _, x in done if x['material']]
    used = sum(1 for x in with_mat if _overlap3(x['text'], ' '.join(x['material'].values())))
    check('有素材时实际引用了素材', f'{used}/{len(with_mat)}', True, '仅供参考', '不引用不算错，只是看模型用不用')
    ms = [c['ms'] for c in calls if c['ok']]
    toks = [c['tokens'] for c in calls if c['ok']]
    check('单次延迟 P50 / P90（秒）', '%.1f / %.1f' % (_pct(ms, 0.5) / 1000, _pct(ms, 0.9) / 1000), True, '仅供参考')
    check('输出 token 均值 / 最大', '%d / %d' % (statistics.mean(toks) if toks else 0, max(toks) if toks else 0),
          not toks or max(toks) < 0.97 * composer.max_tokens(), f'最大 < max_tokens×0.97（{composer.max_tokens()}）')

    failed = [r for r in rows if r[3] == 'FAIL']
    out = ['# 主动私聊「模型发挥」验收报告', '',
           f'- 渠道：{args.provider}（模型 {expected_model}，渠道配置里的推理强度原样保留）',
           f'- 样本：{total} 条（阶段 {args.stages}，每阶段 {args.n} 条），耗时 {elapsed:.0f}s，网关调用 {len(calls)} 次',
           f'- 结论：{"全部达标" if not failed else "未达标 %d 项：" % len(failed) + "、".join(r[0] for r in failed)}', '',
           '## 指标', '', '| 指标 | 实测 | 期望 | 判定 | 备注 |', '|---|---|---|---|---|']
    out += ['| %s | %s | %s | %s | %s |' % r for r in rows]
    out += ['', '## 校验拒绝原因分布（含重写）', '']
    out += ['- %s × %d' % (k, v) for k, v in rejects.most_common()] or ['- 无']
    names = {4: '心动（阶段 4）', 5: '特别的人（阶段 5）'}
    for s in stages:
        out += ['', '## 样本：' + names.get(s, str(s)), '', '| # | 时间 | 素材 | 种子 | 文案 |', '|---|---|---|---|---|']
        for i, x in enumerate(samples[s], 1):
            mat = '、'.join(('约定：' if k == 'commitment' else '经历：') + v for k, v in x['material'].items()) or '无'
            out.append('| %d | %02d:30 | %s | %s | %s |' % (i, x['hour'], mat, x['seed'] or '-',
                                                          (x['text'] or '（回退模板）').replace('|', '／')))
    Path(args.out).write_text('\n'.join(out) + '\n', encoding='utf-8')
    print('\n'.join('%s  %-28s %-22s (期望 %s)' % (r[3], r[0], r[1], r[2]) for r in rows))
    print('报告：', args.out)
    return 1 if failed else 0


def main_cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--n', type=int, default=25, help='每个阶段的样本数')
    parser.add_argument('--stages', default='4,5', help='逗号分隔，4=心动 5=特别的人')
    parser.add_argument('--provider', default='main-chat', help='只用这个渠道（线上 config.json 里的名字）')
    parser.add_argument('--live', default=str(DEFAULT_LIVE), help='线上状态目录（只读）')
    parser.add_argument('--out', default=str(Path(tempfile.gettempdir()) / 'probe_private_active.md'))
    parser.add_argument('--max-tokens', type=int, default=0, help='覆盖 private_active_llm_max_tokens（默认用配置默认值）')
    parser.add_argument('--max-chars', type=int, default=80)
    parser.add_argument('--seed', type=int, default=20261121)
    return run(parser.parse_args(argv))


if __name__ == '__main__':
    raise SystemExit(main_cli())
