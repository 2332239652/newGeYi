# -*- encoding: utf-8 -*-
"""歌伊生图服务：指令识别、额度（赞助档位/每周/主动不计）、请求检查、任务流程（成功/婉拒/失败退回）、主动配图、接入主动私聊与菜单。离线。"""

import copy
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
import uuid
from contextlib import nullcontext

_SCRATCH = tempfile.mkdtemp(prefix='geyi_image_service_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from newGeYi.imagegen import client as nai  # noqa: E402
from newGeYi.imagegen import portraits, prompt_writer, quota  # noqa: E402
import newGeYi.tests._portrait_fixture  # noqa: E402,F401  开源仓库没有立绘时生成临时立绘
from newGeYi.models import IncomingMessage, ModelResult, SessionKey  # noqa: E402
from newGeYi.runtime import image_service as svc  # noqa: E402
from newGeYi.runtime.image_service import ImageService, resolve_token  # noqa: E402

UID = '1000000002'
MASTER = '1364901114'
NOW = time.mktime((2026, 11, 22, 15, 0, 0, 0, 0, -1))

GOOD_SEARCH = json.dumps({'visual_focus': ['自然表情与山路光线'],
                          'search_terms': ['mountain', 'walking', 'smile', 'window']})

GOOD_PLAN = json.dumps({
    'decline': False, 'decline_reason': '', 'outfit_ref': 'travel', 'outfit_note': '', 'rating': 'general',
    'shape': 'portrait', 'prompt': 'upper body, walking on a mountain trail, looking at viewer, soft smile',
    'negative': '', 'scene_cn': '山路上回头微笑'})


def png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (64, 96), (30, 120, 200)).save(buf, 'PNG')
    return buf.getvalue()


class FakeStore:
    def __init__(self):
        self.settings = {}
        self.turns = []

    def transaction(self):
        return nullcontext()

    def get_setting(self, key, default=None):
        value = self.settings.get(key)
        return default if value is None else value

    def set_setting(self, key, value):
        self.settings[key] = str(value)

    def recent_turns(self, session_key, limit=12):
        return self.turns[-limit:]


class FakeGateway:
    def __init__(self, replies, search_reply=GOOD_SEARCH):
        self.replies, self.requests = list(replies), []
        self.search_reply = search_reply

    def chat(self, req, kind='chat', session_key=''):
        self.requests.append((req, kind))
        if '正在第一阶段分析画面与拟写搜索词' in req.messages[0]['content']:
            reply = self.search_reply
        else:
            reply = self.replies.pop(0) if self.replies else GOOD_PLAN
        return reply if isinstance(reply, ModelResult) else ModelResult(ok=True, text=reply)


class FakeClient:
    def __init__(self, error=None):
        self.error, self.requests = error, []

    def generate(self, req):
        self.requests.append(req)
        if self.error:
            raise self.error
        return nai.ImageResult(png=png(), seed=1, host='https://x', elapsed_ms=12000)


class SyncExecutor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append((fn, args))
        fn(*args)

    def shutdown(self, wait=False):
        pass


class HoldExecutor(SyncExecutor):
    """不立刻执行：用来测「同一时间只画一张」。"""

    def submit(self, fn, *args):
        self.jobs.append((fn, args))


class FakeRuntime:
    def __init__(self, **cfg):
        self.config = {'image_gen_enabled': True, 'sponsor_tier1_ids': [UID], 'sponsor_tier2_ids': [],
                       'private_active_enabled': True, 'private_enabled': True}
        self.config.update(cfg)
        self.store = FakeStore()
        self.gateway = FakeGateway([])
        self.replies = []
        self.tracked = []
        self.accept = True
        self.resting = False
        self.master_ids = {MASTER}
        self.permissions = types.SimpleNamespace(is_master=lambda msg: str(msg.sender_id) in self.master_ids)
        self.relationship = types.SimpleNamespace(snapshot=lambda uid: {'stage': 4, 'mood': '开心', 'exempt': False})
        self.sleep = types.SimpleNamespace(phase=lambda: 'awake')

    def is_resting(self, key):
        return self.resting

    def reply(self, msg, text):
        self.replies.append(text)
        return types.SimpleNamespace(accepted=self.accept, error='' if self.accept else 'rejected')

    def _track_self_sent(self, session, text, is_group, space_id=''):
        self.tracked.append((session.as_text(), text, is_group))

    def make_proactive_event(self, bot_hash=''):
        return object()


def make_msg(uid=UID, group=False, event=object()):
    session = SessionKey('hash', 'qq', 'onebot', 'group' if group else 'private', '-', '555' if group else uid)
    return IncomingMessage(session=session, message_id='1', sender_id=uid, sender_name='x', text='', raw_text='',
                           is_group=group, mentioned_bot=False, event=event, proc=None)


def say(text, **kw):
    """带指令文字的消息（make_msg 的 text 是空的）。"""
    msg = make_msg(**kw)
    return type(msg)(**{**msg.__dict__, 'text': text, 'raw_text': text})


def make_service(runtime=None, sync=True, client=None, **cfg):
    runtime = runtime or FakeRuntime(**cfg)
    client = client or FakeClient()
    service = ImageService(runtime, client_factory=lambda: client, executor=SyncExecutor() if sync else HoldExecutor())
    return service, runtime, client


