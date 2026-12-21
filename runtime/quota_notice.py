"""One plain service notice per group per quota day."""


def notify_group_quota(runtime, msg, result):
    if not msg.is_group or result.error_code != 'safety_limit' or result.error_message != '群次数':
        return
    safety = runtime.store.safety
    g = str(msg.session.target_id)
    day, cap = safety.claim_group_quota_notice(g)
    if not day:
        return
    delivered = runtime.reply(msg, f'本群今天已用完 {cap} 次歌伊回复额度，北京时间 0 点重置。')
    if not delivered:
        safety.release_group_quota_notice(g, day)
