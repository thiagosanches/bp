import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import firefox_agent as fa


class ParseActionTest(unittest.TestCase):
    def test_click_text_from_plain_json(self):
        action = fa.parse_action('{"action": "click_text", "text": "Buy now"}')
        self.assertEqual(action, {"action": "click_text", "text": "Buy now"})

    def test_click_text_from_fenced_json(self):
        raw = '```json\n{"action": "click_text", "text": "Comprar"}\n```'
        self.assertEqual(fa.parse_action(raw)["text"], "Comprar")

    def test_click_at_coerces_numbers(self):
        action = fa.parse_action('{"action": "click_at", "x": "12", "y": 34}')
        self.assertEqual((action["x"], action["y"]), (12, 34))

    def test_click_text_requires_text(self):
        with self.assertRaises(fa.ActionError):
            fa.parse_action('{"action": "click_text", "text": "  "}')

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(fa.ActionError):
            fa.parse_action('{"action": "evaluate", "code": "1"}')

    def test_non_json_is_rejected(self):
        with self.assertRaises(fa.ActionError):
            fa.parse_action("I will click the button")

    def test_navigate_requires_http(self):
        with self.assertRaises(fa.ActionError):
            fa.parse_action('{"action": "navigate", "url": "javascript:alert(1)"}')

    def test_cvv_action_has_no_value(self):
        self.assertEqual(fa.parse_action('{"action": "cvv"}'), {"action": "cvv"})

    def test_stop_reason_is_kept(self):
        action = fa.parse_action('{"action": "stop", "reason": "needs CVV"}')
        self.assertEqual(action["reason"], "needs CVV")


class ProfileTest(unittest.TestCase):
    def test_find_default_profile_reads_install_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "profiles.ini").write_text(
                "[Profile0]\nName=default\nPath=abc.default\nDefault=1\n\n"
                "[Install4F96]\nDefault=xyz.default-release\nLocked=1\n"
            )
            self.assertEqual(fa.find_default_profile(root), root / "xyz.default-release")

    def test_prepare_profile_copies_only_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            src.mkdir()
            (src / "cookies.sqlite").write_bytes(b"db")
            (src / "prefs.js").write_text("user_pref('a', 1);")
            dest = Path(tmp) / "dest"
            fa.prepare_profile(src, dest)
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ["cookies.sqlite", "prefs.js"])

    def test_prepare_profile_rejects_non_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                fa.prepare_profile(Path(tmp), Path(tmp) / "dest")


class ExpressionTest(unittest.TestCase):
    def test_click_text_escapes_quotes(self):
        expr = fa.click_text_expression('Say "hi"')
        self.assertIn(json.dumps('say "hi"'), expr)
        self.assertIn(".click()", expr)

    def test_visible_text_expression_has_limit(self):
        self.assertIn("slice(0, 123)", fa.visible_text_expression(123))

    def test_build_messages_carries_screenshot(self):
        messages = fa.build_messages("task", "https://x", 1, "text", "QUJD")
        content = messages[-1]["content"]
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,QUJD")
        self.assertIn("Task: task", content[0]["text"])


class FakeBrowser:
    def __init__(self):
        self.clicks = []
        self.navigated = []
        self.typed = []

    async def start(self, profile_dir, headless=True):
        pass

    async def navigate(self, url):
        self.navigated.append(url)

    async def current_url(self):
        return self.navigated[-1]

    async def screenshot(self):
        return base64.b64encode(bytes.fromhex(PNG_HEX)).decode()

    async def page_text(self):
        return "fake page"

    async def click_text(self, label):
        self.clicks.append(label)
        return "clicked"

    async def click_at(self, x, y):
        pass

    async def type_text(self, text):
        self.typed.append(text)

    async def press(self, key):
        pass

    async def close(self):
        pass


class RunTaskTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.profile = root / "profile"
        self.profile.mkdir()
        (self.profile / "cookies.sqlite").write_bytes(b"db")

    def tearDown(self):
        self.tmp.cleanup()

    async def test_runs_until_done(self):
        replies = iter(
            [
                '{"action": "click_text", "text": "Comprar agora"}',
                '{"action": "done", "summary": "order 123"}',
            ]
        )
        fake = FakeBrowser()

        async def complete(messages):
            return next(replies)

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(fa.asyncio, "sleep", new=mock.AsyncMock()):
            result = await fa.run_task(
                "https://example.com/item",
                "buy it",
                profile=self.profile,
                complete=complete,
            )

        self.assertEqual(result["status"], "done")
        self.assertEqual(result["message"], "order 123")
        self.assertEqual(fake.clicks, ["Comprar agora"])
        self.assertEqual(fake.navigated, ["https://example.com/item"])

    async def test_stop_halts_before_more_steps(self):
        fake = FakeBrowser()

        async def complete(messages):
            return '{"action": "stop", "reason": "price above cap"}'

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(fa.asyncio, "sleep", new=mock.AsyncMock()):
            result = await fa.run_task(
                "https://example.com/item",
                "buy it",
                profile=self.profile,
                complete=complete,
            )

        self.assertEqual(result["status"], "stopped")
        self.assertIn("cap", result["message"])

    async def test_max_steps_is_reported(self):
        fake = FakeBrowser()

        async def complete(messages):
            return '{"action": "key", "key": "Tab"}'

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(fa.asyncio, "sleep", new=mock.AsyncMock()):
            result = await fa.run_task(
                "https://example.com/item",
                "buy it",
                profile=self.profile,
                complete=complete,
                max_steps=3,
            )

        self.assertEqual(result["status"], "max_steps")
        self.assertEqual(len(result["steps"]), 3)


if __name__ == "__main__":
    unittest.main()


PNG_HEX = (
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63f8cfc0f01f0005000501a5f645400000000049454e44ae426082"
)


class RecordingTest(unittest.IsolatedAsyncioTestCase):
    def test_write_frame_decodes_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = fa.write_frame(Path(tmp), 3, base64.b64encode(bytes.fromhex(PNG_HEX)).decode())
            self.assertEqual(path.name, "frame-00003.png")
            self.assertEqual(path.read_bytes()[:4], b"\x89PNG")

    async def test_run_task_renders_video_when_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.mkdir()
            (profile / "cookies.sqlite").write_bytes(b"db")
            out = root / "run.mp4"
            frames_seen = []

            def fake_render(frames_dir, out_path, fps=1):
                frames_seen.extend(sorted(frames_dir.glob("*.png")))
                out_path.write_bytes(b"mp4")
                return out_path

            async def complete(messages):
                return '{"action": "done", "summary": "ok"}'

            with mock.patch.object(fa, "FirefoxBiDi", return_value=FakeBrowser()), mock.patch.object(
                fa, "render_video", fake_render
            ), mock.patch.object(fa.asyncio, "sleep", new=mock.AsyncMock()):
                result = await fa.run_task(
                    "https://example.com", "do it", profile=profile, complete=complete, record=out
                )

            self.assertEqual(result["video"], str(out))
            self.assertEqual(len(frames_seen), 1)


class RenderVideoTest(unittest.TestCase):
    def test_write_frame_rejects_non_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                fa.write_frame(Path(tmp), 1, "bm90IGEgcG5n")

    def test_render_video_needs_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                fa.render_video(Path(tmp), Path(tmp) / "out.mp4")

    def test_render_video_failure_leaves_no_partial_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames = Path(tmp) / "frames"
            frames.mkdir()
            (frames / "frame-00001.png").write_bytes(b"\x89PNG")
            out = Path(tmp) / "out.mp4"
            error = __import__("subprocess").CalledProcessError(1, "ffmpeg", stderr=b"boom")
            with mock.patch.object(fa.subprocess, "run", side_effect=error):
                with self.assertRaises(RuntimeError) as ctx:
                    fa.render_video(frames, out)
            self.assertIn("boom", str(ctx.exception))
            self.assertFalse(out.exists())
            self.assertFalse((Path(tmp) / "out.part.mp4").exists())


class CvvTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = Path(self.tmp.name) / "profile"
        self.profile.mkdir()
        (self.profile / "cookies.sqlite").write_bytes(b"db")

    def tearDown(self):
        self.tmp.cleanup()

    async def test_cvv_is_typed_but_not_recorded(self):
        replies = iter(
            [
                '{"action": "click_text", "text": "Cartão"}',
                '{"action": "cvv"}',
                '{"action": "done", "summary": "paid"}',
            ]
        )
        fake = FakeBrowser()

        async def complete(messages):
            return next(replies)

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(
            fa.asyncio, "sleep", new=mock.AsyncMock()
        ):
            result = await fa.run_task(
                "https://example.com",
                "buy",
                profile=self.profile,
                complete=complete,
                cvv_prompt=lambda: "123",
            )

        self.assertEqual(fake.typed, ["123"])
        self.assertEqual(result["status"], "done")
        self.assertNotIn("123", json.dumps(result))

    async def test_cvv_without_prompt_stops(self):
        fake = FakeBrowser()

        replies = iter(['{"action": "click_text", "text": "Cartão"}', '{"action": "cvv"}'])

        async def complete(messages):
            return next(replies)

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(
            fa.asyncio, "sleep", new=mock.AsyncMock()
        ):
            result = await fa.run_task(
                "https://example.com", "buy", profile=self.profile, complete=complete
            )

        self.assertEqual(result["status"], "stopped")
        self.assertIn("no prompt", result["message"])
        self.assertEqual(fake.typed, [])

    async def test_cvv_without_focus_stops(self):
        fake = FakeBrowser()

        async def complete(messages):
            return '{"action": "cvv"}'

        with mock.patch.object(fa, "FirefoxBiDi", return_value=fake), mock.patch.object(
            fa.asyncio, "sleep", new=mock.AsyncMock()
        ):
            result = await fa.run_task(
                "https://example.com",
                "buy",
                profile=self.profile,
                complete=complete,
                cvv_prompt=lambda: "123",
            )

        self.assertEqual(result["status"], "stopped")
        self.assertIn("before any field was focused", result["message"])
        self.assertEqual(fake.typed, [])


class KeyValueTest(unittest.TestCase):
    def test_known_names(self):
        self.assertEqual(fa.key_value("Enter"), "\ue007")
        self.assertEqual(fa.key_value("pagedown"), "\ue00f")

    def test_single_character(self):
        self.assertEqual(fa.key_value("a"), "a")

    def test_unknown_name_is_rejected(self):
        with self.assertRaises(ValueError):
            fa.key_value("F5")


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.posts = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        self.posts += 1
        return self.responses.pop(0)


class ModelRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_on_rate_limit(self):
        ok = {"choices": [{"message": {"content": '{"action": "done"}'}}]}
        session = FakeSession([FakeResponse(429, {}), FakeResponse(200, ok)])
        with mock.patch.object(fa.aiohttp, "ClientSession", return_value=session), mock.patch.object(
            fa.asyncio, "sleep", new=mock.AsyncMock()
        ):
            raw = await fa.openrouter_complete([], api_key="test")
        self.assertEqual(raw, '{"action": "done"}')
        self.assertEqual(session.posts, 2)

    async def test_does_not_retry_on_bad_request(self):
        session = FakeSession([FakeResponse(400, {"error": "bad model"})])
        with mock.patch.object(fa.aiohttp, "ClientSession", return_value=session), mock.patch.object(
            fa.asyncio, "sleep", new=mock.AsyncMock()
        ):
            with self.assertRaises(fa.BiDiError):
                await fa.openrouter_complete([], api_key="test")
        self.assertEqual(session.posts, 1)


class HistoryMessageTest(unittest.TestCase):
    def test_recent_actions_are_included(self):
        history = [{"action": "click_text", "text": "Comprar", "outcome": "not-found"}]
        messages = fa.build_messages("task", "https://x", 2, "text", "QUJD", history)
        self.assertIn("click_text Comprar: not-found", messages[-1]["content"][0]["text"])