class ParseCommandTest(unittest.TestCase):
    def setUp(self):
        from newGeYi.routing.command_registry import Registry
        from newGeYi.routing.command_table import COMMANDS

        self.registry = Registry(COMMANDS)

    def test_selfie_and_draw(self):
        for text in ('歌伊自拍', '歌伊拍照'):
            self.assertEqual('image.selfie', self.registry.match(text, is_group=False).command.id, text)
        for text in ('歌伊画图', '歌伊画', '歌伊来张图'):
            self.assertEqual('image.draw', self.registry.match(text, is_group=False).command.id, text)
        for text in ('歌伊画图 在花园里看书', '歌伊画：在花园里看书', '歌伊画，在花园里看书'):
            hit = self.registry.match(text, is_group=False)
            self.assertEqual(('image.draw', '在花园里看书'), (hit.command.id, hit.arg), text)

    def test_quota(self):
        for text in ('歌伊画图额度', '歌伊生图额度', '生图额度'):
            hit = self.registry.match(text, is_group=False)
            self.assertEqual(('image.quota', ''), (hit.command.id, hit.arg))

    def test_normal_chat_is_not_a_command(self):
        for text in ('歌伊画画好看吗', '歌伊你好', '歌伊自拍好看吗', '画图 1girl', '', '歌伊画得真好', '今天歌伊画了什么'):
            self.assertIsNone(self.registry.match(text, is_group=False), text)


class QuotaTest(unittest.TestCase):
    def cfg(self, **over):
        cfg = {'sponsor_tier1_ids': ['1'], 'sponsor_tier2_ids': ['2']}
        cfg.update(over)
        return cfg

    def test_limits_by_tier(self):
        cfg = self.cfg()
        self.assertEqual(40, quota.weekly_limit(cfg, '1'))
        self.assertEqual(40, quota.weekly_limit(cfg, '2'))
        self.assertEqual(0, quota.weekly_limit(cfg, '3'))
        self.assertIsNone(quota.weekly_limit(cfg, '3', is_master=True))

    def test_limits_follow_config_and_legacy_sponsors_are_tier1(self):
        cfg = self.cfg(image_weekly_quota_tier1=1, image_weekly_quota_tier2=9, sponsor_ids=['9'])
        self.assertEqual((1, 9, 1), (quota.weekly_limit(cfg, '1'), quota.weekly_limit(cfg, '2'), quota.weekly_limit(cfg, '9')))

    def test_expired_sponsor_has_no_quota(self):
        cfg = self.cfg(sponsor_expiry={'2': '2026-11-01'})
        self.assertEqual(0, quota.weekly_limit(cfg, '2', now=NOW))
        self.assertEqual(40, quota.weekly_limit(self.cfg(sponsor_expiry={'2': '2026-12-14'}), '2', now=NOW))

    def test_reserve_release_and_week_rollover(self):
        # NOW 是周日（2026-11-22）：前一天（周六）同一周，后一天（周一）是新的一周
        store = FakeStore()
        self.assertTrue(quota.reserve(store, 'u', 2, NOW))
        self.assertTrue(quota.reserve(store, 'u', 2, NOW))
        self.assertFalse(quota.reserve(store, 'u', 2, NOW))
        quota.release(store, 'u', NOW)
        self.assertTrue(quota.reserve(store, 'u', 2, NOW))
        self.assertEqual(2, quota.used_this_week(store, 'u', NOW))
        self.assertEqual(2, quota.used_this_week(store, 'u', NOW - 86400))         # 同一周内不归零
        self.assertEqual(0, quota.used_this_week(store, 'u', NOW + 86400))         # 周一零点归零
        self.assertTrue(quota.reserve(store, 'u', 2, NOW + 86400))

    def test_week_starts_on_monday_local_midnight(self):
        monday = time.mktime((2026, 11, 23, 0, 0, 0, 0, 0, -1))
        sunday_late = monday - 1
        self.assertEqual('20261116', quota._this_week(sunday_late))
        self.assertEqual('20261123', quota._this_week(monday))
        self.assertEqual('20261123', quota._this_week(monday + 6 * 86400 + 86399))
        self.assertEqual('20261130', quota._this_week(monday + 7 * 86400))

    def test_release_never_goes_negative_and_unlimited_still_counts(self):
        store = FakeStore()
        quota.release(store, 'u', NOW)
        self.assertEqual(0, quota.used_this_week(store, 'u', NOW))
        for _ in range(10):
            self.assertTrue(quota.reserve(store, 'u', None, NOW))
        self.assertEqual(10, quota.used_this_week(store, 'u', NOW))

    def test_proactive_is_separate_and_capped(self):
        store = FakeStore()
        self.assertTrue(quota.reserve_proactive(store, 'u', 1, NOW))
        self.assertFalse(quota.reserve_proactive(store, 'u', 1, NOW))
        self.assertEqual(0, quota.used_this_week(store, 'u', NOW))                  # 不占用户额度
        quota.release_proactive(store, 'u', NOW)
        self.assertTrue(quota.reserve_proactive(store, 'u', 1, NOW))


class TokenTest(unittest.TestCase):
    def test_precedence(self):
        keys = os.path.join(_SCRATCH, 'keys.json')
        with open(keys, 'w', encoding='utf-8') as fh:
            json.dump({'nai': 'from-file'}, fh)
        cfg = {'image_nai_keys_file': keys}
        old = os.environ.pop('GEYI_NAI_TOKEN', None)
        try:
            self.assertEqual('from-file', resolve_token(cfg))
            self.assertEqual('from-config', resolve_token(dict(cfg, image_nai_api_key='from-config')))
            os.environ['GEYI_NAI_TOKEN'] = 'from-env'
            self.assertEqual('from-env', resolve_token(dict(cfg, image_nai_api_key='from-config')))
        finally:
            os.environ.pop('GEYI_NAI_TOKEN', None)
            if old is not None:
                os.environ['GEYI_NAI_TOKEN'] = old

    def test_missing_file_gives_empty(self):
        old = os.environ.pop('GEYI_NAI_TOKEN', None)
        try:
            self.assertEqual('', resolve_token({'image_nai_keys_file': os.path.join(_SCRATCH, 'nope.json')}))
        finally:
            if old is not None:
                os.environ['GEYI_NAI_TOKEN'] = old


