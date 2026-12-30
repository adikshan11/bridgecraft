# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Adithya Shankaran

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from mcp import Client
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image
from pypdf import PdfReader, PdfWriter
from starlette.testclient import TestClient as AsgiTestClient

import media_engine as engine
import studio_mcp
from media_storage import LocalStorage, StorageError, object_key, user_id_for
from studio_mcp import studio

HAS_FFMPEG = shutil.which("ffmpeg") is not None


def make_pdf(path: Path, pages: int = 3):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with path.open("wb") as handle:
        writer.write(handle)


class VersionedBucket:
    """An S3 client for a bucket that keeps versions. A delete without a version id only
    adds a delete marker, as Backblaze B2 does."""

    def __init__(self, keys):
        self.store = {key: [{"id": "v1", "marker": False}] for key in keys}
        self.calls = []
        self.count = 1

    def put(self, key):
        self.count += 1
        self.store.setdefault(key, []).insert(0, {"id": f"v{self.count}", "marker": False})

    def entries(self):
        """Every stored version as (key, version id, is latest)."""
        return [
            (key, entry["id"], index == 0)
            for key, entries in self.store.items()
            for index, entry in enumerate(entries)
        ]

    def get_paginator(self, name):
        return _Pages(self, name)

    def delete_object(self, Bucket, Key, VersionId=None):
        self.calls.append((Key, VersionId))
        entries = self.store.get(Key, [])
        if VersionId is None:
            self.count += 1
            entries.insert(0, {"id": f"v{self.count}", "marker": True})
        else:
            entries[:] = [entry for entry in entries if entry["id"] != VersionId]
        if not entries:
            self.store.pop(Key, None)


class _Pages:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def paginate(self, Bucket, Prefix=""):
        store = self.bucket.store
        if self.name == "list_objects_v2":
            return [{"Contents": [
                {"Key": key} for key, entries in store.items()
                if key.startswith(Prefix) and not entries[0]["marker"]
            ]}]
        page = {"Versions": [], "DeleteMarkers": []}
        for key, entries in store.items():
            if key.startswith(Prefix):
                for index, entry in enumerate(entries):
                    row = {"Key": key, "VersionId": entry["id"], "IsLatest": index == 0, "Size": 1}
                    page["DeleteMarkers" if entry["marker"] else "Versions"].append(row)
        return [page]


class StudioTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = LocalStorage(self.tmp / "store")
        studio_mcp.storage.cache_clear()
        self.patches = [
            patch("studio_mcp.storage", return_value=self.store),
            patch.dict(os.environ, {"STUDIO_DEV_USER": "alice"}),
        ]
        for p in self.patches:
            p.start()
        self.user = user_id_for("local-dev", "alice")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp)

    def add(self, path: Path, user=None) -> str:
        media_id = f"{'a' * 31}{len(self.store.list(user or self.user))}.{path.suffix[1:]}"
        self.store.put_file(user or self.user, media_id, path)
        return media_id

    async def call(self, name, **arguments):
        async with Client(studio) as client:
            result = await client.call_tool(name, arguments)
        if result.is_error:
            raise ToolError(result.content[0].text)
        return result.structured_content


