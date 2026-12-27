"""事件取词、对象和改约判断。"""
import re

_GENERIC = re.compile(r'明天|后天|昨天|今天|两人|双方|我们|你们|一起|约好|约定|答应|承诺|保证|确认|确实|记得|'
                      r'已经|完成|结果|收到|成功|取消|撤回|上次|后来|这次|本人|对方|歌伊|用户|'
                      r'可以|帮你|陪你|给你|我会|好了')


_LIGHT_CHARS = set('去来做到在是有没不都很太也又就才还再把被让给向往从跟和与或对说讲问想觉得'
                   '要能会好吧呢吗嘛呀啊哦嗯啦哈着过')


def _clean_text(text):
    clean = _GENERIC.sub('', str(text)).lower()
    return re.sub(r'[的了我你他她和与再吧呀啊会要把将就都也很在是说过着]', '', clean)


def _anchors(text):
    clean = _clean_text(text)
    parts = re.findall(r'[\u4e00-\u9fff]+|[a-z0-9_]{3,}', clean)
    return {p[i:i+2] for p in parts if re.search(r'[\u4e00-\u9fff]', p) for i in range(len(p)-1)} | {
        p for p in parts if not re.search(r'[\u4e00-\u9fff]', p)}


def _replacement(prior, user):
    return any(re.search(r'改为|改成|换成|改到|换到|改约|推迟|提前|改期|取代|代替|改一下', e['quote'])
               and not re.search(r'不改|不用改|别改|没有改|另外|还要|再加', e['quote'])
               and _anchors(prior['content']) & _anchors(e['quote']) for e in user)


def _content_chars(text):
    return {ch for ch in re.findall(r'[\u4e00-\u9fff]', _clean_text(text)) if ch not in _LIGHT_CHARS}


def _related(text, target):
    keys = _anchors(target)
    if bool(keys) and len(keys & _anchors(text)) >= max(1, (len(keys) + 2) // 3):
        return True
    target_chars = _content_chars(target)
    return bool(target_chars) and bool(target_chars & _content_chars(text))