class RequestTest(unittest.TestCase):
    def test_disabled(self):
        service, _, client = make_service(image_gen_enabled=False)
        self.assertIn('没有开放', service.request(make_msg(), 'x'))
        self.assertEqual([], client.requests)

    def test_non_sponsor_gets_friendly_refusal_and_no_quota_used(self):
        service, runtime, client = make_service()
        text = service.request(make_msg('999'), 'x')
        self.assertIn('赞助者', text)
        self.assertNotIn('一档', text)                                    # 公开文案不出现档位和张数
        self.assertNotIn('二档', text)
        self.assertFalse(any(ch.isdigit() for ch in text))
        self.assertEqual(0, quota.used_this_week(runtime.store, '999'))
        self.assertEqual([], client.requests)

    def test_sponsor_request_runs_and_consumes_quota(self):
        service, runtime, client = make_service()
        runtime.gateway = FakeGateway([GOOD_PLAN])
        ack = service.request(make_msg(), '歌伊现在的样子')
        self.assertIn('📸', ack)
        self.assertIn('这周还剩 39 张', ack)                              # 一档每周 40 张，用掉 1 张
        self.assertEqual(1, len(client.requests))
        self.assertEqual(1, quota.used_this_week(runtime.store, UID))
        self.assertEqual(1, len(runtime.replies))                       # 图本身
        self.assertIn('[CQ:image,file=file:///', runtime.replies[0])

    def test_quota_exhausted_blocks_without_calling_anything(self):
        service, runtime, client = make_service(image_user_cooldown_seconds=0, image_weekly_quota_tier1=3)
        for _ in range(3):
            self.assertIn('📸', service.request(make_msg(), 'x'))
        refused = service.request(make_msg(), 'x')
        self.assertIn('用完', refused)
        self.assertIn('每周 3 张', refused)
        self.assertIn('下周一', refused)
        self.assertEqual(3, len(client.requests))

    def test_tier2_has_its_own_weekly_limit(self):
        service, runtime, client = make_service(sponsor_tier1_ids=[], sponsor_tier2_ids=[UID], image_user_cooldown_seconds=0,
                                                image_weekly_quota_tier2=5)
        for _ in range(5):
            self.assertIn('📸', service.request(make_msg(), 'x'))
        self.assertIn('用完', service.request(make_msg(), 'x'))

    def test_master_unlimited(self):
        service, runtime, client = make_service(image_user_cooldown_seconds=0)
        for _ in range(8):
            self.assertIn('📸', service.request(make_msg(MASTER), 'x'))
        self.assertEqual(8, len(client.requests))

    def test_busy_per_user_and_cooldown(self):
        service, runtime, client = make_service(sync=False)
        self.assertIn('📸', service.request(make_msg(), 'x'))
        self.assertIn('还没拍好', service.request(make_msg(), 'x'))
        self.assertEqual(1, quota.used_this_week(runtime.store, UID))
        service2, _, _ = make_service()
        self.assertIn('📸', service2.request(make_msg(), 'x'))
        self.assertIn('稍等', service2.request(make_msg(), 'x'))       # 冷却

    def test_queue_limit(self):
        service, runtime, _ = make_service(sync=False, sponsor_tier1_ids=['1', '2', '3'], image_max_pending=2)
        self.assertIn('📸', service.request(make_msg('1'), 'x'))
        self.assertIn('📸', service.request(make_msg('2'), 'x'))
        self.assertIn('排队', service.request(make_msg('3'), 'x'))
        self.assertEqual(0, quota.used_this_week(runtime.store, '3'))

    def test_group_toggle_resting_and_asleep(self):
        service, runtime, _ = make_service(image_gen_group_enabled=False)
        self.assertIn('私聊', service.request(make_msg(group=True), 'x'))
        service, runtime, _ = make_service()
        runtime.resting = True
        self.assertEqual('', service.request(make_msg(), 'x'))
        runtime.resting = False
        runtime.sleep = types.SimpleNamespace(phase=lambda: 'asleep')
        self.assertIn('睡着', service.request(make_msg(), 'x'))
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertIn('📸', service.request(make_msg(MASTER), 'x'))          # 骰主不受睡眠限制

    def test_quota_text(self):
        service, runtime, _ = make_service()
        self.assertIn('本周的拍照额度：0/40', service.quota_text(make_msg()))
        self.assertIn('赞助者', service.quota_text(make_msg('999')))
        self.assertIn('不限', service.quota_text(make_msg(MASTER)))


