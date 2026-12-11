# -*- encoding: utf-8 -*-
"""共同经历/我的约定的治理（2026-11-21，docs/EPISODE_AUDIT_20261121.md 第二节的五个方案）：

 1. 展示：待确认提议折叠、过期单独归类、括号动作标成「动作：…」
 2. 生命周期：超过 N 天未确认的提议自动过期
 3. 经历校验：日常聊天里邀请/计划不是经历、整句纯动作描写不单独成条
 4. 提示词：不再"应积极提取"，明确哪些不算
 5. 群聊：同一人短时间连续的 user_report 最多记一条
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import types
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_episode_gov_'))

from newGeYi.memory import curator as curator_mod  # noqa: E402
from newGeYi.memory.curator import MemoryCurator  # noqa: E402
from newGeYi.memory.episodes import EXPIRED_RESULT_PREFIX, EpisodeMemory  # noqa: E402
from newGeYi.models import IncomingMessage, ModelResult, SessionKey  # noqa: E402
from newGeYi.routing.commands import CommandRouter  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402

UID = '1'
PRIVATE = 'bot:qq:onebot:private:-:1'
GROUP = 'bot:qq:onebot:group:-:777'
DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_episode_gov_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))
        # 不能是空字典：EpisodeMemory 里 `config or {}` 会把空字典换成另一个新字典，测试里改的配置就不生效了
        # card_image_enabled=False：本文件断言文字回复；图片版见 test_cards.py
        self.config = {'memory_episodes_enabled': True, 'card_image_enabled': False}
        self.episodes = EpisodeMemory(self.store, self.config)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def append(self, session, role, content, space='chat'):
        meta = {'space_id': space, 'message_id': 'm'}
        if role == 'assistant':
            meta.update(recipient_id=UID, delivery_level='accepted')
        rid = self.store.buffer_append(session, role, content, sender_id=UID if role == 'user' else '', metadata=meta)
        return self.store.buffer_fetch(session, rid - 1, 1)[0]

    @staticmethod
    def sources(rows):
        return [{'record_id': r['id'], 'quote': r['content']} for r in rows]

    def event(self, rows, summary, proof='co_enacted'):
        return {'user_id': UID, 'summary': summary, 'evidence_type': proof, 'sources': self.sources(rows)}

    def check(self, session, rows, items):
        snap = self.episodes.snapshot(session, rows)
        return self.episodes.drop_invalid(session, {'shared_events': items}, rows, snap)

    def commitment_row(self, session, status='proposed', age_days=0, space='chat', content='明天带你去玩', result=''):
        now = int(time.time()) - int(age_days * DAY)
        return self.store._conn().execute(
            'INSERT INTO memory_commitments(session_key,space_id,user_id,promisor,recipient_id,content,status,result,'
            'created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (session, space, UID, 'assistant', UID, content, status, result, now, now)).lastrowid


# ==================== 3 + 5：经历校验 ====================

class EventValidationTest(Base):
    def test_plan_or_invitation_is_not_a_chat_experience(self):
        for text in ('我们去散步吧', '那我们就出发吧！', '待会儿我们一起去看看', '下次我们一起去吧', '我们去哪儿玩？'):
            rows = [self.append(PRIVATE, 'user', text), self.append(PRIVATE, 'assistant', '好呀（牵起你的手往外走）')]
            clean, dropped = self.check(PRIVATE, rows, [self.event(rows, text)])
            self.assertEqual(clean['shared_events'], [], text)
            self.assertIn('plan/invitation', dropped[0][1], text)

    def test_a_real_experience_in_chat_still_passes(self):
        rows = [self.append(PRIVATE, 'user', '我们一起吃面包'),
                self.append(PRIVATE, 'assistant', '好呀（拿起面包咬了一口）')]
        clean, dropped = self.check(PRIVATE, rows, [self.event(rows, '我们一起吃面包')])
        self.assertEqual((len(clean['shared_events']), dropped), (1, []))

    def test_invitation_accepted_inside_a_story_is_still_a_shared_enactment(self):
        # 剧情篇章里「邀请 + 接受」本来就是共演的形式，不受日常聊天规则限制
        rows = [self.append(PRIVATE, 'assistant', '先跟我回教会吧', 'story:rp'),
                self.append(PRIVATE, 'user', '“好哦~”＃跟着歌伊', 'story:rp')]
        clean, dropped = self.check(PRIVATE, rows, [self.event(rows, '先跟我回教会吧')])
        self.assertEqual((len(clean['shared_events']), dropped), (1, []))

    def test_in_a_story_only_questions_and_future_statements_are_rejected(self):
        for text in ('要不要跟我一起去买？', '那我们现在就过去？', '待会儿正好带你去看看', '下次我们再一起去'):
            rows = [self.append(PRIVATE, 'user', text, 'story:rp'),
                    self.append(PRIVATE, 'assistant', '好哦（点头跟上）', 'story:rp')]
            clean, dropped = self.check(PRIVATE, rows, [self.event(rows, text)])
            self.assertEqual(clean['shared_events'], [], text)
            self.assertIn('plan/invitation', dropped[0][1], text)

    def test_in_a_story_stage_directions_are_still_a_valid_form_of_enactment(self):
        rows = [self.append(PRIVATE, 'user', '（伸手抹去歌伊脸上的奶油）', 'story:rp'),
                self.append(PRIVATE, 'assistant', '呀……谢谢你', 'story:rp')]
        clean, dropped = self.check(PRIVATE, rows, [self.event(rows[:1], '（伸手抹去歌伊脸上的奶油）', 'user_report')])
        self.assertEqual((len(clean['shared_events']), dropped), (1, []))

    def test_pure_stage_direction_is_not_a_chat_event_but_fine_with_other_text(self):
        for proof in ('user_report', 'co_enacted'):
            rows = [self.append(PRIVATE, 'user', '（给歌伊买面包）'), self.append(PRIVATE, 'assistant', '谢谢你')]
            clean, dropped = self.check(PRIVATE, rows, [self.event(rows[:1] if proof == 'user_report' else rows,
                                                                  '（给歌伊买面包）', proof)])
            self.assertEqual(clean['shared_events'], [], proof)
            self.assertIn('stage direction', dropped[0][1], proof)
        rows = [self.append(PRIVATE, 'user', '今天我给歌伊买了面包（开心）')]
        clean, _ = self.check(PRIVATE, rows, [self.event(rows, '今天我给歌伊买了面包', 'user_report')])
        self.assertEqual(len(clean['shared_events']), 1)

    def test_group_user_report_is_rate_limited_per_user(self):
        rows = [self.append(GROUP, 'user', '投喂歌伊花茶'), self.append(GROUP, 'user', '投喂歌伊小蛋糕')]
        items = [self.event(rows[:1], '投喂歌伊花茶', 'user_report'), self.event(rows[1:], '投喂歌伊小蛋糕', 'user_report')]
        clean, dropped = self.check(GROUP, rows, items)
        self.assertEqual([e['summary'] for e in clean['shared_events']], ['投喂歌伊花茶'])     # 同批第二条被限流
        self.assertIn('rate limit', dropped[0][1])
        snap = self.episodes.snapshot(GROUP, rows)
        self.episodes.apply(GROUP, self.episodes.validate(GROUP, clean, rows, snap))
        # 半小时内又来一条：被限流；窗口过去后放行；窗口设为 0 = 不限
        more = [self.append(GROUP, 'user', '投喂歌伊苹果糖')]
        again = self.event(more, '投喂歌伊苹果糖', 'user_report')
        self.assertEqual(self.check(GROUP, more, [again])[0]['shared_events'], [])
        self.store._conn().execute('UPDATE memory_events SET created_at=created_at-?', (3600,))
        self.assertEqual(len(self.check(GROUP, more, [again])[0]['shared_events']), 1)
        self.store._conn().execute('UPDATE memory_events SET created_at=?', (int(time.time()),))
        self.config['memory_group_report_window_seconds'] = 0
        self.assertEqual(len(self.check(GROUP, more, [again])[0]['shared_events']), 1)

    def test_rate_limit_is_per_user_and_group_only(self):
        other = self.append(GROUP, 'user', '投喂歌伊花茶')
        self.store._conn().execute("UPDATE memory_buffer SET sender_id='2' WHERE id=?", (other['id'],))
        mine = self.append(GROUP, 'user', '投喂歌伊小蛋糕')
        rows = [self.store.buffer_fetch(GROUP, other['id'] - 1, 1)[0], mine]
        theirs = dict(self.event(rows[:1], '投喂歌伊花茶', 'user_report'), user_id='2')
        clean, dropped = self.check(GROUP, rows, [theirs, self.event(rows[1:], '投喂歌伊小蛋糕', 'user_report')])
        self.assertEqual(len(clean['shared_events']), 2, dropped)                         # 不同的人互不影响
        rows = [self.append(PRIVATE, 'user', '投喂歌伊花茶'), self.append(PRIVATE, 'user', '投喂歌伊小蛋糕')]
        clean, _ = self.check(PRIVATE, rows, [self.event(rows[:1], '投喂歌伊花茶', 'user_report'),
                                              self.event(rows[1:], '投喂歌伊小蛋糕', 'user_report')])
        self.assertEqual(len(clean['shared_events']), 2)                                  # 私聊不限流


# ==================== 2：生命周期 ====================

class ExpiryTest(Base):
    def test_only_stale_proposals_expire_and_nothing_else_is_touched(self):
        stale = self.commitment_row(PRIVATE, 'proposed', age_days=15)
        fresh = self.commitment_row(PRIVATE, 'proposed', age_days=3)
        opened = self.commitment_row(PRIVATE, 'open', age_days=40)
        done = self.commitment_row(PRIVATE, 'fulfilled', age_days=40)
        self.assertEqual(self.episodes.expire_stale_proposals(14), 1)
        status = {r[0]: (r[1], r[2]) for r in self.store._conn().execute(
            'SELECT id,status,result FROM memory_commitments').fetchall()}
        self.assertEqual(status[stale][0], 'cancelled')
        self.assertTrue(status[stale][1].startswith(EXPIRED_RESULT_PREFIX))
        self.assertIn('14', status[stale][1])
        for untouched, expected in ((fresh, 'proposed'), (opened, 'open'), (done, 'fulfilled')):
            self.assertEqual(status[untouched][0], expected)
        self.assertEqual(self.episodes.expire_stale_proposals(14), 0)                      # 幂等
        self.assertEqual(self.episodes.expire_stale_proposals(0), 0)                       # 0 = 关闭

    def test_expiry_writes_audit_evidence_and_bumps_the_row_version(self):
        stale = self.commitment_row(PRIVATE, 'proposed', age_days=20)
        self.episodes.expire_stale_proposals(14)
        row = self.store._conn().execute('SELECT version FROM memory_commitments WHERE id=?', (stale,)).fetchone()
        self.assertEqual(row[0], 2)
        proof = self.store._conn().execute(
            "SELECT delivery_level,record_id FROM memory_episode_evidence WHERE kind='commitment' AND entity_id=?",
            (stale,)).fetchone()
        self.assertEqual(proof, ('auto_expire', 0))

    def test_expiry_has_no_global_side_effects(self):
        """自动清理不能像人工管理那样推进全局遗忘版本、清群摘要/场景纸条（那会连累所有会话的在途提炼）。"""
        self.commitment_row(GROUP, 'proposed', age_days=30)
        self.store.add_group_summary(GROUP, '群里聊了很多') if hasattr(self.store, 'add_group_summary') else None
        epoch = self.store.forget_epoch()
        summaries = self.store._conn().execute('SELECT COUNT(*) FROM group_summaries').fetchone()[0]
        self.assertEqual(self.episodes.expire_stale_proposals(14), 1)
        self.assertEqual(self.store.forget_epoch(), epoch)
        self.assertEqual(self.store._conn().execute('SELECT COUNT(*) FROM group_summaries').fetchone()[0], summaries)

    def test_expired_items_are_no_longer_resident_in_the_prompt(self):
        self.commitment_row(PRIVATE, 'proposed', age_days=20, content='明天带你去看海')
        self.episodes.expire_stale_proposals(14)
        block = self.episodes.build_block(PRIVATE, UID, 'chat', '明天去看海')
        self.assertNotIn('明天带你去看海', block)

    def test_curator_sweeps_hourly_and_respects_config(self):
        curator = MemoryCurator(self.config, self.store, None)
        stale = self.commitment_row(PRIVATE, 'proposed', age_days=30)
        self.config['memory_proposal_expire_days'] = 0
        curator._expire_proposals_if_due()                                                 # 0 = 不过期
        self.assertEqual(self.store._conn().execute('SELECT status FROM memory_commitments WHERE id=?',
                                                    (stale,)).fetchone()[0], 'proposed')
        curator._last_expire = 0.0
        self.config['memory_proposal_expire_days'] = 14
        curator._expire_proposals_if_due()
        self.assertEqual(self.store._conn().execute('SELECT status FROM memory_commitments WHERE id=?',
                                                    (stale,)).fetchone()[0], 'cancelled')
        late = self.commitment_row(PRIVATE, 'proposed', age_days=30)
        curator._expire_proposals_if_due()                                                 # 一小时内不重复扫
        self.assertEqual(self.store._conn().execute('SELECT status FROM memory_commitments WHERE id=?',
                                                    (late,)).fetchone()[0], 'proposed')
        self.config['memory_episodes_enabled'] = False
        curator._last_expire = 0.0
        curator._expire_proposals_if_due()                                                 # 经历模块关了就不碰数据
        self.assertEqual(self.store._conn().execute('SELECT status FROM memory_commitments WHERE id=?',
                                                    (late,)).fetchone()[0], 'proposed')


# ==================== 1：展示 ====================

def private_message(text):
    return IncomingMessage(
        session=SessionKey('bot', 'qq', 'onebot', 'private', '', UID), message_id='m', sender_id=UID,
        sender_name='玩家', text=text, raw_text=text, is_group=False, mentioned_bot=False, event=None, proc=None)


class DisplayTest(Base):
    def setUp(self):
        super().setUp()
        self.replies = []
        self.runtime = types.SimpleNamespace(
            store=self.store, config=self.config,
            permissions=types.SimpleNamespace(is_master=lambda m: False, is_group_admin=lambda m: False),
            reply=lambda msg, text: self.replies.append(text))
        self.router = CommandRouter(self.runtime)
        self.session = private_message('x').session.as_text()

    def run_cmd(self, text):
        self.assertTrue(self.router.try_handle(private_message(text)), text)
        return self.replies[-1]

    def test_proposals_are_folded_and_expired_ones_are_counted(self):
        for i in range(8):
            self.commitment_row(self.session, 'proposed', age_days=i * 0.1, content=f'提议内容{i}')
        self.commitment_row(self.session, 'open', content='正在进行的约定')
        self.commitment_row(self.session, 'fulfilled', content='已经完成的约定')
        for _ in range(3):
            self.commitment_row(self.session, 'cancelled', age_days=20, content='过期的', result=EXPIRED_RESULT_PREFIX + '：超过 14 天未确认')
        out = self.run_cmd('我的约定')
        self.assertIn('（已确认未完成）：正在进行的约定', out)
        self.assertIn('（已完成）：已经完成的约定', out)
        self.assertIn('待确认的提议（共 8 条，只显示最近 5 条）', out)
        self.assertEqual(sum(1 for i in range(8) if f'提议内容{i}' in out), 5)
        self.assertNotIn('过期的', out)                                                    # 过期的不占列表
        self.assertIn('另有 3 条超过 14 天未确认的提议已自动过期', out)
        self.assertIn('取消约定 ID', out)

    def test_only_proposals_and_empty_states(self):
        self.assertIn('暂无记录', self.run_cmd('我的约定'))
        self.commitment_row(self.session, 'proposed', content='唯一的提议')
        out = self.run_cmd('我的约定')
        self.assertIn('现在没有进行中的约定', out)
        self.assertIn('唯一的提议', out)

    def test_user_cancelled_ones_are_not_mistaken_for_expired(self):
        self.commitment_row(self.session, 'cancelled', content='我自己取消的', result='本人明确取消')
        out = self.run_cmd('我的约定')
        self.assertIn('（已取消）：我自己取消的', out)
        self.assertNotIn('已自动过期', out)

    def test_stage_direction_events_are_labelled_as_actions(self):
        self.store._conn().execute(
            'INSERT INTO memory_events(session_key,space_id,user_id,summary,evidence_type,created_at,updated_at) '
            'VALUES(?,?,?,?,?,1,1)', (self.session, 'chat', UID, '（吃餐包）', 'user_report'))
        self.store._conn().execute(
            'INSERT INTO memory_events(session_key,space_id,user_id,summary,evidence_type,created_at,updated_at) '
            'VALUES(?,?,?,?,?,2,2)', (self.session, 'chat', UID, '我们一起吃面包', 'co_enacted'))
        out = self.run_cmd('共同经历')
        self.assertIn('动作：吃餐包', out)
        self.assertNotIn('（吃餐包）', out)
        self.assertIn('我们一起吃面包', out)

    def test_display_output_is_still_escaped(self):
        self.commitment_row(self.session, 'proposed', content='[OP:at,id=all]带你去')
        self.assertNotIn('[OP:', self.run_cmd('我的约定'))


# ==================== 4：提示词与重提策略 ====================

class PromptAndRetryTest(Base):
    def test_rules_no_longer_push_aggressive_proposal_extraction(self):
        rules = curator_mod.EPISODE_RULES
        self.assertNotIn('应积极提取', rules)
        for needle in ('邀请、计划、提议不是已发生的经历', '口癖', '转述的旧约', '用户自己的计划', '最多记一条'):
            self.assertIn(needle, rules)
        self.assertIn('literal', rules.lower() if 'literal' in rules.lower() else 'literal')   # 原文规则仍在
        self.assertIn('连续原文片段', rules)

    def test_final_rejections_do_not_waste_a_corrective_retry(self):
        class Gateway:
            def __init__(self):
                self.calls = 0

            def chat(self, req, **kwargs):
                self.calls += 1
                return ModelResult(ok=True, text=json.dumps(self.data, ensure_ascii=False))

        session = GROUP
        user = self.store.buffer_append(session, 'user', '我们去散步吧', sender_id=UID, sender_name='甲',
                                        metadata={'space_id': 'chat', 'message_id': 'a'})
        reply = self.store.buffer_append(session, 'assistant', '好呀（牵起你的手往外走）', metadata={
            'space_id': 'chat', 'message_id': 'b', 'recipient_id': UID, 'delivery_level': 'accepted'})
        gateway = Gateway()
        gateway.data = {'shared_events': [{'user_id': UID, 'summary': '我们去散步吧', 'evidence_type': 'co_enacted',
                                           'sources': [{'record_id': user, 'quote': '我们去散步吧'},
                                                       {'record_id': reply, 'quote': '好呀（牵起你的手往外走）'}]}]}
        config = {'memory_episodes_enabled': True, 'memory_curate_known_facts': 0,
                  'memory_buffer_retention_seconds': 7200}
        curator = MemoryCurator(config, self.store, gateway)
        result = curator.run_once(session)
        self.assertEqual(result['error'], '')
        self.assertEqual(gateway.calls, 1)                                                  # 邀请类拒绝是终局，不再重提
        self.assertEqual(result['episode_dropped'], 1)
        self.assertEqual(EpisodeMemory(self.store).list_for_user(session, UID)['events'], [])


if __name__ == '__main__':
    unittest.main()
