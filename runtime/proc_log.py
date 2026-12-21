import logging
import traceback


class _ProcLogHandler(logging.Handler):
    """把插件 logger 的记录转发到 OlivOS 日志。

    插件里到处是 `logger.warning('记忆提炼未完成…')` / `logger.exception(...)`，
    但 OlivOS 只记录 proc.log 的输出，**这些告警在日志文件里一条都看不到**——
    线上排查「记忆提炼一半失败」时，翻遍两天日志找不到任何线索，只能靠数据库反推。

    ⚠️ 2026-11-01 修正：`Proc.log` 的档位在本机 OlivOS（0.11.81）上**只有 2 会落到文件**
    （2 → `[INFO]`）；0/1/3 这些档位实测一条都不会写进日志。原来这里把 WARNING 映射成 1，
    于是「额度用完 / 模型报错 / 会话任务失败 / 配置缺键」这些**最该看见的告警全被静默吞掉**——
    翻遍 2026-09 至今的全部日志，newGeYi 的 WARN/ERROR 行数为 0，就是这么来的。
    现在一律用档位 2，把级别和异常栈写进正文：宁可多一行前缀，也不能再让报错无声消失。
    """

    LEVEL_TAGS = {
        logging.DEBUG: '[DEBUG] ',
        logging.INFO: '',
        logging.WARNING: '[WARN] ',
        logging.ERROR: '[ERROR] ',
        logging.CRITICAL: '[CRIT] ',
    }

    def __init__(self, runtime):
        super().__init__(level=logging.INFO)
        self.runtime = runtime

    def emit(self, record):
        try:
            name = record.name.split('.')[-1]
            # INFO 保持原格式（`[newGeYi] [router] …`，老日志里的 grep 还认它）；
            # WARNING 及以上加标记，一眼能看出「这行是告警」。
            tag = self.LEVEL_TAGS.get(record.levelno, '[WARN] ')
            text = '[%s] %s%s' % (name, tag, record.getMessage())
            if record.exc_info:
                # logger.exception 的价值全在栈里；以前只转发 getMessage()，栈直接丢了
                text += '\n' + ''.join(traceback.format_exception(*record.exc_info)).rstrip()
            self.runtime.log(2, text)
        except Exception:  # noqa: BLE001 - 日志转发失败绝不能反过来影响业务
            self.handleError(record)