class ProcessTest(unittest.TestCase):
    def run_request(self, replies=None, client=None, uid=UID, group=False, **cfg):
        service, runtime, client = make_service(client=client, **cfg)
        runtime.gateway = FakeGateway(replies if replies is not None else [GOOD_PLAN])
        ack = service.request(make_msg(uid, group), '想看看你现在的样子')
        return service, runtime, client, ack

    def test_success_uses_portrait_and_default_artist(self):
        service, runtime, client, _ = self.run_request()
        req = client.requests[0]
        self.assertEqual(nai.MODEL_V5_FULL, req.model)
        self.assertEqual(1, len(req.references))
        self.assertEqual(portraits.load_portrait('travel'), req.references[0]['image'])
        self.assertEqual('character', req.references[0]['type'])
        self.assertEqual([2.5], nai.build_body(req, 1)['parameters']['director_reference_strength_values'])
        self.assertNotIn('white long coat', req.prompt)
        self.assertTrue(req.prompt.startswith(prompt_writer.DEFAULT_ARTIST.split(',')[0]))
        self.assertIn('rating:general', req.prompt)
        self.assertEqual(['image_prompt', 'image_prompt'], [kind for _, kind in runtime.gateway.requests])
        self.assertEqual(1, quota.used_this_week(runtime.store, UID))

    def test_success_combines_character_style_and_outfit_references_and_selects_model(self):
        old_root = portraits.PORTRAIT_DIR
        try:
            with tempfile.TemporaryDirectory() as root:
                portraits.PORTRAIT_DIR = __import__('pathlib').Path(root)
                portraits.PORTRAIT_DIR.mkdir(parents=True, exist_ok=True)
                for name in ('standard.jpg', 'travel.jpg', 'style.png', 'outfit.png'):
                    with open(portraits.PORTRAIT_DIR / name, 'wb') as stream:
                        stream.write(png())
                _, _, client, _ = self.run_request(
                    image_gen_model=nai.MODEL_V5_CURATED,
                    image_style_reference='style.png', image_outfit_reference='outfit.png')
                req = client.requests[0]
                self.assertEqual(nai.MODEL_V5_CURATED, req.model)
                self.assertEqual(['character', 'style', 'outfit'], [item['type'] for item in req.references])
                self.assertEqual([5.0, 1.0, 1.0], [item['strength'] for item in req.references])
        finally:
            portraits.PORTRAIT_DIR = old_root

    def test_v45_keeps_its_own_character_reference_limit(self):
        _, _, client, _ = self.run_request(image_gen_model=nai.MODEL_V45_FULL)
        params = nai.build_body(client.requests[0], 1)['parameters']
        self.assertEqual([1.0], params['director_reference_strength_values'])

    def test_custom_artist_from_config(self):
        _, _, client, _ = self.run_request(image_artist='artist:foo, artist:bar')
        self.assertTrue(client.requests[0].prompt.startswith('artist:foo, artist:bar'))

    def test_image_is_jpeg_under_state_dir_and_remembered(self):
        service, runtime, _, _ = self.run_request()
        path = runtime.replies[0].split('file:///')[1].rstrip(']')
        self.assertTrue(os.path.isfile(path))
        with open(path, 'rb') as fh:
            self.assertEqual(b'\xff\xd8', fh.read(2))
        self.assertEqual(1, len(runtime.tracked))
        self.assertIn('山路上回头微笑', runtime.tracked[0][1])

    def test_group_image_mentions_requester_and_ignores_private_stage(self):
        service, runtime, client, _ = self.run_request(group=True)
        self.assertTrue(runtime.replies[0].startswith('[CQ:at,qq=%s]' % UID))
        system = runtime.gateway.requests[1][0].messages[1]['content']
        self.assertNotIn('3/5', system)                                  # 不再借用同一人的私聊关系阶段
        sit = service.build_situation({'msg': make_msg(group=True), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW})
        self.assertEqual((2, ''), (sit.stage, sit.mood))

    def test_private_stage_comes_from_relationship(self):
        service, runtime, _ = make_service()
        sit = service.build_situation({'msg': make_msg(), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW})
        self.assertEqual((4, '开心'), (sit.stage, sit.mood))
        runtime.relationship = types.SimpleNamespace(snapshot=lambda uid: {'stage': 5, 'exempt': True})
        self.assertEqual(4, service.build_situation(
            {'msg': make_msg(), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW}).stage)       # 豁免者按 4
        runtime.relationship = types.SimpleNamespace(snapshot=lambda uid: 1 / 0)
        self.assertEqual(2, service.build_situation(
            {'msg': make_msg(), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW}).stage)       # 读不出来按保守阶段 2

    def test_group_dialogue_excludes_other_users(self):
        service, runtime, _ = make_service()
        runtime.store.turns = [
            {'role': 'user', 'sender_id': 'other', 'content': '别人的秘密', 'metadata': {}},
            {'role': 'user', 'sender_id': UID, 'content': '我的话', 'metadata': {}},
            {'role': 'assistant', 'sender_id': '', 'content': '她的话', 'metadata': {}},
            {'role': 'user', 'sender_id': UID, 'content': '剧情里的话', 'metadata': {'space_id': 'story:x'}}]
        sit = service.build_situation({'msg': make_msg(group=True), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW})
        texts = [text for _, text in sit.dialogue]
        self.assertEqual(['我的话', '她的话'], texts)
        private = service.build_situation({'msg': make_msg(), 'uid': UID, 'request': 'x', 'mode': 'user', 'now': NOW})
        self.assertIn('别人的秘密', [text for _, text in private.dialogue])

    def test_decline_refunds_and_replies_in_character(self):
        decline = json.dumps({'decline': True, 'decline_reason': '才、才不要啦……'})
        service, runtime, client, _ = self.run_request(replies=[decline])
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertIn('才、才不要啦', runtime.replies[0])

    def test_writer_failure_refunds(self):
        service, runtime, client, _ = self.run_request(replies=['not json', 'still not json'])
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertIn('次数没扣', runtime.replies[0])
        self.assertEqual([], client.requests)

    def test_nai_errors_refund_with_friendly_text(self):
        for error in (nai.NaiError('站点正忙'), nai.NaiUnavailable('HTTP 401')):
            service, runtime, client, _ = self.run_request(client=FakeClient(error))
            self.assertEqual(0, quota.used_this_week(runtime.store, UID))
            self.assertIn('次数没扣', runtime.replies[0])
            self.assertNotIn('401', runtime.replies[0])                  # 不把内部错误给用户看

    def test_rejected_delivery_refunds(self):
        service, runtime, client = make_service()
        runtime.accept = False
        runtime.gateway = FakeGateway([GOOD_PLAN])
        service.request(make_msg(), 'x')
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))

    def test_unexpected_exception_refunds_and_releases_busy(self):
        service, runtime, client = make_service()
        runtime.gateway = types.SimpleNamespace(chat=lambda *a, **k: 1 / 0)
        service.request(make_msg(), 'x')
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertNotIn(UID, service._busy)
        self.assertEqual(0, service._pending)

    def test_intimate_terms_default_off(self):
        lingerie = json.dumps(dict(json.loads(GOOD_PLAN), outfit_note='lace lingerie', rating='sensitive'))
        service, runtime, client, _ = self.run_request(replies=[lingerie, lingerie])
        self.assertEqual([], client.requests)                             # 两次都被本地规则拦下，没出图
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))

    def test_sleepwear_allowed_at_stage4_private(self):
        gown = json.dumps(dict(json.loads(GOOD_PLAN), outfit_ref='standard', outfit_note='white cotton nightgown',
                               rating='sensitive'))
        service, runtime, client, _ = self.run_request(replies=[gown])
        self.assertEqual(1, len(client.requests))
        self.assertIn('rating:sensitive', client.requests[0].prompt)

    def test_sleepwear_refused_in_group(self):
        gown = json.dumps(dict(json.loads(GOOD_PLAN), outfit_ref='standard', outfit_note='white cotton nightgown',
                               rating='sensitive'))
        service, runtime, client, _ = self.run_request(replies=[gown, gown], group=True)
        self.assertEqual([], client.requests)                             # 群聊阶段封顶 3，睡裙过不了


