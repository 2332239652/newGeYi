# -*- encoding: utf-8 -*-
"""歌伊生图服务（docs/IMAGEGEN.md）：把 imagegen/ 接上命令、主动私聊、额度和发送。

两种触发（骰主 2026-11-22 定）：
- **用户主动**：「歌伊自拍」「歌伊画图 <画面>」，群聊私聊都能用，**赞助者**才有额度（按周计，骰主不限）；
- **歌伊主动**：挂在周期性主动私聊后面，按概率带一张图，**不占用户额度**，每人每天最多一张（`image_proactive_*`，默认关）。

生图要二十多秒，所以：先回一句符合设定的话（「📸 等我整理下头纱～」这类，见 ACK_*），任务进**独立的小线程池**（不占聊天调度的 worker），画完单独发一条。
额度先占位后生图，失败/婉拒退回；同一个人同一时间只画一张。群聊里只出普通级的图（阶段按 3 封顶），带私密感的衣着只在私聊里按好感阶段放行。
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import random
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import get_state_dir
from ..context import image_attachments
from ..imagegen import client as nai
from ..imagegen import outfit as outfit_mode
from ..imagegen import portraits, prompt_writer, quota, style_selection
from ..imagegen.situation import Situation
from ..imagegen.styles import STYLE_PRESETS
from ..presentation.renderer import (SEND_AT, SEND_IMAGE, escape_message_text,
                                     outbound_actions, safe_outbound_text)
from ..storage.safety import attributed
from . import image_scope, sponsors

logger = logging.getLogger('newGeYi.image_service')

SELFIE_REQUEST = '想看看你现在的样子（面向镜头的近景或半身像）'
BUSY_TEXT = '上一张还没拍好呢，等我一下再来嘛～'
# 回应话术：她生活在没有手机的世界里，不说「在画/生图」，用「拍照/取景/整理头纱」这类符合设定的说法（骰主 2026-11-22 定）。
# 自拍类（没指定画面）和指定了画面的各一组，随机抽一句，后面接大约的等待时间和剩余张数。
ACK_SELFIE = (
    '📸 诶、现在吗……等一下，我先整理整理头纱～',
    '📸 好呀好呀，站好站好……要拍啦，稍等一会儿哦～',
    '📸 唔……让我找个光线好一点的地方，马上就好～',
    '📸 等、等我一下，我先把头发理一理……',
)
ACK_SCENE = (
    '📸 好呀，我去找个合适的地方，稍等一会儿哦～',
    '📸 让我想想怎么拍才好看……等我一下下～',
    '📸 嗯嗯，等我布置一下，马上给你看～',
)
MAX_REQUEST_CHARS = 120
OUTPUT_KEEP_SECONDS = 24 * 3600
# 「她此刻在做什么」的上下文只认最近 2 小时内的（与状态纸条的有效期一致）；更早的话不能当现在
CONTEXT_FRESH_SECONDS = 2 * 3600
V5_SCENE_CHARACTER_STRENGTH = 2.5


def resolve_token(config: dict) -> str:
    """积分站开放接口 token（uai_）：环境变量 > 配置 `image_nai_api_key` > NovelAIPainterV9 的 api_keys.json（与画图插件共用一份）。"""
    token = os.environ.get('GEYI_NAI_TOKEN', '').strip() or str(config.get('image_nai_api_key') or '').strip()
    if token:
        return token
    path = str(config.get('image_nai_keys_file') or '').strip()
    candidate = Path(path) if path else get_state_dir().parent / 'NovelAIPainterV9' / 'data' / 'api_keys.json'
    try:
        data = json.loads(candidate.read_text(encoding='utf-8'))
        return str(data.get('nai') or '').strip()
    except (OSError, ValueError):
        return ''


def is_selfie(request_text: str) -> bool:
    """没指定具体画面的「自拍」：有上下文就顺着她此刻在做的事画，没有就画简单的房间自拍占位。"""
    request_text = str(request_text or '')
    return request_text == SELFIE_REQUEST or '自拍' in request_text


class ImageService:
    """`runtime` 需要提供 config/store/gateway/reply/permissions/relationship/sleep/is_resting/make_proactive_event/_track_self_sent。"""

    def __init__(self, runtime, client_factory=None, executor=None):
        self.r = runtime
        self._client_factory = client_factory
        self._executor = executor
        self._lock = threading.Lock()
        self._closed = False
        self._busy = set()
        self._busy_jobs = {}
        self._pending = 0
        self._last_at = {}
        self._outfit_requests = image_scope.PendingOutfits()

    # ---------------- 配置 ----------------
    @property
    def cfg(self) -> dict:
        return self.r.config

    def enabled(self) -> bool:
        # 没放立绘就不开放：精确参考靠立绘锁角色，没有参考图生出来的是别人
        return bool(self.cfg.get('image_gen_enabled', False)) and portraits.has_portraits()

    def _num(self, key: str, default: float) -> float:
        try:
            return float(self.cfg.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pool = self._executor
        if pool is not None:
            # 已排队的任务仍进入 _run，走 finally 退回占位，不再发起新的生成。
            pool.shutdown(wait=False)

    def _pool(self):
        with self._lock:
            if self._closed:
                raise RuntimeError('生图服务已关闭')
            if self._executor is None:
                workers = max(1, min(4, int(self._num('image_max_concurrent', 2))))
                self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='geyi-image')
            return self._executor

    def _client(self):
        if self._client_factory is not None:
            return self._client_factory()
        return nai.NaiClient(resolve_token(self.cfg))

    # ---------------- 用户主动：命令入口 ----------------
    def quota_text(self, msg) -> str:
        uid = str(msg.sender_id)
        limit = quota.weekly_limit(self.cfg, uid, self._is_master(msg))
        if limit is None:
            return f'你是骰主，拍照不限次数～（本周已拍 {quota.used_this_week(self.r.store, uid)} 张）'
        if limit <= 0:
            return self._not_sponsor_text()
        used = quota.used_this_week(self.r.store, uid)
        return f'本周的拍照额度：{used}/{limit} 张（{sponsors.tier_name(self.cfg, uid)}）。用「歌伊自拍」或「歌伊画图 想看的画面」。'

    @staticmethod
    def _not_sponsor_text() -> str:
        # 不写各档张数：菜单/公开文案里不出现档位和额度（2026-11-11 骰主定，免得「凭什么他有 5 张我只有 3 张」）
        return '拍照是赞助者的小福利哦～支持一下歌伊的话就能解锁啦（赞助到期后会暂停）。'

    def style_text(self, msg, mode: str, value: str = '') -> str:
        return style_selection.preference_text(self.r.store, str(msg.sender_id), mode, value)

    # ---------------- 场景绑定与复查 ----------------
    def _capture_scope(self, msg, *, mode: str, permission: dict | None = None) -> dict:
        """冻结原空间/代次/设定卡/遗忘代次；消息入口已冻结空间时以它为准，随后用 matches 判断是否过期。"""
        session_key = msg.session.as_text()
        frozen_space = str(getattr(msg, 'memory_space_id', '') or '')
        frozen_gen = getattr(msg, 'space_generation', 0) if frozen_space else None
        return image_scope.capture(
            self.r.store, session_key, str(msg.sender_id),
            space_id=frozen_space or None, generation=frozen_gen,
            permission=permission,
        )

    def _permission(self, msg, mode: str, limit=None, is_master: bool = False) -> dict:
        """只收会影响「能不能发」的开关，不收心情、偏好、剧情开关等无关背景。"""
        store = self.r.store
        perm = {'mode': mode, 'uid': str(msg.sender_id), 'enabled': bool(self.enabled()),
                'group': bool(msg.is_group)}
        if mode == 'proactive':
            session_key = msg.session.as_text()
            perm.update({
                'image_proactive_enabled': bool(self.cfg.get('image_proactive_enabled', False)),
                'private_active_enabled': bool(self.cfg.get('private_active_enabled', False)),
                'private_enabled': bool(self.cfg.get('private_enabled', False)),
                'consent': str(store.get_setting('privactive.consent:' + session_key) or '1') != '0',
                'quiet': str(store.get_setting('private_companion:quiet:' + session_key) or '') == '1',
            })
        else:
            perm.update({'master': bool(is_master), 'limit': limit})
            if msg.is_group:
                perm['group_enabled'] = bool(self.cfg.get('image_gen_group_enabled', True))
        return perm

    def _permission_now(self, job: dict) -> dict:
        msg = job['msg']
        if job['mode'] == 'proactive':
            return self._permission(msg, 'proactive')
        is_master = self._is_master(msg)
        limit = quota.weekly_limit(self.cfg, str(msg.sender_id), is_master)
        return self._permission(msg, 'user', limit, is_master)

    def _blocked(self, job: dict) -> bool:
        session_key = job['msg'].session.as_text()
        try:
            if self.r.is_resting(session_key):
                return True
        except Exception:  # noqa: BLE001 - 状态读不出时宁可取消
            logger.debug('复查休息状态失败', exc_info=True)
            return True
        if job['mode'] == 'proactive':
            return self._asleep()
        return not job.get('master') and self._asleep()

    def _source_present(self, job: dict) -> bool:
        """主动私聊的原话是否还在当前会话（撤回/清空后消失）。没有原文快照的旧任务放行。"""
        target = str(job.get('source_text') or '').strip()
        if not target:
            return True
        msg = job['msg']
        scope = job['scope']
        try:
            rows = self.r.store.recent_turns(msg.session.as_text(), 80)
        except Exception:  # noqa: BLE001
            logger.debug('复查主动原话失败', exc_info=True)
            return False
        for row in reversed(rows):
            if row.get('role') != 'assistant':
                continue
            content = str(row.get('content') or '')
            if ' '.join(content.split()) != target:
                continue
            if image_scope.turn_visible(row.get('metadata') or {}, 'assistant', content, scope,
                                        is_group=False, uid=str(msg.sender_id)):
                return True
        return False

    def _still_valid(self, job: dict) -> tuple[bool, str]:
        if self._closed:
            return False, 'closed'
        if job.get('cancelled'):
            return False, 'cancelled'
        if not job.get('scope'):
            return False, 'scope'
        ok, reason = image_scope.matches(self.r.store, job['scope'], self._permission_now(job))
        if not ok:
            return False, reason
        if self._blocked(job):
            return False, 'resting'
        if job['mode'] == 'proactive' and not self._source_present(job):
            return False, 'source'
        return True, ''

    def _verify_stage(self, job: dict, stage: str) -> bool:
        ok, reason = self._still_valid(job)
        if not ok:
            logger.info('生图任务取消（%s） | 原因=%s | …%s', stage, reason, job['uid'][-4:])
        return ok

    def _begin_delivery(self, job: dict) -> bool:
        with self._lock:
            if not self._verify_stage(job, '发送前'):
                return False
            job['sending'] = True
            return True

    def cancel(self, msg) -> str:
        uid, key = str(msg.sender_id), msg.session.as_text()
        outfit = self._outfit_requests.cancel(msg)
        with self._lock:
            job = self._busy_jobs.get(uid)
            if job and job['mode'] == 'user' and job['msg'].session.as_text() == key:
                if job.get('sending'):
                    return '这张图已经开始发送，不能撤回。'
                job['cancelled'] = True
                return '已取消这次生图，不会扣额度。'
        return '已取消换装等图。' if outfit else '这里没有可取消的图片任务。'

    def _drop_stale_busy(self, uid: str) -> None:
        """调用方持锁；上一张已换场景/清空/改卡/遗忘就把它标取消，让新请求不必等它。"""
        job = self._busy_jobs.get(uid)
        if job is None:
            return
        if image_scope.matches(self.r.store, job.get('scope'))[0]:
            return
        job['cancelled'] = True
        self._busy.discard(uid)
        self._busy_jobs.pop(uid, None)

    def _proactive_source(self, msg, scope: dict, text: str) -> str:
        """找回主动私聊那句话在 turns 里的原文；找不到返回 ''（旧任务没有原文快照，阻断条件照常生效）。"""
        target = ' '.join(str(text or '').split())
        if not target:
            return ''
        try:
            rows = self.r.store.recent_turns(msg.session.as_text(), 40)
        except Exception:  # noqa: BLE001
            logger.debug('读取主动原话失败', exc_info=True)
            return ''
        for row in reversed(rows):
            if row.get('role') != 'assistant':
                continue
            content = str(row.get('content') or '')
            if ' '.join(content.split()) != target:
                continue
            if image_scope.turn_visible(row.get('metadata') or {}, 'assistant', content, scope,
                                        is_group=False, uid=str(msg.sender_id)):
                return target
        return ''

    def request(self, msg, request_text: str, *, change_outfit: bool = False) -> str:
        """用户要图：返回要回给用户的话（空串 = 静默）。通过所有检查后任务已进线程池。"""
        if self._closed:
            return ''
        if not self.enabled():
            return '拍照的功能暂时没有开放哦。'
        if msg.is_group and not self.cfg.get('image_gen_group_enabled', True):
            return '群里暂时不能拍，私聊找我吧～'
        session_key = msg.session.as_text()
        is_master = self._is_master(msg)
        if self.r.is_resting(session_key):
            return ''
        if not is_master and self._asleep():
            return '歌伊睡着啦……明天再来找她画吧～'
        uid = str(msg.sender_id)
        limit = quota.weekly_limit(self.cfg, uid, is_master)
        if limit == 0:
            return self._not_sponsor_text()
        scope = self._capture_scope(msg, mode='user', permission=self._permission(msg, 'user', limit, is_master))
        if not image_scope.matches(self.r.store, scope)[0]:
            return ''                                      # 入口消息已属于旧篇章/旧代次
        outfit_text = request_text
        try:
            style, request_text = style_selection.split_request(request_text)
        except ValueError as exc:
            return str(exc)
        reference = None
        if change_outfit:
            if outfit_mode.scene_conflicts(request_text):
                return outfit_mode.CONFLICT
            try:
                reference = self._outfit_reference(msg)
            except ValueError as exc:
                return str(exc)
            if not reference.attachment:
                self._outfit_requests.remember(
                    msg, outfit_text, time.monotonic(), outfit_mode.WAIT_SECONDS, scope)
                return outfit_mode.WAIT_PROMPT
            self._outfit_requests.take(msg, time.monotonic(), self.r.store)
            request_text = request_text or outfit_mode.DEFAULT_SCENE
        style = style or style_selection.user_style(self.r.store, uid)
        request_text = request_text[:MAX_REQUEST_CHARS] or SELFIE_REQUEST
        now = time.time()
        units = outfit_mode.QUOTA_UNITS if change_outfit else 1
        job = {'msg': msg, 'uid': uid, 'request': request_text, 'mode': 'user', 'now': now, 'master': is_master,
               'selfie': not change_outfit and is_selfie(request_text), 'style': style, 'outfit_mode': reference,
               'quota_units': units, 'scope': scope}
        with self._lock:
            if self._closed:
                return ''
            self._drop_stale_busy(uid)
            if uid in self._busy:
                return BUSY_TEXT
            gap = self._num('image_user_cooldown_seconds', 20)
            if not is_master and now - self._last_at.get(uid, 0) < gap:
                return '稍等一下下再来嘛，我手还没歇好～'
            if self._pending >= int(self._num('image_max_pending', 6)):
                return '现在排队的人有点多，等一会儿再来找我吧～'
            if not quota.reserve(self.r.store, uid, limit, now, units=units):
                if change_outfit:
                    return '换装需要 2 张额度，这周剩余次数不足。'
                return f'这周的次数用完啦（每周 {limit} 张），下周一再来～'
            self._busy.add(uid)
            self._busy_jobs[uid] = job
            self._pending += 1
            self._last_at[uid] = now
        try:
            self._pool().submit(self._run, job)
        except Exception:  # noqa: BLE001
            logger.exception('生图任务提交失败')
            self._finish(job, refund=True)
            return '' if self._closed else '好像出了点小状况，次数没扣，稍后再试～'
        left = '' if limit is None else f'（这周还剩 {max(0, limit - quota.used_this_week(self.r.store, uid, now))} 张）'
        ack = random.choice(ACK_SELFIE if job['selfie'] else ACK_SCENE)
        return f'{ack}（大概要等半分钟）{left}'

    def receive_outfit_picture(self, msg) -> bool:
        if not image_attachments.has_attachment(msg.raw_text):
            return False
        scene = self._outfit_requests.take(msg, time.monotonic(), self.r.store)
        if scene is None:
            return False
        reply = self.request(msg, scene, change_outfit=True)
        if reply:
            self.r.reply(msg, reply)
        return True

    def _outfit_reference(self, msg):
        try:
            attachment = image_attachments.current_attachment_ref(msg.raw_text)
        except image_attachments.MultipleAttachments as exc:
            raise ValueError(outfit_mode.ONE_IMAGE_ERROR) from exc
        except ValueError as exc:
            raise ValueError(outfit_mode.ATTACHMENT_ERROR) from exc
        return outfit_mode.attachment_reference(self.cfg, attachment)

    # ---------------- 歌伊主动：主动私聊之后 ----------------
    def maybe_proactive(self, msg, text: str, stage: int, seed_text: str = '', now: float | None = None) -> bool:
        """主动私聊发出后调用：按概率再带一张图。不占用户额度；返回是否已安排。"""
        try:
            if not (self.enabled() and self.cfg.get('image_proactive_enabled', False)):
                return False
            if random.random() >= self._num('image_proactive_chance', 0.35):
                return False
            if msg.is_group:
                return False
            session_key = msg.session.as_text()
            if not (self.cfg.get('private_active_enabled', False) and self.cfg.get('private_enabled', False)):
                return False
            if str(self.r.store.get_setting('privactive.consent:' + session_key) or '1') == '0':
                return False
            if str(self.r.store.get_setting('private_companion:quiet:' + session_key) or '') == '1':
                return False
            if self._asleep() or self.r.is_resting(session_key):
                return False
            uid = str(msg.sender_id)
            now = time.time() if now is None else now
            scope = self._capture_scope(
                msg, mode='proactive', permission=self._permission(msg, 'proactive'))
            if scope['space_id'] != 'chat' or not image_scope.matches(self.r.store, scope)[0]:
                return False
            source_text = self._proactive_source(msg, scope, text)
            job = {'msg': msg, 'uid': uid, 'request': '', 'mode': 'proactive', 'now': now, 'master': False,
                   'her_text': text, 'seed_text': seed_text, 'stage': int(stage), 'scope': scope,
                   'source_text': source_text}
            with self._lock:
                self._drop_stale_busy(uid)
                if (self._closed or uid in self._busy
                        or self._pending >= int(self._num('image_max_pending', 6))):
                    return False
                daily_limit = int(self._num('image_proactive_daily_per_user', 1))
                if not quota.reserve_proactive(self.r.store, uid, daily_limit, now):
                    return False
                self._busy.add(uid)
                self._busy_jobs[uid] = job
                self._pending += 1
            try:
                self._pool().submit(self._run, job)
            except Exception:  # noqa: BLE001
                logger.exception('主动配图任务提交失败')
                self._finish(job, refund=True)
                return False
            return True
        except Exception:  # noqa: BLE001 - 配图是锦上添花，任何问题都不能影响主动私聊本身
            logger.exception('主动配图判断失败')
            return False

    # ---------------- 任务 ----------------
    def _is_master(self, msg) -> bool:
        try:
            return bool(self.r.permissions.is_master(msg))
        except Exception:  # noqa: BLE001
            return False

    def _asleep(self) -> bool:
        try:
            phase = getattr(self.r.sleep, 'phase', None)
            return bool(callable(phase) and str(phase() or '') == 'asleep')
        except Exception:  # noqa: BLE001
            return False

    def _finish(self, job: dict, refund: bool) -> None:
        with self._lock:
            if self._busy_jobs.get(job['uid']) is job:
                self._busy.discard(job['uid'])
                self._busy_jobs.pop(job['uid'], None)
            elif job['uid'] not in self._busy_jobs:
                self._busy.discard(job['uid'])
            self._pending = max(0, self._pending - 1)
        if refund:
            try:
                if job['mode'] == 'proactive':
                    quota.release_proactive(self.r.store, job['uid'], job['now'])
                else:
                    quota.release(self.r.store, job['uid'], job['now'], units=job.get('quota_units', 1))
            except Exception:  # noqa: BLE001
                logger.exception('生图额度退回失败')

    def _run(self, job: dict) -> None:
        refund = True
        try:
            if not self._closed:
                refund = not self.process(job)
        except Exception:  # noqa: BLE001 - 线程里的异常不能悄悄吞掉，也不能让额度卡死
            logger.exception('生图任务失败 | …%s', job['uid'][-4:])
            self._say(job, '拍到一半出了点问题，这次不扣次数，稍后再试试～')
        finally:
            self._finish(job, refund)

    def _say(self, job: dict, text: str) -> None:
        if self._closed or job['mode'] == 'proactive' or not text:
            return                                           # 主动配图失败/婉拒都不打扰对方
        scope = job.get('scope')
        if scope and not image_scope.matches(self.r.store, scope)[0]:
            return                                           # 已切篇/清空/改卡/遗忘：不在新场景里提旧图
        msg = job['msg']
        try:
            prefix = (SEND_AT % job['uid'] + ' ') if msg.is_group else ''     # 群里图是稍后才到的，@ 一下请求者
            out = prefix + safe_outbound_text(text)
            self.r.reply(self._with_event(msg), outbound_actions(out) if prefix else out)
        except Exception:  # noqa: BLE001
            logger.exception('生图提示发送失败')

    def _with_event(self, msg):
        """主动私聊合成的消息没有事件：造一个能发私聊的（找不到对应账号就返回原样，发送会失败并被记录）。"""
        if getattr(msg, 'event', None) is not None:
            return msg
        maker = getattr(self.r, 'make_proactive_event', None)
        event = maker(msg.session.bot_hash) if callable(maker) else None
        return dataclasses.replace(msg, event=event) if event is not None else msg

    def _stage_and_mood(self, msg, job: dict):
        """（有效阶段, 心情）。群聊不读私聊关系/心情；骰主/豁免者按 4（睡裙泳装级）。"""
        if msg.is_group:
            return 2, ''                                        # 群里不读私聊关系与心情，只按普通日常
        if job['mode'] == 'proactive':
            stage, mood = min(int(job.get('stage', 4)), 3), ''     # 没人要的图只出普通日常，带私密感的衣着只在对方点名时才有
        else:
            stage, mood = 2, ''
            try:
                snap = self.r.relationship.snapshot(str(msg.sender_id))
                stage = 4 if snap.get('exempt') else int(snap.get('stage') or 0)
                mood = str(snap.get('mood') or '')
            except Exception:  # noqa: BLE001 - 关系系统读不出来就按保守的阶段 2
                logger.debug('读取关系阶段失败', exc_info=True)
        if msg.is_group:
            stage = min(stage, 3)
        return stage, mood

    def _ensure_job_scope(self, job: dict) -> dict:
        """旧调用没带场景快照时补一份当前快照（之后仍按快照复查，不会把旧消息认成新场景）。"""
        if job.get('scope'):
            return job
        try:
            permission = self._permission_now(job)
        except Exception:  # noqa: BLE001
            permission = None
        scope = self._capture_scope(job['msg'], mode=job['mode'], permission=permission)
        return {**job, 'scope': scope}

    def build_situation(self, job: dict) -> Situation:
        msg = job['msg']
        store, session_key = self.r.store, msg.session.as_text()
        scope = job.get('scope') or self._ensure_job_scope(job)['scope']
        stage, mood = self._stage_and_mood(msg, job)
        sit = Situation(now=job['now'], stage=stage, mood=mood, request=job.get('request', ''),
                        her_last_text=job.get('her_text', ''), seed_text=job.get('seed_text', ''),
                        label=job['mode'])
        try:
            sit.sleep_phase = str(self.r.sleep.phase() or 'awake')
        except Exception:  # noqa: BLE001
            pass
        try:
            sit.scene_brief = image_scope.story_material(store, session_key, scope['space_id'])
        except Exception:  # noqa: BLE001
            logger.debug('读取剧情取材失败', exc_info=True)
        try:
            uid = str(msg.sender_id)
            rows = store.recent_turns(session_key, 40 if scope['space_id'] != 'chat' else 14)
            dialogue = []
            for row in rows:
                role = row.get('role')
                content = str(row.get('content') or '')
                meta = row.get('metadata') or {}
                if role not in ('user', 'assistant'):
                    continue
                if not image_scope.turn_visible(meta, role, content, scope, is_group=msg.is_group, uid=uid):
                    continue                                  # 别的空间/旧代次的对话、无收件人的群图都不能带上
                if msg.is_group and role == 'user' and str(row.get('sender_id') or '') != uid:
                    continue                                  # 群聊只带请求者自己的话，别把别人的聊天带进画面
                stamp = float(row.get('created_at') or job['now'])
                if not 0 <= job['now'] - stamp <= CONTEXT_FRESH_SECONDS:
                    continue  # 排队后才发生的对话和两小时前的旧话都不属于请求时的上下文。
                if content.strip():
                    dialogue.append((role, content))
            sit.dialogue = dialogue[-8:]
            if not sit.her_last_text:
                last = [text for role, text in dialogue if role == 'assistant']
                sit.her_last_text = last[-1] if last else ''
        except Exception:  # noqa: BLE001
            logger.debug('读取最近对话失败', exc_info=True)
        return sit

    @staticmethod
    def has_context(sit: Situation) -> bool:
        """有没有可以「顺着」画的上下文：新鲜的状态纸条、两小时内的对话、她刚说的话，或主动私聊带来的小事。"""
        return bool(sit.scene_brief or sit.dialogue or sit.her_last_text or sit.seed_text)

    @attributed
    def process(self, job: dict) -> bool:
        """同步执行一个任务；返回是否真的出图并发送（决定额度扣不扣）。"""
        job = self._ensure_job_scope(job)
        if not self._verify_stage(job, '开始'):
            return False
        msg = job['msg']
        session_key = msg.session.as_text()
        sit = self.build_situation(job)
        costume = job.get('outfit_mode')
        if costume and costume.attachment:
            try:
                picture = image_attachments.read_attachment_bytes(self.r.images, costume.attachment)
                costume = outfit_mode.resolve_attachment(costume, picture)
            except (OSError, ValueError):
                self._say(job, outfit_mode.ATTACHMENT_ERROR)
                return False
            job['outfit_mode'] = costume
        if job.get('selfie') and not self.has_context(sit):
            # 没有任何可顺着的上下文：不调写词模型，直接出一张简单的房间自拍占位
            plan, trace = prompt_writer.placeholder_plan(sit), [(0, 'placeholder')]
        else:
            writer = prompt_writer.PromptWriter(self.r.gateway,
                                                allow_intimate=bool(self.cfg.get('image_allow_intimate', False)))
            model = costume.model if costume else nai.normalize_model(
                self.cfg.get('image_gen_model', 'nai-diffusion-5-full'),
            )
            plan, trace = writer.write(sit, session_key=session_key, locked_outfit=costume is not None, model=model)
        if plan is None:
            if costume and any(detail == outfit_mode.CONFLICT for _, detail in trace):
                self._say(job, outfit_mode.CONFLICT)
                return False
            logger.warning('生图：画面导演没写出合格计划 | …%s | %s', job['uid'][-4:], trace)
            self._say(job, '这次没想好怎么拍，次数没扣，再试一次吧～')
            return False
        if plan.decline:
            logger.info('生图：婉拒 | …%s | 阶段=%s | %s', job['uid'][-4:], sit.stage, plan.decline_reason[:40])
            self._say(job, plan.decline_reason or '这个……不太好意思画啦。')
            return False
        if not self._verify_stage(job, '出图前'):
            return False
        safety = getattr(self.r.store, 'safety', None)
        if safety and not safety.check(msg.session.target_id if msg.is_group else '', msg.sender_id, 'image'):
            return False
        req = self._make_image_request(job, plan)
        started = time.time()
        try:
            result = self._client().generate(req)
        except nai.NaiUnavailable as exc:
            logger.error('生图通道不可用（检查 token/接口）：%s', exc)
            self._say(job, '今天好像拍不了……次数没扣，稍后再试～')
            return False
        except nai.NaiError as exc:
            logger.warning('生图失败：%s', exc)
            self._say(job, '这次没拍成（光线不太对），次数没扣，再试一次吧～')
            return False
        if not self._verify_stage(job, '出图后未发'):
            return False
        path = self._save_jpeg(result.png)
        text = (SEND_AT % job['uid'] + ' ' if msg.is_group else '') + SEND_IMAGE % escape_message_text(
            f'file:///{path.resolve()}', parameter=True)
        if not self._begin_delivery(job):
            return False
        out = self.r.reply(self._with_event(msg), outbound_actions(text))
        if not getattr(out, 'accepted', False):
            logger.warning('生图：图片发送被拒 | …%s | %s', job['uid'][-4:], getattr(out, 'error', ''))
            self._say(job, '这张图没发出去，次数没扣，稍后再试吧～')
            return False
        self._remember(msg, plan, job)
        logger.info('生图完成 | 来源=%s | …%s | 阶段=%s | 立绘=%s | 分级=%s | 写词=%s | 总耗时 %.0fs（出图 %.0fs）| %s',
                    job['mode'], job['uid'][-4:], sit.stage, plan.outfit_ref, plan.rating,
                    '占位自拍' if trace and trace[0][1] == 'placeholder' else f'重试{len(trace) - 1}次',
                    time.time() - job['now'], result.elapsed_ms / 1000.0, plan.scene_cn)
        return True

    def _make_image_request(self, job: dict, plan):
        artist = STYLE_PRESETS.get(job.get('style')) or str(self.cfg.get('image_artist') or '').strip()
        costume = job.get('outfit_mode')
        model = costume.model if costume else nai.normalize_model(
            self.cfg.get('image_gen_model', 'nai-diffusion-5-full'))
        req = prompt_writer.assemble(plan, artist=artist or prompt_writer.DEFAULT_ARTIST,
                                     model=model, requested_scene=job.get('request', ''),
                                     locked_outfit=costume is not None)
        req.model = model
        strength = 1.0 if req.model == nai.MODEL_V45_FULL else nai.MAX_V5_REFERENCE_STRENGTH
        if costume:
            strength = outfit_mode.CHARACTER_STRENGTH
        elif model == nai.MODEL_V5_FULL and job.get('mode') == 'user' and not job.get('selfie') and job.get('request'):
            strength = V5_SCENE_CHARACTER_STRENGTH
            if job.get('style') == '1':
                req.sampler = 'k_euler_ancestral'
        identity = portraits.DEFAULT_PORTRAIT if costume else plan.outfit_ref
        refs = [{'image': portraits.load_portrait(identity), 'type': 'character', 'strength': strength}]
        style = portraits.load_optional_reference(self.cfg.get('image_style_reference', ''))
        if style:
            refs.append({'image': style, 'type': 'style', 'strength': 1.0})
        garment = costume.image if costume else portraits.load_optional_reference(
            self.cfg.get('image_outfit_reference', ''),
        )
        if garment and not plan.outfit_note:
            outfit_strength = outfit_mode.OUTFIT_STRENGTH if costume else 1.0
            refs.append({'image': garment, 'type': 'outfit', 'strength': outfit_strength})
        req.references = refs
        return req

    def _remember(self, msg, plan, job: dict | None = None) -> None:
        """让她记得刚发过这张图（下一轮聊天里能接上）；写入原空间代次与群聊收件人，不进记忆提炼。"""
        scope = (job or {}).get('scope') or {}
        content = f'（给对方发了一张图：{plan.scene_cn or "她现在的样子"}）'
        store = self.r.store
        metadata = {'space_id': str(scope.get('space_id') or ''), 'space_generation': int(scope.get('generation') or 0),
                    'image': True}
        if msg.is_group:
            metadata['recipient_id'] = str(msg.sender_id)
        if scope.get('space_id') and callable(getattr(store, 'add_turn', None)):
            try:
                image_scope.save_delivery(store, scope, content, metadata)
            except Exception:  # noqa: BLE001 - 已送达，不退款；禁用无场景约束的补写
                logger.debug('写入图片记录失败', exc_info=True)
            return
        track = getattr(self.r, '_track_self_sent', None)
        if callable(track):
            try:
                track(msg.session, content, bool(msg.is_group), space_id=str(scope.get('space_id') or ''))
            except Exception:  # noqa: BLE001
                logger.debug('记录已发图片失败', exc_info=True)

    def _save_jpeg(self, png: bytes) -> Path:
        """PNG → JPEG（QQ 里发 JPEG 快得多），落到状态目录并顺手清掉一天前的旧图。"""
        from PIL import Image
        out_dir = get_state_dir() / 'imagegen_out'
        out_dir.mkdir(parents=True, exist_ok=True)
        im = Image.open(io.BytesIO(png)).convert('RGB')
        path = out_dir / f'geyi_{int(time.time())}_{secrets.token_hex(3)}.jpg'
        im.save(path, 'JPEG', quality=90, optimize=True)
        cutoff = time.time() - OUTPUT_KEEP_SECONDS
        for old in out_dir.glob('geyi_*.jpg'):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
        return path
