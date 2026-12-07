"""Offline regression checks for the PyMax 2.5 migration; no MAX credentials needed."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pymax
from pymax import Photo
from pymax.api.uploads.service import UploadService
from pymax.dispatch.enums import EventType
from pymax.dispatch.mapping import EventMapper, EventResolver
from pymax.protocol import Command, InboundFrame, Opcode
from pymax.session.store import SessionStore
from pymax.types.domain.attachments.contact import ContactAttachment
from pymax.types.domain.attachments.video import VideoAttachment, VideoRequest
from pymax.types.domain.login import LoginResponse
from pymax.types.domain.message import Message, ReplyLink
from pymax.versions.catalog import VersionCatalog

from mautrix_max.max_client import MaxClientWrapper, _load_or_create_device_profile
from mautrix_max.version_check import check_versions


def message_payload(**extra):
    return {"id": 12, "chatId": 34, "time": 1, "type": "MESSAGE", **extra}


class ModelChecks(unittest.TestCase):
    def test_upstream_version(self):
        self.assertEqual(pymax.__version__, "2.5.0")

    def test_login_with_contact_without_id(self):
        for contact_id in ("absent", None, 123):
            contact = {"_type": "CONTACT", "firstName": "Test", "name": "Test Contact"}
            if contact_id != "absent":
                contact["contactId"] = contact_id
            response = LoginResponse.model_validate({"chats": [{
                "id": 34, "type": "DIALOG", "status": "ACTIVE", "owner": 1,
                "lastMessage": message_payload(attaches=[contact]),
            }]})
            attachment = response.chats[0].last_message.attaches[0]
            self.assertIsInstance(attachment, ContactAttachment)
            self.assertEqual(attachment.contact_id, 123 if contact_id == 123 else None)

    def test_legacy_reply_and_forward_references_survive(self):
        for link_type in ("REPLY", "FORWARD"):
            link = {"type": link_type, "messageId": 99, "chatId": 34}
            message = Message.model_validate(message_payload(link=link))
            self.assertEqual(message.link, link)

    def test_modern_reply_keeps_typed_model(self):
        message = Message.model_validate(message_payload(link={
            "type": "REPLY", "chatId": 34, "message": message_payload(id=99),
        }))
        self.assertIsInstance(message.link, ReplyLink)
        self.assertEqual(message.link.message.id, 99)

    def test_video_without_preview(self):
        video = VideoAttachment.model_validate({
            "_type": "VIDEO", "height": 720, "width": 1280, "videoId": 1,
            "thumbnail": "https://example.test/thumb", "token": "test", "videoType": 0,
        })
        self.assertIsNone(video.preview_data)

    def test_video_keeps_mp4_priority_and_dynamic_cdn_fallback(self):
        cases = [
            ({"MP4_360": "https://example.test/360.mp4", "MP4_720": "https://example.test/720.mp4",
              "/dash/manifest.mpd": ["cdn.example.test"]}, "https://example.test/720.mp4"),
            ({"FAILOVER_HOSTS": ["backup.example.test"],
              "/dash/manifest.mpd?token=test": ["cdn.example.test"]},
             "https://cdn.example.test/dash/manifest.mpd?token=test"),
            ({"url": "/dash/manifest.mpd", "FAILOVER_HOSTS": ["cdn.example.test"]},
             "https://cdn.example.test/dash/manifest.mpd"),
            ({"dynamicUrl": "https://example.test/legacy.mp4"}, "https://example.test/legacy.mp4"),
            ({"EXTERNAL": True}, None),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(VideoRequest.model_validate(payload).url, expected)

    def test_reaction_push_commands_and_numeric_ids(self):
        for command in (Command.REQUEST, Command.EVENT):
            for opcode in (Opcode.NOTIF_MSG_REACTIONS_CHANGED, Opcode.NOTIF_MSG_YOU_REACTED):
                frame = InboundFrame(cmd=command, opcode=opcode, seq=0, payload={
                    "chatId": 34, "messageId": "123", "reactionInfo": {
                        "totalCount": 1, "yourReaction": "test",
                        "counters": [{"reaction": "test", "count": 1}],
                    },
                })
                event_type = EventResolver().resolve(frame)
                self.assertEqual(event_type, EventType.REACTION_UPDATE)
                event = EventMapper(SimpleNamespace()).map(event_type, frame)
                self.assertEqual(event.message_id, 123)
                self.assertEqual(event.total_count, 1)
                self.assertEqual(event.your_reaction, "test")


class LifecycleChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.wrapper = MaxClientWrapper("+70000000000", str(self.path), AsyncMock())
        self.addAsyncCleanup(self.wrapper.stop)

    async def test_not_ready_before_runtime_exists(self):
        self.assertFalse(self.wrapper.is_ready)
        self.wrapper._session_diagnostics()

    async def test_profile_and_fingerprint_versions_match(self):
        config = await self.wrapper.client._prepare_config()
        catalog = VersionCatalog()
        version = catalog.recommended()
        self.assertEqual(config.app_version, version)
        self.assertEqual(config.device.user_agent.app_version, version)
        self.assertEqual(config.device.user_agent.build_number, catalog.resolve(version).build_number)
        self.assertFalse(self.wrapper.client.extra_config.relogin)

    async def test_disconnect_clears_readiness(self):
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = SimpleNamespace(connection=SimpleNamespace(is_open=True))
        await self.wrapper._handle_start(self.wrapper.client)
        self.assertTrue(self.wrapper.is_ready)
        await self.wrapper._handle_disconnect(ConnectionError("test"), True, 1.0)
        self.assertFalse(self.wrapper.is_ready)

    async def test_stop_cancels_and_joins_client_task(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def run():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        self.wrapper.client.start = run
        await self.wrapper.start(reason="offline-test")
        await asyncio.wait_for(started.wait(), 2)
        await self.wrapper.stop()
        self.assertTrue(closed.is_set())
        self.assertFalse(self.wrapper.is_ready)

    async def test_old_profile_and_database_keep_device_identity(self):
        profile_path = self.path / "device-profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["device_id"] = "old-profile-device"
        profile["mt_instance_id"] = "old-profile-instance"
        profile["user_agent"]["app_version"] = "26.25.0"
        profile["user_agent"]["build_number"] = 6790
        old_device_name = profile["user_agent"]["device_name"]
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        with closing(sqlite3.connect(self.path / "session.db")) as connection:
            connection.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, device_id TEXT, phone TEXT, mt_instance_id TEXT)")
            connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                               ("test-token", "saved-device", "+70000000000", "saved-instance"))
            connection.commit()
        user_agent, device_id, mt_instance_id, _, created, upgraded = _load_or_create_device_profile(
            "+70000000000", str(self.path))
        self.assertFalse(created)
        self.assertTrue(upgraded)
        self.assertEqual((device_id, mt_instance_id), ("saved-device", "saved-instance"))
        self.assertEqual(user_agent.device_name, old_device_name)
        store = SessionStore(str(self.path))
        try:
            session = await store.load_session()
            self.assertEqual(session.token, "test-token")
            self.assertEqual(session.device_id, "saved-device")
            self.assertEqual(session.mt_instance_id, "saved-instance")
        finally:
            await store.close()

    async def test_numeric_outbound_reaction_ids(self):
        self.wrapper._ready.set()
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = SimpleNamespace(connection=SimpleNamespace(is_open=True))
        self.wrapper.client.add_reaction = AsyncMock()
        self.wrapper.client.get_reactions = AsyncMock()
        await self.wrapper.add_reaction(34, "123", "test")
        self.wrapper.client.add_reaction.assert_awaited_once_with(chat_id=34, message_id=123, reaction="test")
        await self.wrapper.get_reactions(34, ["123"])
        self.wrapper.client.get_reactions.assert_awaited_once_with(chat_id=34, message_ids=[123])

    async def test_version_report_uses_runtime_catalog(self):
        with patch("mautrix_max.version_check._fetch_json", new=AsyncMock(return_value=(404, None))):
            status = await check_versions()
        self.assertEqual(status.pymax_compat, "2.5.0")
        self.assertEqual(status.max_app_version, VersionCatalog.recommended())
        self.assertEqual(status.max_build, VersionCatalog().resolve(status.max_app_version).build_number)


class UploadChecks(unittest.IsolatedAsyncioTestCase):
    async def test_photo_urls_photos_photoids_and_without_id(self):
        for query in ("?photos=one", "?photoIds=one", ""):
            frame = InboundFrame(cmd=Command.RESPONSE, opcode=Opcode.PHOTO_UPLOAD, seq=1,
                                 payload={"url": "https://upload.example.test/file" + query})
            app = SimpleNamespace(
                config=SimpleNamespace(proxy=None), invoke=AsyncMock(return_value=frame),
                dispatcher=SimpleNamespace(on_internal=lambda *_: lambda handler: handler),
            )
            response = AsyncMock()
            response.status = 200
            response.json.return_value = {"photos": {"one": {"token": "test-photo-token"}}}
            response.__aenter__.return_value = response
            http = AsyncMock()
            http.__aenter__.return_value = http
            http.post = lambda **_: response
            with patch("pymax.api.uploads.service.aiohttp.ClientSession", return_value=http):
                result = await UploadService(app).upload_photo(Photo(raw=b"test-photo", name="test.jpg"))
            self.assertEqual(result.photo_token, "test-photo-token")


if __name__ == "__main__":
    unittest.main(verbosity=2)