class AckWordingTest(unittest.TestCase):
    """回应话术要符合设定：她的世界没有手机和「生图」，只说拍照/取景/整理头纱这类。"""

    def test_all_user_facing_texts_stay_in_world(self):
        import inspect
        texts = list(svc.ACK_SELFIE) + list(svc.ACK_SCENE) + [svc.BUSY_TEXT]
        for text in texts:
            for bad in ('在画', '生图', '画图', '模型', '积分'):
                self.assertNotIn(bad, text)
            self.assertIn('📸', text) if text in svc.ACK_SELFIE + svc.ACK_SCENE else None
        source = inspect.getsource(svc.ImageService)
        for bad in ('在画啦', '画到一半', '没画出来', '画画的地方', '没想好怎么画'):
            self.assertNotIn(bad, source)

    def test_selfie_and_scene_use_their_own_pools(self):
        seen_selfie, seen_scene = set(), set()
        for _ in range(60):
            service, runtime, _ = make_service(image_user_cooldown_seconds=0, sponsor_tier1_ids=[UID], sync=False)
            seen_selfie.add(service.request(make_msg(), svc.SELFIE_REQUEST).split('（')[0])
            service2, _, _ = make_service(image_user_cooldown_seconds=0, sync=False)
            seen_scene.add(service2.request(make_msg(), '在花园里看书').split('（')[0])
        self.assertTrue(seen_selfie <= set(svc.ACK_SELFIE) and len(seen_selfie) >= 2)
        self.assertTrue(seen_scene <= set(svc.ACK_SCENE) and len(seen_scene) >= 2)

    def test_ack_mentions_wait_and_remaining(self):
        service, _, _ = make_service(sync=False)
        ack = service.request(make_msg(), svc.SELFIE_REQUEST)
        self.assertIn('半分钟', ack)
        self.assertIn('还剩 39 张', ack)

    def test_failure_texts_are_photo_voice_and_say_not_charged(self):
        service, runtime, client, _ = ProcessTest().run_request(client=FakeClient(nai.NaiError('x')))
        self.assertIn('没拍成', runtime.replies[0])
        self.assertIn('次数没扣', runtime.replies[0])


