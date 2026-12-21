"""本机管理工具，不加载 OlivOS 或服务配置，不监听网络。"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage.safety import LIMITS, ORDINARY_BUDGET, Safety, day_at  # noqa: E402

LABELS = dict(zip(LIMITS, (
    '紧急暂停', '仅白名单', '新群试用小时', '个人每分钟', '群每分钟', '个人跨群每日',
    '个人单群每日', '普通群每日', '新群每日', '新群共享每日', '新群个人每日', '群 Token', '新群 Token',
    '个人 Token', '普通群共享 Token', '普通群共享输出 Token', '普通群共享调用次数', '后台 Token', '发送每分钟',
    '群发送每分钟', '主动每日', '主动间隔秒', '单次预占上限', '后台调用次数', '后台输出 Token',
), strict=True))
MODES = {'normal': '普通', 'allow': '白名单', 'deny': '暂停'}
CLOCK = "datetime(t,'unixepoch','+8 hours')"


def report(safety, name, day):
    day = date.fromisoformat(day).isoformat()
    with closing(sqlite3.connect(safety.path)) as db:
        if name == '限额':
            return ['名称', '当前值', '默认值', '参数'], [
                (LABELS[k], v, LIMITS[k], k) for k, v in safety.settings(db).items()]
        if name == '群管理':
            hours = safety.settings(db)['trial_hours']
            return ['群号', '模式', '首次记录（北京）', '试用状态'], [
                (g, MODES[mode], stamp or '未使用',
                 '免试用' if mode == 'allow' else
                 '试用' if not first or first + hours * 3600 > time.time() else '已结束')
                for g, mode, first, stamp in db.execute(
                    "SELECT g,mode,first,datetime(first,'unixepoch','+8 hours') FROM groups ORDER BY mode,first DESC")]
        if name == '配置记录':
            return ['时间', '项目或群号', '原值', '新值'], list(db.execute(
                f'SELECT {CLOCK},k,old,new FROM changes ORDER BY t DESC'))
        if name == '守卫':
            guard = safety.path.parent.parent / 'BotGuard' / 'guard.sqlite3'
            columns = ['守卫原因', '群号', '用户', '次数']
            if not guard.exists():
                return columns, []
            with closing(sqlite3.connect(guard.as_uri() + '?mode=ro', uri=True)) as other:
                return columns, list(other.execute(
                    "SELECT reason,g,u,n FROM blocked WHERE day=? ORDER BY n DESC", (day,)))
        if name == '拦截':
            return ['原因', '群号', '用户', '次数', '最近一次'], list(db.execute(
                "SELECT reason,g,u,n,datetime(last,'unixepoch','+8 hours') FROM denied WHERE day=? ORDER BY n DESC",
                (day,)))
        if name == '群成员':
            return ['群号', '用户', '调用', '实报输入', '实报输出', '合计占用'], list(db.execute(
                "SELECT g,u,count(*),coalesce(sum(actual_in),0),coalesce(sum(actual_out),0),sum(charge) "
                "FROM ledger WHERE day=? AND g!='' AND u!='' AND kind!='send' "
                "GROUP BY g,u ORDER BY 6 DESC", (day,)))
        if name == '流水':
            return ['编号', '时间', '群号', '用户', '任务', '模型', '状态', '输入', '输出', '缓存', '记账占用'], list(
                db.execute(f"SELECT id,{CLOCK},g,u,kind,model,status,actual_in,actual_out,cached,charge "
                           "FROM ledger WHERE day=? ORDER BY id DESC", (day,)))
        field = {'按群': "coalesce(nullif(g,''),'私聊及系统')", '按人': "coalesce(nullif(u,''),'未归人')",
                 '按任务': 'kind', '按模型': "coalesce(nullif(model,''),'本地或生图')", '总览': "'全部'"}[name]
        return [name, '调用', '发送尝试', '实报输入', '实报输出', '含缓存', '估算及预占', '合计占用'], list(db.execute(
            f"SELECT {field},sum(kind!='send'),sum(kind='send'),coalesce(sum(actual_in),0),"
            "coalesce(sum(actual_out),0),coalesce(sum(cached),0),"
            "sum(CASE WHEN actual_in IS NULL THEN charge ELSE 0 END),sum(charge) "
            "FROM ledger WHERE day=? GROUP BY 1 ORDER BY 8 DESC", (day,)))


VIEWS = ('总览', '按群', '按人', '群成员', '按任务', '按模型', '流水', '拦截', '守卫', '群管理', '限额', '配置记录')


def panel(safety):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title('歌伊 · 安全账本   ' + str(safety.path.parent))
    root.geometry('1220x660')
    status = tk.StringVar()
    ttk.Label(root, textvariable=status, font=('Microsoft YaHei UI', 13, 'bold')).pack(anchor='w', padx=16, pady=12)
    top = ttk.Frame(root)
    top.pack(fill='x', padx=16)
    day = tk.StringVar(value=day_at(time.time()))
    ttk.Entry(top, textvariable=day, width=13).pack(side='left')
    view = tk.StringVar(value='按群')
    table = ttk.Treeview(root, show='headings', selectmode='browse')
    bottom = ttk.Frame(root)
    bottom.pack(side='bottom', fill='x', padx=16, pady=16)
    scrollbar = ttk.Scrollbar(root, command=table.yview)
    scrollbar.pack(side='right', fill='y')
    table.configure(yscrollcommand=scrollbar.set)
    table.pack(fill='both', expand=True, padx=16, pady=10)

    def refresh():
        try:
            columns, rows = report(safety, view.get(), day.get())
            cfg = {row[-1]: row[1] for row in report(safety, '限额', day.get())[1]}
            with closing(sqlite3.connect(safety.path)) as db:
                used = db.execute(
                    f"SELECT coalesce(sum(charge),0) FROM ledger WHERE day=? AND kind!='send' AND {ORDINARY_BUDGET}",
                    (day.get(),),
                ).fetchone()[0]
            status.set('   ·   '.join(['紧急暂停中' if cfg['paused'] else '运行策略已开启',
                                     '仅白名单' if cfg['allow_only'] else '新群试用',
                                     f"普通群共享占用 {used:,} / 当前上限 {cfg['day_tokens']:,} Token"]))
            table.delete(*table.get_children())
            table.configure(columns=columns)
            for col in columns:
                table.heading(col, text=col)
                table.column(col, width=165 if '时间' in col else 86, minwidth=48)
            for row in rows:
                table.insert('', 'end', values=['—' if x is None else x for x in row])
        except (ValueError, sqlite3.Error) as exc:
            messagebox.showerror('读取失败', str(exc))

    def update(key, value):
        try:
            if key in LIMITS:
                value = int(value)
            if messagebox.askyesno('确认立即生效', f'{LABELS.get(key, key)} → {MODES.get(value, value)}'):
                safety.change(key, value)
                view.set('限额' if key in LIMITS else '群管理')
                refresh()
        except (ValueError, sqlite3.Error) as exc:
            messagebox.showerror('设置失败', str(exc))

    for name in VIEWS:
        ttk.Radiobutton(top, text=name, variable=view, value=name, command=refresh).pack(side='left', padx=4)
    ttk.Button(top, text='刷新', command=refresh).pack(side='left')
    controls(bottom, update)
    refresh()
    root.mainloop()


def controls(bar, update):
    from tkinter import ttk

    ttk.Label(bar, text='群号').pack(side='left')
    group = ttk.Entry(bar, width=16)
    group.pack(side='left', padx=4)
    for mode, label in MODES.items():
        ttk.Button(bar, text=label, command=lambda m=mode: update(group.get().strip(), m)).pack(side='left')
    select = ttk.Combobox(bar, values=list(LABELS.values()), state='readonly', width=18)
    select.current(1)
    select.pack(side='left', padx=8)
    value = ttk.Entry(bar, width=12)
    value.pack(side='left')
    ttk.Button(bar, text='应用数值',
               command=lambda: update(list(LABELS)[select.current()], value.get())).pack(side='left')
    ttk.Button(bar, text='紧急暂停', command=lambda: update('paused', 1)).pack(side='right')
    ttk.Button(bar, text='恢复运行', command=lambda: update('paused', 0)).pack(side='right')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path, help='歌伊状态目录')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--set', nargs=2, metavar=('参数或群号', '值'))
    actions.add_argument('--report', choices=VIEWS)
    parser.add_argument('--day', default=day_at(time.time()))
    args = parser.parse_args()
    folder = args.folder.resolve()
    if not (folder / 'safety.sqlite3').is_file():
        parser.error('没有找到已初始化的安全账本，请检查状态目录')
    safety = Safety(folder)
    if args.set:
        key, value = args.set
        safety.change(key, int(value) if key in LIMITS else value)
        print('已更新', key, value)
    elif args.report:
        columns, rows = report(safety, args.report, args.day)
        print(*columns, sep='\t')
        for row in rows:
            print(*row, sep='\t')
    else:
        panel(safety)


if __name__ == '__main__':
    main()
