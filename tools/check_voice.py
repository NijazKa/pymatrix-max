"""Offline regressions for native MAX/Matrix voice messages."""
from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.platform == "win32":
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.types import (
    AudioInfo,
    EventType,
    MediaMessageEventContent,
    MessageType,
)
from mautrix.types.event.message import MessageEvent
from mautrix.util.async_db import Database
from mautrix.util.logging import TraceLogger
from pymax import File, Voice
from pymax.types.domain.attachments.audio import AudioAttachment
from pymax.types.domain.message import Message

from mautrix_max import db
from mautrix_max.max_client import DownloadedMaxMedia, MaxClientWrapper
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet
from mautrix_max.voice import (
    MATRIX_VOICE_BODY,
    add_matrix_voice_metadata,
    is_matrix_voice,
    matrix_voice_duration_ms,
    matrix_waveform_from_max,
    ogg_opus_duration_ms,
)

FIXTURE = Path(__file__).resolve().parent / "voice_fixtures/voice.ogg"
OGG_BYTES = FIXTURE.read_bytes()
WAVEFORM = [0, 64, 128, 256, 512, 768, 1024] + [128] * 33


def matrix_event(**content_overrides):
    content = {
        "msgtype": "m.audio",
        "body": "Voice message.ogg",
        "filename": "voice.ogg",
        "url": "mxc://test/voice",
        "info": {"mimetype": "audio/ogg", "size": len(OGG_BYTES), "duration": 450},
        "org.matrix.msc1767.audio": {
            "duration": 450,
            "waveform": [0, 64, 128, 256, 512, 768, 1024],
        },
        "org.matrix.msc3245.voice": {},
    }
    content.update(content_overrides)
    return MessageEvent.deserialize({
        "type": "m.room.message",
        "event_id": "$incoming_voice",
        "sender": "@alice:test",
        "origin_server_ts": 1,
        "room_id": "!room:test",
        "content": content,
    }).content