class SelfieContextTest(unittest.TestCase):
    """「歌伊自拍」：有上下文就顺着画（走写词模型），没有就画简单的房间自拍占位（不调写词模型）。"""

    def selfie(self, turns=None, scene=None, group=False, uid=UID, mood_snapshot=None, story_ledger=None, **cfg):
        service, runtime, client = make_service(**cfg)
        runtime.gateway = FakeGateway([GOOD_PLAN])
        runtime.store.turns = turns or []
        if scene:
            runtime.store.settings['scene:' + make_msg(uid, group).session.as_text()] = json.dumps(
                {'text': scene, 'updated_at': time.time(), 'covered_to': 0, 'space_id': 'chat'})
        if story_ledger is not None:
            session_key = make_msg(uid, group).session.as_text()
            space_id = 'story:' + str(uuid.uuid4())
            runtime.store.settings['memory.space:' + session_key] = space_id
            runtime.store.settings['scene.generation:' + session_key] = '2'
            runtime.store.settings['story.ledger:' + session_key + ':' + space_id] = json.dumps(
                story_ledger, ensure_ascii=False)
        if mood_snapshot:
            runtime.relationship = types.SimpleNamespace(snapshot=lambda u: mood_snapshot)
        service.request(make_msg(uid, group), svc.SELFIE_REQUEST)
        return service, runtime, client

    def test_no_context_uses_placeholder_without_calling_writer(self):
        service, runtime, client = self.selfie()
        self.assertEqual([], runtime.gateway.requests)                    # 没调写词模型
        self.assertEqual(1, len(client.requests))
        prompt = client.requests[0].prompt
        for needle in ('upper body', 'looking at viewer', 'church dormitory', 'rating:general'):
            self.assertIn(needle, prompt)
        self.assertNotIn('blue hair', prompt)
        self.assertEqual(nai.MODEL_V5_FULL, client.requests[0].model)
        self.assertEqual(5.0, client.requests[0].references[0]['strength'])
        self.assertEqual(1, len(client.requests[0].references))
        self.assertEqual(portraits.load_portrait('standard'), client.requests[0].references[0]['image'])
        self.assertEqual(1, quota.used_this_week(runtime.store, UID))         # 占位图照常扣次数
        self.assertIn('房间里的简单自拍', runtime.tracked[0][1])

    def test_stale_context_does_not_count(self):
        old = time.time() - 3 * 3600
        turns = [{'role': 'assistant', 'sender_id': '', 'content': '下午在擦窗台', 'metadata': {}, 'created_at': old},
                 {'role': 'user', 'sender_id': UID, 'content': '好的', 'metadata': {}, 'created_at': old}]
        service, runtime, client = self.selfie(turns)
        self.assertEqual([], runtime.gateway.requests)                    # 三小时前的话不算「此刻」
        self.assertIn('church dormitory', client.requests[0].prompt)

    def test_fresh_dialogue_is_context(self):
        turns = [{'role': 'assistant', 'sender_id': '', 'content': '刚擦完窗台', 'metadata': {},
                  'created_at': time.time() - 600}]
        service, runtime, client = self.selfie(turns)
        self.assertEqual(2, len(runtime.gateway.requests))                # 走了写词模型
        self.assertIn('刚擦完窗台', runtime.gateway.requests[1][0].messages[1]['content'])
        self.assertIn('walking on a mountain trail', client.requests[0].prompt)   # 用的是模型写的画面

    def test_story_ledger_is_context_for_story_space(self):
        ledger = {'summary': '她在礼拜堂擦长椅', 'plan': '', 'threads': [], 'narrations': [],
                  'scene': {'place': '礼拜堂', 'time': '傍晚', 'present': '两人'}, 'history': []}
        service, runtime, client = self.selfie(story_ledger=ledger)
        self.assertEqual(2, len(runtime.gateway.requests))
        self.assertIn('礼拜堂', runtime.gateway.requests[1][0].messages[1]['content'])

    def test_chat_scene_is_not_image_context(self):
        service, runtime, client = self.selfie(scene='场景：礼拜堂，傍晚；进行中：在擦长椅')
        self.assertEqual([], runtime.gateway.requests)
        self.assertIn('church dormitory', client.requests[0].prompt)

    def test_explicit_scene_always_uses_writer_even_without_context(self):
        service, runtime, client = make_service()
        runtime.gateway = FakeGateway([GOOD_PLAN])
        service.request(make_msg(), '在花园里看书')
        self.assertEqual(2, len(runtime.gateway.requests))

    def test_selfie_word_inside_request_counts_as_selfie(self):
        self.assertTrue(svc.is_selfie('来张自拍'))
        self.assertTrue(svc.is_selfie(svc.SELFIE_REQUEST))
        self.assertFalse(svc.is_selfie('在花园里看书'))

    def test_placeholder_follows_time_and_mood(self):
        from newGeYi.imagegen.situation import Situation
        morning = prompt_writer.placeholder_plan(Situation(now=time.mktime((2026, 11, 22, 8, 0, 0, 0, 0, -1)), mood='困倦'))
        night = prompt_writer.placeholder_plan(Situation(now=time.mktime((2026, 11, 22, 22, 0, 0, 0, 0, -1)), mood='开心'))
        self.assertIn('morning sunlight', morning.prompt)
        self.assertIn('sleepy', morning.prompt)
        self.assertIn('lamp light', night.prompt)
        self.assertIn('bright smile', night.prompt)
        self.assertEqual('', prompt_writer.validate(morning, 2))        # 占位计划本身也过本地规则
        self.assertEqual('', prompt_writer.validate(night, 0))

    def test_group_selfie_charges_the_requester_only(self):
        service, runtime, client = make_service(sponsor_tier1_ids=[UID, '1000000009'], image_user_cooldown_seconds=0)
        runtime.gateway = FakeGateway([GOOD_PLAN] * 3)
        ack = service.request(make_msg(UID, group=True), svc.SELFIE_REQUEST)
        self.assertIn('还剩 39 张', ack)
        self.assertEqual(1, quota.used_this_week(runtime.store, UID))
        self.assertEqual(0, quota.used_this_week(runtime.store, '1000000009'))      # 同群的别人不受影响
        self.assertTrue(runtime.replies[0].startswith('[CQ:at,qq=%s]' % UID))   # 图 @ 的是发指令的人
        service.request(make_msg('1000000009', group=True), svc.SELFIE_REQUEST)
        self.assertEqual(1, quota.used_this_week(runtime.store, '1000000009'))

    def test_group_non_sponsor_cannot_draw_and_is_not_charged(self):
        service, runtime, client = make_service()
        text = service.request(make_msg('999', group=True), svc.SELFIE_REQUEST)
        self.assertIn('赞助者', text)
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, '999'))

    def test_group_placeholder_ignores_other_peoples_chat(self):
        turns = [{'role': 'user', 'sender_id': 'other', 'content': '别人在聊的事', 'metadata': {}, 'created_at': time.time() - 60}]
        service, runtime, client = self.selfie(turns, group=True)
        self.assertEqual([], runtime.gateway.requests)                    # 只有别人的发言 = 对请求者来说没有上下文