class IdentityAndIsolationTests(StudioTestCase):
    async def test_requires_sign_in(self):
        with patch.dict(os.environ, {"STUDIO_DEV_USER": ""}):
            with self.assertRaisesRegex(ToolError, "Sign in"):
                await self.call("list_media")

    async def test_oauth_subject_scopes_storage(self):
        token = AccessToken(token="t", client_id="c", scopes=[], subject="user-1", claims={"iss": "https://idp"})
        with patch("studio_mcp.get_access_token", return_value=token):
            self.assertEqual(studio_mcp.current_user(), user_id_for("https://idp", "user-1"))

    async def test_cannot_read_another_users_media(self):
        image = self.tmp / "x.png"
        Image.new("RGB", (10, 10)).save(image)
        bob = user_id_for("local-dev", "bob")
        media_id = self.add(image, user=bob)
        with self.assertRaisesRegex(ToolError, "not found"):
            await self.call("inspect_media", media_id=media_id)

    def test_media_ids_cannot_traverse_paths(self):
        for bad in ("../x.png", "a/b.png", "x" * 32 + ".exe", ""):
            with self.assertRaises(StorageError):
                object_key(self.user, bad)

    def test_storage_config_supports_backblaze_and_r2(self):
        from media_storage import S3Storage, storage_from_env

        b2 = {"S3_ENDPOINT_URL": "https://s3.us-west-004.backblazeb2.com", "S3_ACCESS_KEY_ID": "k",
              "S3_SECRET_ACCESS_KEY": "s", "S3_BUCKET": "b"}
        with patch.dict(os.environ, b2, clear=True):
            store = storage_from_env()
            self.assertIsInstance(store, S3Storage)
            self.assertEqual(store.client.meta.region_name, "us-west-004")
            self.assertIn("backblazeb2.com", store.client.meta.endpoint_url)
        r2 = {"R2_ACCOUNT_ID": "acct", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s", "R2_BUCKET": "b"}
        with patch.dict(os.environ, r2, clear=True):
            self.assertEqual(storage_from_env().client.meta.endpoint_url, "https://acct.r2.cloudflarestorage.com")
        with patch.dict(os.environ, {"RENDER": "true"}, clear=True):
            with self.assertRaises(StorageError):
                storage_from_env()

    def test_url_import_blocks_private_networks(self):
        for url in ("http://example.com/a.png", "https://127.0.0.1/a.png", "https://169.254.169.254/x.png"):
            with self.assertRaises(engine.MediaError):
                engine.fetch_url(url, self.tmp / "out.png", 1000)

    async def test_signed_out_http_requests_get_oauth_challenge(self):
        """Verify the full Studio endpoint advertises its OAuth resource."""
        from mcp.shared.auth_utils import check_resource_allowed

        with patch.dict(
            os.environ,
            {
                "OAUTH_ISSUER": "https://idp.example/",
                "PUBLIC_BASE_URL": "https://bridgecraft.onrender.com",
            },
            clear=False,
        ):
            verifier, auth_settings = studio_mcp._auth_config()
        server = studio_mcp.MCPServer(
            "t",
            token_verifier=verifier,
            auth=auth_settings,
        )
        app = server.streamable_http_app(streamable_http_path="/studio")
        with AsgiTestClient(app) as client:
            response = client.post("/studio", json={}, headers={"Host": "localhost"})
            self.assertEqual(response.status_code, 401)
            self.assertIn(
                'resource_metadata="https://bridgecraft.onrender.com/.well-known/oauth-protected-resource/studio"',
                response.headers["www-authenticate"],
            )
            meta_response = client.get("/.well-known/oauth-protected-resource/studio")
            self.assertEqual(meta_response.status_code, 200)
            metadata = meta_response.json()
            self.assertEqual(metadata["resource"], "https://bridgecraft.onrender.com/studio")
            self.assertEqual(metadata["authorization_servers"], ["https://idp.example/"])
            self.assertEqual(metadata["scopes_supported"], ["connector"])
            self.assertTrue(
                check_resource_allowed("https://bridgecraft.onrender.com/studio", metadata["resource"])
            )


class EditingConnectorTests(StudioTestCase):
    """Check the directory connector's tool and OAuth boundaries."""

    async def test_editing_connector_advertises_only_fixed_operations(self):
        """Check the full allowlist and run an image edit with the existing library."""
        allowed = {
            "list_media", "create_upload_link", "get_download_link", "delete_media",
            "inspect_media", "trim_video", "transform_video", "join_videos",
            "add_audio_to_video", "add_text_to_video", "extract_audio", "capture_frame",
            "edit_image", "layer_images", "read_pdf_text", "organize_pdf", "merge_pdfs",
            "add_text_to_pdf", "fill_pdf_form", "watermark_pdf",
        }
        source = self.tmp / "source.png"
        Image.new("RGB", (16, 16), "blue").save(source)
        media_id = self.add(source)
        async with Client(studio_mcp.editing) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, allowed)
            for tool in tools:
                self.assertEqual(tool.annotations.title, tool.title)
                self.assertIsNotNone(tool.annotations.read_only_hint)
            result = await client.call_tool("edit_image", {
                "media_id": media_id, "operations": [{"op": "resize", "width": 8, "height": 8}],
            })
            self.assertFalse(result.is_error, result.content)
            self.assertNotEqual(result.structured_content["media_id"], media_id)
            document = self.tmp / "notes.docx"
            document.write_bytes(b"placeholder")
            info = await client.call_tool("inspect_media", {"media_id": self.add(document)})
            self.assertIn("/studio connector", info.structured_content["details"]["hint"])
        studio_tools = {tool.name for tool in await studio.list_tools()}
        self.assertTrue({"generate_artcraft_image", "generate_artcraft_video"} <= studio_tools)

    def test_editing_endpoint_advertises_its_own_oauth_resource(self):
        """Require sign-in to the editing endpoint with a separate audience."""
        with patch.dict(os.environ, {"OAUTH_ISSUER": "https://idp.example/"}):
            verifier, settings = studio_mcp._auth_config(
                "https://bridgecraft.onrender.com", path=studio_mcp.EDIT_PATH,
            )
        self.assertEqual(verifier.audience, "https://bridgecraft.onrender.com/edit")
        server = studio_mcp.MCPServer("editing-test", token_verifier=verifier, auth=settings)
        endpoint = studio_mcp.create_studio_app(["testserver"], server=server, path=studio_mcp.EDIT_PATH)
        with AsgiTestClient(endpoint) as client:
            response = client.post("/edit", json={})
            self.assertEqual(response.status_code, 401)
            self.assertIn("/.well-known/oauth-protected-resource/edit", response.headers["www-authenticate"])
            metadata = client.get("/.well-known/oauth-protected-resource/edit")
            self.assertEqual(metadata.status_code, 200)
            self.assertEqual(metadata.json()["resource"], verifier.audience)


