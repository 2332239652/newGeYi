"""表情包命名兼容和五级关系块的真实拼装。"""

from dataclasses import replace

from newGeYi.tests.test_runtime_guards import _RuntimeCase, make_msg


class StageFivePromptTest(_RuntimeCase):
    def test_stage_five_private_has_relation_and_correct_emote_heading(self):
        uid = '1000000044'
        self.rt.config.update(galgame_enabled=True, galgame_shadow=False)
        self.rt.prompt_builder.set_role_prompt('角色设定：名称只用【可用立绘】里列出的。')
        self.rt.prompt_builder.emote_block = lambda: '【可用表情包】\n- 开心'
        self.rt.relationship.force_stage(uid, 5)
        self.addCleanup(self.rt.relationship.reset, uid)
        msg, _ = make_msg(self.private, '今天有点累。')
        msg = replace(msg, sender_id=uid, sender_name='测试用户')
        prompt = self.rt.prompt_builder.build(msg)[0]['content']
        self.assertNotIn('【可用立绘】', prompt)
        self.assertIn('名称只用【可用表情包】里列出的', prompt)
        self.assertIn('【此刻你与对方的关系', prompt)
        self.assertIn('阶段：特别的人。', prompt)

    def test_group_normalizes_old_role_reference_too(self):
        self.rt.prompt_builder.set_role_prompt('角色设定：名称只用【可用立绘】里列出的。')
        msg, _ = make_msg(self.group, '打个招呼')
        prompt = self.rt.prompt_builder.build(msg)[0]['content']
        self.assertNotIn('【可用立绘】', prompt)
        self.assertIn('名称只用【可用表情包】里列出的', prompt)