class ProactiveTest(unittest.TestCase):
    def setUp(self):
        self.old_random = svc.random.random

    def tearDown(self):
        svc.random.random = self.old_random

    def make(self, **cfg):
        base = {'image_proactive_enabled': True, 'image_proactive_chance': 1.0}
        base.update(cfg)
        service, runtime, client = make_service(**base)
        runtime.gateway = FakeGateway([GOOD_PLAN, GOOD_PLAN])
        return service, runtime, client

    def test_off_by_default(self):
        service, runtime, client = make_service()
        self.assertFalse(service.maybe_proactive(make_msg(), '你好', 4))
        self.assertEqual([], client.requests)

    def test_sends_without_touching_user_quota_and_only_once_a_day(self):
        service, runtime, client = self.make()
        msg = make_msg(uid='999')                                         # 非赞助者也能收到歌伊主动发的图
        self.assertTrue(service.maybe_proactive(msg, '外头下起雨了', 4, '外头下起细雨', now=NOW))
        self.assertEqual(1, len(client.requests))
        self.assertEqual(0, quota.used_this_week(runtime.store, '999', NOW))
        # 必须带上 NOW：发送时用的是固定时间，断言若用真实时间，日期一过就会误报失败
        self.assertEqual(1, quota.proactive_used(runtime.store, '999', NOW))
        self.assertFalse(service.maybe_proactive(msg, '又来了', 4, now=NOW))   # 每人每天最多一张
        self.assertEqual(1, len(client.requests))

    def test_proactive_stays_general_even_at_stage5(self):
        service, runtime, client = self.make()
        service.maybe_proactive(make_msg(), '好想你', 5, now=NOW)
        system = runtime.gateway.requests[1][0].messages[1]['content']
        self.assertIn('亲近（3/5）', system)                                # 封顶到阶段 3
        sit = service.build_situation({'msg': make_msg(), 'uid': UID, 'request': '', 'mode': 'proactive', 'now': NOW,
                                       'stage': 5, 'her_text': '好想你', 'seed_text': '猫'})
        self.assertEqual(3, sit.stage)
        self.assertIn('好想你', sit.describe())
        self.assertIn('猫', sit.describe())

    def test_chance_zero_never_sends(self):
        service, runtime, client = self.make(image_proactive_chance=0)
        svc.random.random = lambda: 0.0
        self.assertFalse(service.maybe_proactive(make_msg(), 'x', 4))
        svc.random.random = self.old_random

    def test_failure_is_silent_and_refunds_proactive_slot(self):
        service, runtime, client = self.make()
        runtime.gateway = FakeGateway(['not json', 'not json'])
        msg = make_msg()
        service.maybe_proactive(msg, 'x', 4, now=NOW)
        self.assertEqual([], runtime.replies)                             # 失败不打扰对方
        self.assertEqual(0, quota.proactive_used(runtime.store, UID, NOW))
        client_error = FakeClient(nai.NaiError('x'))
        service2, runtime2, _ = make_service(client=client_error, image_proactive_enabled=True, image_proactive_chance=1.0)
        runtime2.gateway = FakeGateway([GOOD_PLAN])
        service2.maybe_proactive(msg, 'x', 4, now=NOW)
        self.assertEqual([], runtime2.replies)
        self.assertEqual(0, quota.proactive_used(runtime2.store, UID, NOW))

    def test_decline_in_proactive_is_silent(self):
        service, runtime, client = self.make()
        runtime.gateway = FakeGateway([json.dumps({'decline': True, 'decline_reason': '不好意思'})])
        service.maybe_proactive(make_msg(), 'x', 4, now=NOW)
        self.assertEqual([], runtime.replies)

    def test_synthetic_message_without_event_gets_one(self):
        service, runtime, client = self.make()
        service.maybe_proactive(make_msg(event=None), '你好', 4, now=NOW)
        self.assertEqual(1, len(runtime.replies))

    def test_busy_user_is_skipped(self):
        service, runtime, client = self.make()
        service._busy.add(UID)
        self.assertFalse(service.maybe_proactive(make_msg(), 'x', 4, now=NOW))


