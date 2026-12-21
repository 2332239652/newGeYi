"""群聊中的短互动。只在收到请求时回复，不启动计时任务，不向模型传递题面。"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, replace
from functools import lru_cache, partial

from ..config import get_resource_path
from ..memory.spaces import snapshot_space
from ..presentation import marbles, sketch
from ..presentation.cards import Card, Entry, Section
from ..presentation.renderer import escape_message_text
from .command_registry import NOT_HANDLED, reply_body

logger = logging.getLogger('newGeYi.play')
LIFETIME = 120
MAX_ROOMS = 128


def _word(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    return re.sub(r'[\s\ufe0e\ufe0f]', '', text).strip('!。.?~、,，')


def _answer(text, names):
    word = _word(text)
    if not word:
        return False
    answers = {_word(name) for name in names}
    if word in answers:
        return True
    guess = re.sub(r'^(?:我猜|答案)?(?:这个是|这是|是)?[:：]?', '', word)
    return guess.removesuffix('吗').removesuffix('吧') in answers


@lru_cache(maxsize=1)
def _deck():
    return json.loads(get_resource_path('quick_draw.json').read_text(encoding='utf-8'))


@dataclass(frozen=True)
class Round:
    scope: dict
    until: float
    recent: tuple
    names: tuple
    clue: str
    pictures: tuple
    step: int = 0
    ended: bool = False


def _deal(scope, now, previous):
    deck = _deck()
    recent = previous.recent if previous else ()
    index = random.choice([i for i in range(len(deck)) if i not in recent])
    item = deck[index]
    pictures = tuple(random.sample(item['drawings'], 3))
    return Round(scope, now + LIFETIME, (*recent[-15:], index), tuple(item['names']), item['clue'], pictures)


def _question(game):
    count = len(game.names[0])
    clue = game.clue if game.step else ''
    text = f'猜个{count}字词，{game.clue}\n直接发答案，还可以发「提示」或「揭晓」。'
    if game.step:
        text = f'{game.clue}\n{count} 个字，开头是「{game.names[0][0]}」。发「揭晓」看答案。'
    return Card('我画你猜', text=text, picture=partial(sketch.question, game.pictures[game.step], count, clue))


def _result(game, winner=''):
    answer = game.names[0]
    intro = f'{escape_message_text(winner)} 最先猜中！' if winner else '揭晓啦！'
    return Card('猜画揭晓', text=f'{intro}是「{answer}」。发「再来一题」继续。',
                picture=partial(sketch.solution, game.pictures, answer, winner))


def _winner(msg):
    name = re.sub(r'[\s\x00-\x1f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+', ' ', msg.sender_name).strip()
    return '你' if not name or re.search(r'\d{5,}|[\[\]@]', name) else name[:12]


class Sketches:
    """每个完整会话一题，按需过期。收据回来之前只预留位置，绝不持锁画图或发送。"""

    def __init__(self):
        self.rooms = OrderedDict()
        self.waiting = set()
        self.lock = threading.Lock()
        self.clock = time.monotonic

    def _finish(self, key, game, accepted):
        with self.lock:
            self.waiting.discard(key)
            if accepted:
                self.rooms[key] = game
                self.rooms.move_to_end(key)
                if len(self.rooms) > MAX_ROOMS:
                    self.rooms.popitem(last=False)

    def attempt(self, router, msg):
        # 绝大多数消息走这里，没开局时不查库、不解析引用、不加载题库。
        if not self.rooms or msg.sender_is_bot or len(msg.text) > 64:
            return False
        key = msg.session.as_text()
        with self.lock:
            game = self.rooms.get(key)
        if not game or game.ended or self.clock() >= game.until:
            return False
        text = reply_body(msg) if msg.text.startswith('【引用消息】') else msg.text
        if not _answer(text, game.names):
            return False
        result = router._cmd_sketch(msg, 'win', game)
        if result is NOT_HANDLED:
            return False
        if result:
            router.send_card(msg, result)
        return True

    def move(self, key, scope, action, msg, expected=None):
        now = self.clock()
        with self.lock:
            game = self.rooms.get(key)
            if game and game.scope != scope:
                game = None
            if expected is not None and game is not expected:
                return NOT_HANDLED
            if action != 'start' and not game:
                return NOT_HANDLED
            if key in self.waiting:
                return None
            if action in ('start', 'next'):
                if game and not game.ended and now < game.until:
                    return '这题还没猜出来呢，发「提示」换个画法，或发「揭晓」看答案。'
                if action == 'next' and now >= game.until:
                    return NOT_HANDLED
                game = _deal(scope, now, game)
                card = _question(game)
            elif game.ended or now >= game.until:
                return NOT_HANDLED
            elif action == 'hint':
                if game.step >= 2:
                    return game.clue + ' 发「揭晓」看看答案吧。'
                game = replace(game, step=game.step + 1)
                card = _question(game)
            else:
                game = replace(game, ended=True, until=now + LIFETIME)
                card = _result(game, _winner(msg) if action == 'win' else '')
            self.waiting.add(key)
            card.on_delivery = partial(self._finish, key, game)
            return card


def _options(text, quoted):
    if len(text) > 100 or re.search(r'[\[\]【】<>@&]|https?:|[\x00-\x08\u202a-\u202e\u2066-\u2069]|\d{5}', text, re.I):
        return []
    text = text.strip().rstrip('呢吗?？!！。 ')
    if quoted:
        if not re.search(r'还是|或者|[、,，/|\n]', text):
            return []
        text = re.sub(r'^(?:今天|明天|今晚|中午|晚上|早上|咱们|我们)*(?:吃|喝|去|玩|选|看)', '', text)
    parts = re.split(r'\s*(?:还是|或者|[、,，/|\n])\s*', text)
    if len(parts) == 1:
        parts = text.split()
    choices = [s.strip() for s in parts]
    if not 2 <= len(choices) <= 5 or not all(0 < len(s) <= 8 for s in choices):
        return []
    return choices if len({_word(s) for s in choices}) == len(choices) and all(map(_word, choices)) else []


class PlayCommands:
    def _card_play_menu(self, msg, topic):
        if not self._play_allowed(msg):
            return NOT_HANDLED
        commands = self.registry.commands
        menu = next(c for c in commands if c.handler == '_card_play_menu' and c.bind == (topic,))
        entries = []
        for cmd in commands:
            if cmd.id == topic or cmd.id.startswith(topic + '.'):
                entries.append(Entry(title=cmd.display(), body=cmd.summary))
                if cmd.accepts_reply:
                    entries.append(Entry(title='回复群消息，发「' + cmd.names[0] + '」', body=cmd.detail))
        title = menu.names[0]
        card = Card(title, menu.summary, [Section(entries=entries), Section(lines=menu.detail.splitlines())],
                    footer=f'发「{title} 文字」看文字版    ·    发「歌伊菜单」回到总菜单')
        card.text = card.to_text()
        return card

    def _play_allowed(self, msg):
        if msg.sender_is_bot:
            return False
        if not msg.is_group and not self.r.config.get('private_enabled', False):
            return False
        return not self.r.is_resting(msg.session.as_text())

    def _cmd_sketch(self, msg, action, expected=None):
        if not self._play_allowed(msg):
            return NOT_HANDLED
        key = msg.session.as_text()
        try:
            return self.sketches.move(key, snapshot_space(self.r.store, key), action, msg, expected)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            logger.warning('本地猜画题库不可用')
            return '画本没翻开，等我一会儿再试试吧。'

    def _cmd_pick(self, msg, arg):
        if not self._play_allowed(msg):
            return NOT_HANDLED
        quoted = not arg and msg.text.startswith('【引用消息】')
        if not arg and not quoted:
            return self._card_play_menu(msg, 'play.pick')
        if quoted:
            frozen = self.r._freeze_message_space(msg)
            quotes = self.r.images._quotes.resolve(frozen, lambda raw: ())
            if not quotes or not quotes[0] or not self.r._message_space_current(frozen):
                return '没找到原消息。直接发「帮我选 火锅 烤肉」也行。'
            arg = quotes[0].text
        choices = _options(arg, quoted)
        if not choices:
            return '给我 2 到 5 个不同的选项，每项最多 8 个字。比如「帮我选 火锅 烤肉 寿司」。'
        winner, route = marbles.race(len(choices))
        text = '我选「' + escape_message_text(choices[winner]) + '」！'
        if not route:
            return text
        return Card('弹珠帮我选', text=text, picture=partial(marbles.movie, choices, winner, route))
