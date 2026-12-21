"""Offline tests for the QQ picker and scoped routing."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from newGeYi.models import ModelRequest
from newGeYi.providers.llm_gateway import RoutingLLMGateway
from newGeYi.routing.commands import CommandRouter
from newGeYi.runtime.sponsor_models import with_preference
from newGeYi.storage.database import SQLiteStore
from newGeYi.tests.test_gateway_route_isolation import FakeStore, provider
from newGeYi.tests.test_image_service import UID, make_service, say


class PersonalModelsTest(unittest.TestCase):
    def test_qq_command_permission_and_reopen(self):
        _, rt, _ = make_service(sync=False)
        rt.config['sponsor_tier1_ids'] = [UID]
        rt.gateway = RoutingLLMGateway(FakeStore(), {'providers': [
            provider('default', ['chat'], 1), provider('second', ['chat'], 2)]})
        router = CommandRouter(rt)
        req = ModelRequest([], '')
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'picker.sqlite')
            rt.store = SQLiteStore(path)
            try:
                self.assertTrue(router.try_handle(say('歌伊模型 2', group=True)))
                self.assertIn('model-second', rt.replies[-1])
            finally:
                rt.store.close()
            rt.store = SQLiteStore(path)
            try:
                msg = say('hi')
                self.assertEqual('second', with_preference(rt, msg, req, 'passive').preferred_provider)
                self.assertIs(req, with_preference(rt, msg, req, 'active'))
                self.assertTrue(router.try_handle(say('歌伊模型 1', uid='1000000100')))
                self.assertIn('只有有效赞助者', rt.replies[-1])
                rt.config['sponsor_expiry'] = {UID: '2000-01-01'}
                self.assertIs(req, with_preference(rt, msg, req, 'passive'))
                rt.config['sponsor_expiry'] = {}
                self.assertTrue(router.try_handle(say('歌伊模型 默认')))
                self.assertIs(req, with_preference(rt, msg, req, 'passive'))
            finally:
                rt.store.close()