class IntegrationTest(unittest.TestCase):
    def test_menu_lists_image_commands(self):
        from newGeYi.routing.commands import CommandRouter
        router = CommandRouter(FakeRuntime())
        menu = router._cmd_menu(make_msg())
        self.assertIn('歌伊自拍', menu)
        self.assertIn('歌伊画图', menu)
        self.assertNotIn('赞助', menu.split('鸣谢')[0])                    # 菜单正文不提赞助/档位/额度数字

    def test_command_router_try_image(self):
        from newGeYi.routing.commands import CommandRouter
        service, runtime, client = make_service()
        runtime.image_service = service
        runtime.gateway = FakeGateway([GOOD_PLAN])
        router = CommandRouter(runtime)
        # 走正式入口 try_handle（指令由登记表分发），而不是调内部方法
        self.assertTrue(router.try_handle(say('歌伊自拍')))
        self.assertTrue(any('📸' in text for text in runtime.replies))      # 测试用同步线程池，图会先于回应话发出
        self.assertEqual(1, len(client.requests))
        self.assertFalse(router.try_handle(say('歌伊画画好看吗')))
        runtime.replies.clear()
        self.assertTrue(router.try_handle(say('歌伊画图额度')))
        self.assertIn('1/40', runtime.replies[0])
        self.assertIn('本周', runtime.replies[0])

    def test_command_router_passes_style_to_selfie_and_scene_generation(self):
        from newGeYi.imagegen.styles import STYLE_PRESETS
        from newGeYi.routing.commands import CommandRouter

        for command, style in (('歌伊自拍1', '1'), ('歌伊画图：２ 在窗边喝茶', '2'), ('歌伊自拍 3', '3'),
                               ('歌伊自拍 4', '4'), ('歌伊自拍 5', '5'),
                               ('歌伊自拍 6', '6'), ('歌伊自拍 7', '7')):
            with self.subTest(command=command):
                service, runtime, client = make_service(image_artist='artist:old-default')
                runtime.image_service = service
                runtime.gateway = FakeGateway([GOOD_PLAN])
                self.assertTrue(CommandRouter(runtime).try_handle(say(command)))
                req = client.requests[0]
                self.assertTrue(req.prompt.startswith(STYLE_PRESETS[style] + ', rating:general, '))
                if style == '2':
                    self.assertIn('在窗边喝茶', runtime.gateway.requests[1][0].messages[-1]['content'])
                    self.assertNotIn('２ 在窗边喝茶', runtime.gateway.requests[1][0].messages[-1]['content'])
                else:
                    self.assertEqual([], runtime.gateway.requests)

    def test_invalid_style_does_not_consume_quota(self):
        from newGeYi.routing.commands import CommandRouter

        service, runtime, client = make_service()
        runtime.image_service = service
        router = CommandRouter(runtime)
        self.assertTrue(router.try_handle(say('歌伊画图 8 在窗边喝茶')))
        self.assertIn('请选择 1–7', runtime.replies[-1])
        self.assertFalse(router.try_handle(say('歌伊自拍 好不好看')))
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))

    def test_command_router_ignores_bots(self):
        from newGeYi.routing.commands import CommandRouter
        service, runtime, client = make_service()
        runtime.image_service = service
        msg = say('歌伊自拍')
        msg = type(msg)(**{**msg.__dict__, 'sender_is_bot': True})
        self.assertFalse(CommandRouter(runtime).try_handle(msg))        # 机器人发的不当指令，落回聊天流程

    def test_private_active_attaches_picture_after_text(self):
        from newGeYi.routing.private_active import PrivateActiveService
        from newGeYi.tests.test_private_active import BASE, HOUR, FakeEpisodes, FakeRelationship, _msg
        from newGeYi.tests.test_private_active import FakeRuntime as ActiveRuntime
        from newGeYi.tests.test_private_active import SESSION
        runtime = ActiveRuntime(private_active_enabled=True)
        runtime.relationship = FakeRelationship(stage=4)
        runtime.episodes = FakeEpisodes()
        calls = []
        runtime.image_service = types.SimpleNamespace(
            maybe_proactive=lambda msg, text, stage, seed_text='', now=None: calls.append((text, stage, seed_text)) or True)
        service = PrivateActiveService(runtime, runtime.config, runtime.episodes)
        service.remember(_msg('嗯'))
        service.planner.note_user_message(SESSION, '嗯', now=BASE - 80 * HOUR)
        sent = service.tick(now=BASE)
        self.assertEqual(1, len(sent))
        self.assertEqual(1, len(calls))
        self.assertEqual((sent[0][1], 4), calls[0][:2])

    def test_private_active_picture_failure_does_not_break_sending(self):
        from newGeYi.routing.private_active import PrivateActiveService
        from newGeYi.tests.test_private_active import BASE, HOUR, FakeEpisodes, FakeRelationship, _msg, SESSION
        from newGeYi.tests.test_private_active import FakeRuntime as ActiveRuntime
        runtime = ActiveRuntime(private_active_enabled=True)
        runtime.relationship = FakeRelationship(stage=4)
        runtime.episodes = FakeEpisodes()
        runtime.image_service = types.SimpleNamespace(maybe_proactive=lambda *a, **k: 1 / 0)
        service = PrivateActiveService(runtime, runtime.config, runtime.episodes)
        service.remember(_msg('嗯'))
        service.planner.note_user_message(SESSION, '嗯', now=BASE - 80 * HOUR)
        self.assertEqual(1, len(service.tick(now=BASE)))

    def test_new_config_keys_have_defaults_and_panel_support(self):
        from newGeYi import config as plugin_config
        from newGeYi import panel_helpers
        for key in ('image_gen_enabled', 'image_gen_group_enabled', 'image_weekly_quota_tier1', 'image_weekly_quota_tier2',
                    'image_proactive_enabled', 'image_proactive_chance', 'image_allow_intimate', 'image_artist'):
            self.assertIn(key, plugin_config.DEFAULT_CONFIG, key)
            self.assertIn(key, panel_helpers.EDITABLE_KEYS, key)
        self.assertFalse(plugin_config.DEFAULT_CONFIG['image_gen_enabled'])
        self.assertFalse(plugin_config.DEFAULT_CONFIG['image_proactive_enabled'])
        self.assertFalse(plugin_config.DEFAULT_CONFIG['image_allow_intimate'])
        self.assertEqual((40, 40), (plugin_config.DEFAULT_CONFIG['image_weekly_quota_tier1'],
                                  plugin_config.DEFAULT_CONFIG['image_weekly_quota_tier2']))

    def test_api_key_config_is_redacted_in_panel(self):
        from newGeYi import panel_helpers
        redactor = panel_helpers.Redactor()
        redactor.update({'image_nai_api_key': 'uai_secret_value_123'})
        self.assertNotIn('uai_secret_value_123', redactor.text('token=uai_secret_value_123 failed'))
        self.assertNotIn('image_nai_api_key', redactor.clean({'image_nai_api_key': 'x', 'ok': 1}))


if __name__ == '__main__':
    unittest.main()