class ImageTests(StudioTestCase):
    async def test_edit_image_pipeline(self):
        source = self.tmp / "photo.png"
        Image.new("RGB", (400, 300), "red").save(source)
        media_id = self.add(source)
        result = await self.call(
            "edit_image",
            media_id=media_id,
            operations=[
                {"op": "crop", "left": 0, "top": 0, "right": 200, "bottom": 200},
                {"op": "resize", "width": 100},
                {"op": "brightness", "factor": 1.2},
                {"op": "text", "text": "Hello", "x": 5, "y": 5},
                {"op": "grayscale"},
            ],
            output_format="jpg",
        )
        self.assertTrue(result["media_id"].endswith(".jpg"))
        out = self.tmp / "out.jpg"
        self.store.get_file(self.user, result["media_id"], out)
        with Image.open(out) as image:
            self.assertEqual(image.size, (100, 100))

    async def test_rejects_unknown_operation(self):
        source = self.tmp / "photo.png"
        Image.new("RGB", (10, 10)).save(source)
        with self.assertRaisesRegex(ToolError, "Unknown image operation"):
            await self.call("edit_image", media_id=self.add(source), operations=[{"op": "explode"}])


class PdfTests(StudioTestCase):
    async def test_organize_merge_and_sign(self):
        a, b = self.tmp / "a.pdf", self.tmp / "b.pdf"
        make_pdf(a, 3)
        make_pdf(b, 2)
        a_id, b_id = self.add(a), self.add(b)

        organized = await self.call("organize_pdf", media_id=a_id, pages=[3, 1], rotate={"1": 90})
        merged = await self.call("merge_pdfs", media_ids=[organized["media_id"], b_id])
        signed = await self.call("sign_pdf", media_id=merged["media_id"], signer_name="Ada Lovelace")

        out = self.tmp / "signed.pdf"
        self.store.get_file(self.user, signed["media_id"], out)
        reader = PdfReader(out)
        self.assertEqual(len(reader.pages), 5)  # 2 + 2 + audit page
        self.assertIn("Ada Lovelace", reader.pages[3].extract_text())
        self.assertIn("audit trail", reader.pages[-1].extract_text())
        self.assertEqual(reader.metadata["/ArtCraftSignedBy"], "Ada Lovelace")
        self.assertEqual(len(signed["original_sha256"]), 64)

    async def test_rejects_missing_page(self):
        a = self.tmp / "a.pdf"
        make_pdf(a, 1)
        with self.assertRaisesRegex(ToolError, "does not exist"):
            await self.call("organize_pdf", media_id=self.add(a), pages=[2])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class VideoTests(StudioTestCase):
    def make_clip(self, name, seconds=2):
        path = self.tmp / name
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={seconds}",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
            check=True,
        )
        return path

    async def test_trim_join_caption_and_extract(self):
        first = self.add(self.make_clip("one.mp4"))
        second = self.add(self.make_clip("two.mp4"))

        trimmed = await self.call("trim_video", media_id=first, start_seconds=0.5, end_seconds=1.5)
        joined = await self.call("join_videos", media_ids=[trimmed["media_id"], second], width=640, height=360)
        captioned = await self.call("add_text_to_video", media_id=joined["media_id"], text="It's \"ArtCraft\": 100%")
        audio = await self.call("extract_audio", media_id=captioned["media_id"])
        frame = await self.call("capture_frame", media_id=captioned["media_id"], at_seconds=1)

        info = await self.call("inspect_media", media_id=joined["media_id"])
        self.assertAlmostEqual(info["details"]["duration_seconds"], 3.0, delta=0.3)
        video_stream = next(s for s in info["details"]["streams"] if s["codec_type"] == "video")
        self.assertEqual((video_stream["width"], video_stream["height"]), (640, 360))
        self.assertTrue(audio["media_id"].endswith(".mp3"))
        self.assertTrue(frame["media_id"].endswith(".png"))

    async def test_transform_speed_and_resize(self):
        clip = self.add(self.make_clip("one.mp4"))
        result = await self.call("transform_video", media_id=clip, max_height=120, speed=2.0)
        info = await self.call("inspect_media", media_id=result["media_id"])
        self.assertAlmostEqual(info["details"]["duration_seconds"], 1.0, delta=0.2)

    async def test_caption_timing_silent_clip_and_cleanup(self):
        """Check audio preservation, timed rendering, and engine-level PNG cleanup."""
        clip = self.add(self.make_clip("audio.mp4", seconds=2))
        captioned = await self.call(
            "add_text_to_video", media_id=clip, text="Top line\nSecond line",
            position="top", start_seconds=0.2, end_seconds=1.5,
        )
        info = await self.call("inspect_media", media_id=captioned["media_id"])
        codec_types = {s["codec_type"] for s in info["details"]["streams"]}
        self.assertEqual(codec_types, {"video", "audio"})

        silent_path = self.tmp / "silent.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=25:d=2",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(silent_path)],
            check=True,
        )
        silent_id = self.add(silent_path)
        silent_captioned = await self.call("add_text_to_video", media_id=silent_id, text="Silent ok", position="center")
        silent_info = await self.call("inspect_media", media_id=silent_captioned["media_id"])
        self.assertEqual({s["codec_type"] for s in silent_info["details"]["streams"]}, {"video"})

        source = silent_path
        rendered = self.tmp / "rendered.mp4"
        card = rendered.with_suffix(".caption.png")
        engine.video_add_text(source, rendered, "Caption", "center", 32, 0.2, 1.5)
        self.assertFalse(card.exists())
        for timestamp, visible in ((0.08, False), (0.8, True), (1.8, False)):
            with self.subTest(timestamp=timestamp):
                frame = self.tmp / "rendered-frame.png"
                engine.video_frame(rendered, frame, timestamp)
                with Image.open(frame) as image:
                    brightest_red = image.convert("RGB").getextrema()[0][1]
                self.assertEqual(brightest_red > 180, visible)

        with patch.object(engine, "_video_encode_args", return_value=["-invalid_caption_test_option"]):
            with self.assertRaises(engine.MediaError):
                engine.video_add_text(source, rendered, "Caption", "center", 32, None, None)
        self.assertFalse(card.exists())

    def test_caption_rejects_invalid_intervals(self):
        """Reject empty and nonfinite caption intervals before running FFmpeg."""
        for start, end in ((None, 0), (0, 0), (2, 1), (float("nan"), 1), (0, float("inf"))):
            with self.subTest(start=start, end=end), self.assertRaisesRegex(engine.MediaError, "Caption timing"):
                engine.video_add_text(self.tmp / "missing.mp4", self.tmp / "out.mp4",
                                      "Caption", "top", 32, start, end)

    def test_ffmpeg_refuses_playlists(self):
        playlist = self.tmp / "evil.mp4"
        playlist.write_text("#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
        with self.assertRaises(engine.MediaError):
            engine.probe(playlist)



class ChatFileTests(StudioTestCase):
    def fake_fetch(self, content: bytes):
        def fetch(url, target, max_bytes):
            target.write_bytes(content)
            return "application/octet-stream"
        return patch("studio_mcp.engine.fetch_url", side_effect=fetch)

    async def test_tool_declares_openai_file_params(self):
        async with Client(studio) as client:
            tool = next(t for t in (await client.list_tools()).tools if t.name == "import_chat_files")
        self.assertEqual(tool.meta["openai/fileParams"], ["files"])
        files = tool.input_schema["properties"]["files"]
        item = tool.input_schema["$defs"][files["items"]["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(set(item["properties"]), {"download_url", "file_id", "mime_type", "file_name"})
        self.assertEqual(set(item["required"]), {"download_url", "file_id"})
        self.assertFalse(item["additionalProperties"])
        self.assertEqual((files["minItems"], files["maxItems"]), (1, studio_mcp.MAX_CHAT_FILES))

    async def test_imports_attachments_by_name_or_type(self):
        image = self.tmp / "p.png"
        Image.new("RGB", (8, 8)).save(image)
        files = [
            {"download_url": "https://files.example/1", "file_id": "f1", "file_name": "../../holiday.PNG"},
            {"download_url": "https://files.example/2", "file_id": "f2", "mime_type": "image/png"},
        ]
        with self.fake_fetch(image.read_bytes()) as fetch:
            result = await self.call("import_chat_files", files=files)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], ["https://files.example/1", "https://files.example/2"])
        self.assertEqual([i["media_id"].rsplit(".", 1)[1] for i in result["items"]], ["png", "png"])
        self.assertEqual(len(self.store.list(self.user)), 2)

    async def test_refuses_unknown_types_and_too_many_files(self):
        with self.fake_fetch(b"x"):
            with self.assertRaisesRegex(ToolError, "can't tell"):
                await self.call("import_chat_files", files=[{"download_url": "https://f.example/1", "file_id": "f"}])
            with self.assertRaisesRegex(ToolError, "Unsupported file type"):
                await self.call("import_chat_files", files=[
                    {"download_url": "https://f.example/1", "file_id": "f", "file_name": "run.exe"}])
            with self.assertRaises(ToolError):
                await self.call("import_chat_files", files=[
                    {"download_url": "https://f.example/1", "file_id": str(n), "file_name": "a.png"} for n in range(11)])
            with self.assertRaises(ToolError):
                await self.call("import_chat_files", files=[
                    {"download_url": "https://f.example/1", "file_id": "f", "file_name": "a.png", "extra": "x"}])
        self.assertEqual(self.store.list(self.user), [])


class UrlFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def answer(self, address):
        return patch("media_engine.socket.getaddrinfo",
                     return_value=[(2, 1, 6, "", (address, 443))])

    def test_refuses_other_ports(self):
        with self.assertRaisesRegex(engine.MediaError, "443"):
            engine.fetch_url("https://example.com:8443/a.png", self.tmp / "a.png", 1000)

    def test_refuses_names_that_resolve_to_private_addresses(self):
        for address in ("10.0.0.5", "169.254.169.254", "::1"):
            with self.answer(address), self.assertRaisesRegex(engine.MediaError, "private"):
                engine.fetch_url("https://files.example/a.png", self.tmp / "a.png", 1000)

    def test_connects_to_the_address_it_checked(self):
        # The control: a second lookup would return a private address. Only one lookup may happen.
        answers = iter([[(2, 1, 6, "", ("93.184.215.14", 443))], [(2, 1, 6, "", ("127.0.0.1", 443))]])
        with patch("media_engine.socket.getaddrinfo", side_effect=lambda *a, **k: next(answers)) as lookup, \
                patch("media_engine.socket.create_connection", side_effect=OSError("stop")) as connect:
            with self.assertRaises(engine.MediaError):
                engine.fetch_url("https://files.example/a.png", self.tmp / "a.png", 1000)
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(connect.call_args.args[0], ("93.184.215.14", 443))


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = LocalStorage(self.tmp / "store")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.now = datetime.now(timezone.utc)

    def put(self, user, media_id, age_days):
        source = self.tmp / "src.png"
        source.write_bytes(b"x")
        self.store.put_file(user, media_id, source)
        path = self.tmp / "store" / object_key(user, media_id)
        stamp = (self.now - timedelta(days=age_days)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def test_files_go_seven_days_after_the_session_ends(self):
        import connector_auth

        user = user_id_for("t", "alice")
        other = user_id_for("t", "bob")
        gone = self.put(user, f"{'a' * 32}.png", 1)
        kept = self.put(other, f"{'b' * 32}.png", 30)
        ended = (self.now - timedelta(days=studio_mcp.RETENTION_DAYS + 1)).isoformat()
        connector_auth._write_session(self.store, user, {"last_active": ended, "ended_at": ended})
        recent = (self.now - timedelta(days=1)).isoformat()
        connector_auth._write_session(self.store, other, {"last_active": recent, "ended_at": recent})
        self.assertEqual(connector_auth.expire_stored_files(self.store, self.now, studio_mcp.RETENTION_DAYS, 600), 2)
        self.assertFalse(gone.exists())
        self.assertTrue(kept.exists())

    def test_an_active_session_keeps_old_files(self):
        import connector_auth

        user = user_id_for("t", "alice")
        kept = self.put(user, f"{'a' * 32}.png", 30)
        connector_auth.note_activity(self.store, user, self.now)
        self.assertEqual(connector_auth.expire_stored_files(self.store, self.now, studio_mcp.RETENTION_DAYS, 600), 0)
        self.assertTrue(kept.exists())

    def test_delete_expired_files_uses_the_retention_period(self):
        import connector_auth

        user = user_id_for("t", "alice")
        ended_recent = (self.now - timedelta(days=studio_mcp.RETENTION_DAYS - 1)).isoformat()
        ended_old = (self.now - timedelta(days=studio_mcp.RETENTION_DAYS + 1)).isoformat()
        kept_user, gone_user = user, user_id_for("t", "bob")
        kept = self.put(kept_user, f"{'a' * 32}.png", 30)
        gone = self.put(gone_user, f"{'b' * 32}.png", 1)
        connector_auth._write_session(self.store, kept_user, {"last_active": ended_recent, "ended_at": ended_recent})
        connector_auth._write_session(self.store, gone_user, {"last_active": ended_old, "ended_at": ended_old})
        with patch("studio_mcp.storage", return_value=self.store):
            self.assertEqual(studio_mcp.delete_expired_files(), 2)
        self.assertTrue(kept.exists())
        self.assertFalse(gone.exists())

    def test_s3_delete_user_removes_only_that_prefix(self):
        from media_storage import S3Storage

        user = user_id_for("t", "alice")
        other = user_id_for("t", "bob")
        keys = [
            f"users/{user}/media/{'a' * 32}.png",
            f"users/{user}/grant/exchanged-token",
            f"users/{other}/media/{'b' * 32}.png",
            "users/not-a-user/media/nope.png",
        ]

        store = S3Storage.__new__(S3Storage)
        store.bucket, store.client = "b", VersionedBucket(keys)
        self.assertEqual(store.delete_user(user), 2)
        self.assertEqual(store.client.entries(), [(keys[2], "v1", True), (keys[3], "v1", True)])

    def test_s3_delete_erases_every_version(self):
        from media_storage import S3Storage, object_key

        user = user_id_for("t", "alice")
        key = object_key(user, "a" * 32 + ".png")
        other = f"users/{user}/media/{'b' * 32}.png"
        bucket = VersionedBucket([key, other])
        bucket.put(key)
        store = S3Storage.__new__(S3Storage)
        store.bucket, store.client = "b", bucket
        store.delete(user, "a" * 32 + ".png")
        self.assertEqual(bucket.entries(), [(other, "v1", True)])

    def test_s3_erase_old_versions_keeps_current_files(self):
        from media_storage import S3Storage

        bucket = VersionedBucket(["users/x/replaced", "users/x/hidden", "ops/usage/kept"])
        bucket.put("users/x/replaced")
        bucket.delete_object("b", "users/x/hidden")
        store = S3Storage.__new__(S3Storage)
        store.bucket, store.client = "b", bucket
        self.assertEqual(store.erase_old_versions(), 2)
        self.assertEqual(bucket.entries(), [("users/x/replaced", "v2", True), ("ops/usage/kept", "v1", True)])
        self.assertEqual(store.erase_old_versions(), 0)

    def test_s3_provider_without_versions_still_deletes(self):
        from botocore.exceptions import ClientError
        from media_storage import S3Storage

        class NoVersions(VersionedBucket):
            def get_paginator(self, name):
                if name == "list_object_versions":
                    raise ClientError({"Error": {"Code": "NotImplemented"}}, "ListObjectVersions")
                return super().get_paginator(name)

        store = S3Storage.__new__(S3Storage)
        store.bucket, store.client = "b", NoVersions(["users/x/grant/token"])
        store._erase("users/x/grant/token")
        self.assertEqual(store.client.calls, [("users/x/grant/token", None)])
        self.assertEqual(store.erase_old_versions(), 0)



if __name__ == "__main__":
    unittest.main()
