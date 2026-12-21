"""Record delivery of a daily conversation topic without a model call."""

from ..memory.worldbook import _STOP_BIGRAMS, tokenize

TOPIC_TURNS_PER_DAY = 2
TOPIC_TOLD_KEEP = 40


def _topic_mentioned(topic_text: str, reply_text: str) -> bool:
    """判断歌伊本轮的回复是否实际上提起了今日谈资（至少重合 2 个非虚词二元组）。"""
    if not topic_text or not reply_text:
        return False
    ignore = _STOP_BIGRAMS | {'歌伊', '今天', '刚才', '现在', '有点', '一点', '觉得', '怀疑', '正在'}
    t_tokens = {tok for tok in tokenize(topic_text) if len(tok) >= 2 and tok not in ignore}
    if not t_tokens:
        return False
    r_tokens = set(tokenize(reply_text))
    return len(t_tokens & r_tokens) >= 2


def record_delivered_topic(rel, reply_text: str, suspended: bool) -> bool:
    if suspended:
        return False
    if not rel.flags.get('topic_text') or rel.flags.get('topic_spoken'):
        return False
    t_text = str(rel.flags.get('topic_text') or '')
    t_id = str(rel.flags.get('topic_id') or '')
    if _topic_mentioned(t_text, reply_text):
        rel.flags['topic_spoken'] = True
        rel.flags['topic_n'] = TOPIC_TURNS_PER_DAY
        if t_id:
            told = list(rel.flags.get('told_topics') or [])
            if t_id not in told:
                told.append(t_id)
            rel.flags['told_topics'] = told[-TOPIC_TOLD_KEEP:]
        return True
    if int(rel.flags.get('topic_n') or 0) >= TOPIC_TURNS_PER_DAY and t_id:
        if rel.flags.get('last_unspoken_topic') != t_id:
            rel.flags['last_unspoken_topic'] = t_id
            return True
    return False