class VoiceFormatChecks(unittest.TestCase):
    def test_real_ogg_opus_fixture_duration(self):
        self.assertEqual(OGG_BYTES[:4], b"OggS")
        self.assertIn(b"OpusHead", OGG_BYTES)
        self.assertEqual(ogg_opus_duration_ms(OGG_BYTES), 450)

    def test_non_ogg_truncated_and_non_opus_are_rejected(self):
        self.assertIsNone(ogg_opus_duration_ms(b"not an ogg voice"))
        self.assertIsNone(ogg_opus_duration_ms(OGG_BYTES[:50]))
        self.assertIsNone(ogg_opus_duration_ms(b""))
        not_opus = OGG_BYTES.replace(b"OpusHead", b"OtherHd!", 1)
        self.assertIsNone(ogg_opus_duration_ms(not_opus))

    def test_element_voice_flags_detection_and_metadata_duration(self):
        content = matrix_event()
        self.assertTrue(is_matrix_voice(content))
        self.assertEqual(matrix_voice_duration_ms(content), 450)
        self.assertEqual(content.unrecognized_["org.matrix.msc3245.voice"], {})
        self.assertEqual(
            content.unrecognized_["org.matrix.msc1767.audio"]["waveform"],
            [0, 64, 128, 256, 512, 768, 1024],
        )

        for key in ("org.matrix.msc2516.voice", "m.voice"):
            marker_event = matrix_event(**{
                "org.matrix.msc3245.voice": None,
                key: {},
            })
            self.assertTrue(is_matrix_voice(marker_event), key)

        plain_audio = matrix_event(**{
            "org.matrix.msc3245.voice": None,
            "org.matrix.msc1767.audio": None,
        })
        self.assertFalse(is_matrix_voice(plain_audio))
        self.assertFalse(is_matrix_voice(matrix_event(msgtype="m.text")))

    def test_duration_falls_back_to_msc1767_and_rejects_invalid_values(self):
        no_info_duration = matrix_event(info={"mimetype": "audio/ogg"},)
        self.assertEqual(matrix_voice_duration_ms(no_info_duration), 450)
        no_duration = matrix_event(
            info={"mimetype": "audio/ogg", "duration": 0},
            **{"org.matrix.msc1767.audio": {"duration": "bad"}},
        )
        self.assertIsNone(matrix_voice_duration_ms(no_duration))
        self.assertIsNone(matrix_voice_duration_ms(matrix_event(
            info={"duration": True},
            **{"org.matrix.msc1767.audio": {"duration": True}},
        )))
        self.assertIsNone(matrix_voice_duration_ms(matrix_event(
            info={"duration": -1},
            **{"org.matrix.msc1767.audio": {"duration": -1}},
        )))

    def test_add_native_metadata_to_plain_audio_content(self):
        content = MediaMessageEventContent(
            msgtype=MessageType.AUDIO,
            body="max_voice.ogg",
            filename="voice.ogg",
            url="mxc://test/voice",
            info=AudioInfo(mimetype="audio/ogg", size=len(OGG_BYTES), duration=450),
        )
        self.assertFalse(is_matrix_voice(content))
        add_matrix_voice_metadata(content, duration_ms=450, waveform=WAVEFORM)
        serialized = content.serialize()
        self.assertEqual(content.body, MATRIX_VOICE_BODY)
        self.assertEqual(serialized["org.matrix.msc3245.voice"], {})
        self.assertEqual(
            serialized["org.matrix.msc1767.audio"],
            {"duration": 450, "waveform": WAVEFORM},
        )
        self.assertEqual(serialized["msgtype"], "m.audio")
        self.assertEqual(serialized["info"]["duration"], 450)
        self.assertTrue(is_matrix_voice(content))

    def test_waveform_decoding_and_sanitizing(self):
        raw = bytes(range(80))
        expected = [round(value * 1024 / 255) for value in raw]
        self.assertEqual(matrix_waveform_from_max(raw), expected)
        self.assertEqual(
            matrix_waveform_from_max(base64.b64encode(raw).decode("ascii")), expected
        )
        self.assertEqual(matrix_waveform_from_max(raw.hex()), expected)
        self.assertEqual(matrix_waveform_from_max(list(raw)), expected)
        self.assertEqual(matrix_waveform_from_max(",".join(map(str, raw))), expected)
        self.assertEqual(matrix_waveform_from_max(None), [0] * 80)
        self.assertEqual(matrix_waveform_from_max(b"\x00" * 80), [0] * 80)

        short = matrix_waveform_from_max([0, 1, 2, 3, 4, 5])
        self.assertGreaterEqual(len(short), 30)
        self.assertLessEqual(len(short), 120)
        long = matrix_waveform_from_max(list(range(500)))
        self.assertGreaterEqual(len(long), 30)
        self.assertLessEqual(len(long), 120)
        self.assertTrue(all(0 <= value <= 1024 for value in long))
        oversized = matrix_waveform_from_max([0, 2048, 4096])
        self.assertEqual(max(oversized), 1024)
        self.assertTrue(all(value >= 0 for value in oversized))


class VoiceWrapperChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.wrapper = MaxClientWrapper("+70000000000", self.directory.name, AsyncMock())
        self.addAsyncCleanup(self.wrapper.stop)
        self.wrapper._ready.set()
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = NS(connection=NS(is_open=True))
        self.wrapper.client.send_message = AsyncMock(
            return_value=NS(id=555, time=1500, sender=1)
        )

    async def test_matrix_voice_uses_pymax_voice_and_detected_duration(self):
        with self.assertLogs("mau.max.client", level="INFO") as logs:
            await self.wrapper.send_media(
                34, OGG_BYTES, "Voice message.ogg", "voice", reply_to=99
            )
        kwargs = self.wrapper.client.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 34)
        self.assertEqual(kwargs["text"], "")
        self.assertEqual(kwargs["reply_to"], 99)
        attachment = kwargs["attachments"][0]
        self.assertIsInstance(attachment, Voice)
        self.assertEqual(attachment.name, "Voice message.ogg")
        self.assertEqual(attachment.duration, 450)
        self.assertEqual(await attachment.read(), OGG_BYTES)
        self.assertTrue(any("Matrix voice -> MAX native" in line for line in logs.output))

    async def test_matrix_voice_uses_supplied_duration(self):
        await self.wrapper.send_media(
            34, OGG_BYTES, "Voice message", "voice", duration_ms=1234
        )
        attachment = self.wrapper.client.send_message.await_args.kwargs["attachments"][0]
        self.assertIsInstance(attachment, Voice)
        self.assertEqual(attachment.name, "Voice message.ogg")
        self.assertEqual(attachment.duration, 1234)

    async def test_non_opus_voice_falls_back_to_file_without_data_loss(self):
        data = b"not an ogg voice"
        with self.assertLogs("mau.max.client", level="WARNING") as logs:
            await self.wrapper.send_media(34, data, "Voice message.ogg", "voice")
        attachment = self.wrapper.client.send_message.await_args.kwargs["attachments"][0]
        self.assertIsInstance(attachment, File)
        self.assertNotIsInstance(attachment, Voice)
        self.assertEqual(await attachment.read(), data)
        self.assertTrue(any("cannot be sent as a native MAX voice" in line for line in logs.output))

    async def test_plain_ogg_audio_is_not_turned_into_voice(self):
        await self.wrapper.send_media(34, OGG_BYTES, "recording.ogg", "audio")
        attachment = self.wrapper.client.send_message.await_args.kwargs["attachments"][0]
        self.assertIsInstance(attachment, File)
        self.assertNotIsInstance(attachment, Voice)

    async def test_incoming_max_voice_download_has_native_metadata(self):
        raw_wave = bytes(range(80))
        attachment = AudioAttachment.model_validate({
            "_type": "AUDIO",
            "audioId": 777,
            "duration": 450,
            "wave": base64.b64encode(raw_wave).decode("ascii"),
            "url": "https://example.test/voice.ogg",
        })
        message = Message.model_validate({
            "id": 101,
            "chatId": 42,
            "sender": 99,
            "time": 1000,
            "type": "MESSAGE",
            "text": "",
            "attaches": [{
                "_type": "AUDIO",
                "audioId": 777,
                "duration": 450,
                "wave": base64.b64encode(raw_wave).decode("ascii"),
                "url": "https://example.test/voice.ogg",
            }],
        })
        self.assertIsInstance(message.attaches[0], AudioAttachment)
        self.wrapper._download_url = AsyncMock(
            return_value=(OGG_BYTES, "Voice message.ogg", "application/ogg")
        )
        media = await self.wrapper.download_attachment(
            message, attachment, max_size=100000
        )
        self.assertEqual(media.data, OGG_BYTES)
        self.assertEqual(media.filename, "Voice message.ogg")
        self.assertEqual(media.kind, "audio")
        self.assertTrue(media.is_voice)
        self.assertEqual(media.duration_ms, 450)
        self.assertEqual(
            media.waveform, [round(value * 1024 / 255) for value in raw_wave]
        )

    async def test_incoming_max_voice_missing_duration_uses_ogg_parser(self):
        attachment = AudioAttachment.model_validate({
            "_type": "AUDIO",
            "audioId": 778,
            "url": "https://example.test/voice.ogg",
        })
        message = Message.model_validate({
            "id": 102,
            "chatId": 42,
            "sender": 99,
            "time": 1000,
            "type": "MESSAGE",
            "attaches": [{
                "_type": "AUDIO",
                "audioId": 778,
                "url": "https://example.test/voice.ogg",
            }],
        })
        self.wrapper._download_url = AsyncMock(
            return_value=(OGG_BYTES, "Voice message.ogg", "audio/ogg")
        )
        media = await self.wrapper.download_attachment(
            message, attachment, max_size=100000
        )
        self.assertEqual(media.duration_ms, 450)
        self.assertEqual(len(media.waveform), 80)
        self.assertTrue(all(value == 0 for value in media.waveform))


class PortalVoiceChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal._receipt_locks.clear()
        Portal._reaction_locks.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.voice.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "42", "@alice:test", "!room:test", "Bob", True, "99",
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.portal._owner_admin_checked = True  # DM permission tests live in check_dm_admins.py.
        self.bot = self.intent("@maxbot:test")
        self.peer = self.puppet("99", "Bob")
        self.own = self.puppet("1", "Alice")
        self.puppets = {"99": self.peer, "1": self.own}
        self.puppet_patch = patch.object(
            Puppet,
            "get_by_max_id",
            AsyncMock(side_effect=lambda uid, **kwargs: self.puppets.get(str(uid))),
        )
        self.puppet_patch.start()
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": True})
        self.portal._send_message = AsyncMock(side_effect=["$voice_in", "$after"])
        self.portal._matrix_download_intent = AsyncMock(return_value=self.peer.intent)
        self.client = NS(
            get_me=AsyncMock(return_value=NS(contact=NS(id=1))),
            get_message=AsyncMock(return_value=None),
            read_message=AsyncMock(),
            is_ready=True,
            get_user_info=AsyncMock(return_value=NS(name="Bob profile")),
            download_avatar=AsyncMock(),
            download_attachment=AsyncMock(),
            send_message=AsyncMock(),
            send_media=AsyncMock(return_value=NS(id=555, time=1500, sender=1)),
        )
        self.user = NS(
            mxid="@alice:test",
            max_client=self.client,
            is_whitelisted=True,
            is_logged_in=AsyncMock(return_value=True),
        )

    async def asyncTearDown(self):
        self.puppet_patch.stop()
        await self.database.stop()

    def intent(self, mxid):
        return NS(
            mxid=mxid,
            mark_read=AsyncMock(),
            ensure_joined=AsyncMock(),
            upload_media=AsyncMock(return_value="mxc://test/voice"),
            download_media=AsyncMock(return_value=OGG_BYTES),
            get_event_context=AsyncMock(return_value=NS(events_before=[])),
            set_room_name=AsyncMock(),
        )

    def puppet(self, uid, name):
        return NS(
            max_user_id=uid,
            name=name,
            phone=None,
            avatar_url=None,
            intent=self.intent(f"@max_{uid}:test"),
            update_info=AsyncMock(return_value=set()),
        )

    async def test_matrix_voice_in_dm_is_sent_as_pymax_voice(self):
        await self.portal.handle_matrix_message(
            self.user, matrix_event(), "$voice_outgoing"
        )
        self.client.send_media.assert_awaited_once()
        kwargs = self.client.send_media.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 42)
        self.assertEqual(kwargs["data"], OGG_BYTES)
        self.assertEqual(kwargs["filename"], "voice.ogg")
        self.assertEqual(kwargs["kind"], "voice")
        self.assertEqual(kwargs["caption"], "")
        self.assertEqual(kwargs["duration_ms"], 450)
        self.assertIsNone(kwargs["reply_to"])
        self.client.send_message.assert_not_awaited()
        mapped = await db.Message.get_by_mx_event("!room:test", "$voice_outgoing")
        self.assertEqual(mapped.max_message_id, "555")

    async def test_plain_matrix_audio_keeps_file_behavior(self):
        content = matrix_event(**{
            "org.matrix.msc3245.voice": None,
            "org.matrix.msc1767.audio": None,
            "body": "recording.ogg",
            "filename": "recording.ogg",
        })
        await self.portal.handle_matrix_message(self.user, content, "$audio")
        kwargs = self.client.send_media.await_args.kwargs
        self.assertEqual(kwargs["kind"], "audio")
        self.assertIsNone(kwargs["duration_ms"])
        self.assertEqual(kwargs["caption"], "")

    async def test_incoming_dm_voice_has_element_native_voice_fields(self):
        self.client.download_attachment.return_value = DownloadedMaxMedia(
            data=OGG_BYTES,
            filename="Voice message.ogg",
            mime_type="audio/ogg",
            kind="audio",
            duration_ms=450,
            is_voice=True,
            waveform=WAVEFORM,
        )
        message = Message.model_validate({
            "id": 101,
            "chatId": 42,
            "sender": 99,
            "time": 1000,
            "type": "MESSAGE",
            "text": "",
            "attaches": [{
                "_type": "AUDIO",
                "audioId": 777,
                "duration": 450,
                "url": "https://example.test/voice.ogg",
            }],
        })
        chat = NS(is_dialog=True, participants={1: 0, 99: 0})
        await self.portal.handle_max_message(self.user, message, chat_info=chat)
        self.peer.intent.ensure_joined.assert_not_awaited()
        self.portal._send_message.assert_awaited_once()
        intent, content, event_type = self.portal._send_message.await_args.args
        self.assertIs(intent, self.peer.intent)
        self.assertEqual(event_type, EventType.ROOM_MESSAGE)
        self.assertIsInstance(content, MediaMessageEventContent)
        self.assertEqual(content.msgtype, MessageType.AUDIO)
        self.assertEqual(content.body, MATRIX_VOICE_BODY)
        self.assertEqual(content.filename, "Voice message.ogg")
        self.assertEqual(content.info.duration, 450)
        serialized = content.serialize()
        self.assertEqual(serialized["org.matrix.msc3245.voice"], {})
        self.assertEqual(
            serialized["org.matrix.msc1767.audio"],
            {"duration": 450, "waveform": WAVEFORM},
        )
        self.assertEqual(serialized["url"], "mxc://test/voice")
        mapped = await db.Message.get_by_mx_event("!room:test", "$voice_in")
        self.assertEqual(mapped.max_message_id, "101")


if __name__ == "__main__":
    unittest.main(verbosity=2)
