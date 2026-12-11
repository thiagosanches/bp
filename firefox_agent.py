"""Prompt-driven Firefox automation over WebDriver BiDi.

The task is plain text. Each step sends a screenshot plus the visible page
text to a vision model, which answers with one small JSON action. A thin
translator turns that action into WebDriver BiDi calls, so no site specific
selectors live in this file. When a shop changes its UI, the prompt text is
the only thing that may need an edit.

The browser is a real Firefox instance launched with a copy of an existing
profile, which keeps the user's cookies and therefore their logged session.

Usage:
    python firefox_agent.py https://example.com/item "Buy one, total under R$32"
"""

from __future__ import annotations

import argparse
import aiohttp
import asyncio
import base64
import configparser
import getpass
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# Files that carry a Firefox session. Everything else is recreated by Firefox.
SESSION_FILES = (
    "cookies.sqlite",
    "cookies.sqlite-wal",
    "cookies.sqlite-shm",
    "key4.db",
    "logins.json",
    "prefs.js",
    "permissions.sqlite",
)

DEFAULT_MODEL = "google/gemini-3.8-flash"
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

KEY_CODES = {
    "enter": "\ue007",
    "tab": "\ue004",
    "escape": "\ue00c",
    "esc": "\ue00c",
    "backspace": "\ue003",
    "delete": "\ue017",
    "space": " ",
    "home": "\ue011",
    "end": "\ue010",
    "pageup": "\ue00e",
    "pagedown": "\ue00f",
    "arrowdown": "\ue015",
    "arrowup": "\ue013",
    "arrowleft": "\ue012",
    "arrowright": "\ue014",
}


def key_value(key: str) -> str:
    """Map a key name to the WebDriver value, rejecting unknown names."""
    named = KEY_CODES.get(key.lower())
    if named is not None:
        return named
    if len(key) == 1:
        return key
    raise ValueError(f"unsupported key: {key}")

SYSTEM_PROMPT = """You operate a web browser for a user. You see a screenshot
and the visible text of the current page. Reply with exactly one JSON object,
nothing else.

Allowed actions:
{"action": "click_text", "text": "label visible on screen"}
{"action": "click_at", "x": 120, "y": 340}
{"action": "type", "text": "text to type into the focused field"}
{"action": "key", "key": "Enter"}
{"action": "navigate", "url": "https://..."}
{"action": "done", "summary": "what was achieved"}
{"action": "stop", "reason": "why the task must not continue"}

Rules:
- Prefer click_text over click_at; use click_at only for icons or canvas.
- Never invent a price, size, address, or payment detail. Read them from the page.
- Respect every limit in the task. If the page shows a higher total, use stop.
- If the page asks for the card security code (CVV), click that field and reply
  {"action": "cvv"}. The operator supplies the value; never echo it in your reply.
- If the page asks for a card number, PIX code, password or 2FA code,
  use stop and say exactly what the user has to finish manually.
- Do not repeat an action that already failed; try a different label or route.
- Use done only after the page confirms the result, for example an order number.
"""

CompleteFn = Callable[[list[dict[str, Any]]], Awaitable[str]]


class BiDiError(RuntimeError):
    pass


class ActionError(RuntimeError):
    pass


def find_default_profile(mozilla_root: Path | None = None) -> Path:
    """Return the default Firefox profile directory from profiles.ini."""
    root = Path(mozilla_root or Path.home() / ".mozilla" / "firefox")
    ini = root / "profiles.ini"
    if not ini.exists():
        raise FileNotFoundError(f"profiles.ini not found at {ini}")

    parser = configparser.ConfigParser()
    parser.read(ini)

    # Install sections keep the last used profile in their Default value.
    for section in parser.sections():
        if section.lower().startswith("install"):
            path = parser.get(section, "Default", fallback="")
            if path:
                return root / path

    # Otherwise fall back to the profile marked as default.
    for section in parser.sections():
        if parser.get(section, "Default", fallback="") in ("1", "true"):
            path = parser.get(section, "Path", fallback="")
            if path:
                return root / path
    raise FileNotFoundError(f"no default profile declared in {ini}")


def prepare_profile(source: Path, dest: Path) -> Path:
    """Copy the session files of a profile into dest, returning dest."""
    source = Path(source)
    dest = Path(dest)
    if not (source / "cookies.sqlite").exists():
        raise FileNotFoundError(f"{source} does not look like a Firefox profile")
    dest.mkdir(parents=True, exist_ok=True)
    for name in SESSION_FILES:
        src = source / name
        if src.exists():
            shutil.copy2(src, dest / name)
    return dest


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parse_action(raw: str) -> dict[str, Any]:
    """Validate the model reply and return a normalized action."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ActionError(f"reply is not JSON: {raw[:200]}")
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ActionError(f"reply is not JSON: {raw[:200]}") from exc

    if not isinstance(data, dict):
        raise ActionError(f"reply is not an object: {raw[:200]}")

    name = data.get("action")
    if name in ("click_text",):
        label = str(data.get("text", "")).strip()
        if not label:
            raise ActionError("click_text needs a non empty text")
        return {"action": name, "text": label}
    if name == "click_at":
        return {"action": name, "x": int(data["x"]), "y": int(data["y"])}
    if name == "type":
        value = data.get("text")
        if not isinstance(value, str):
            raise ActionError("type needs a text string")
        return {"action": name, "text": value}
    if name == "key":
        key = str(data.get("key", "")).strip()
        if not key:
            raise ActionError("key needs a key name")
        return {"action": name, "key": key}
    if name == "navigate":
        url = str(data.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            raise ActionError("navigate needs an http(s) url")
        return {"action": name, "url": url}
    if name == "cvv":
        return {"action": name}
    if name == "done":
        return {"action": name, "summary": str(data.get("summary", "")).strip()}
    if name == "stop":
        return {"action": name, "reason": str(data.get("reason", "")).strip()}
    raise ActionError(f"unknown action: {name!r}")


def visible_text_expression(limit: int = 6000) -> str:
    inner = "document.body ? document.body.innerText : ''"
    return (
        "(() => { const t = " + inner + "; "
        f"return (t || '').replace(/\\s+/g, ' ').slice(0, {int(limit)}); }})()"
    )


def click_text_expression(label: str) -> str:
    needle = json.dumps(label.lower())
    return f"""(() => {{
  const needle = {needle};
  const nodes = Array.from(document.querySelectorAll('button,a,[role=button],input[type=submit],span,div,li'));
  const target = nodes.reverse().find((el) => {{
    const text = (el.innerText || el.value || '').trim().toLowerCase();
    return text === needle || (text.length < 80 && text.includes(needle));
  }});
  if (!target) return 'not-found';
  target.scrollIntoView({{block: 'center'}});
  target.click();
  return 'clicked';
}})()"""


class FirefoxBiDi:
    """Minimal WebDriver BiDi client for a real Firefox process."""

    def __init__(self, firefox_bin: str = "firefox", call_timeout: float = 60.0):
        self.firefox_bin = firefox_bin
        self.call_timeout = call_timeout
        self.port = 0
        self.proc: subprocess.Popen | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None
        self.context: str | None = None
        self._id = 0

    async def start(
        self,
        profile_dir: Path,
        headless: bool = True,
        window_size: tuple[int, int] = (1366, 900),
    ) -> None:
        self.port = free_port()
        cmd = [
            self.firefox_bin,
            "--no-remote",
            "--profile",
            str(profile_dir),
            f"--window-size={window_size[0]},{window_size[1]}",
            f"--remote-debugging-port={self.port}",
        ]
        if headless:
            cmd.append("--headless")
        cmd.append("about:blank")
        logger.info("launching %s", " ".join(cmd))
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        await self._connect()
        await self.call("session.new", {"capabilities": {}})
        await self._pick_context()

    async def _connect(self) -> None:
        self.session = aiohttp.ClientSession()
        url = f"ws://127.0.0.1:{self.port}/session"
        deadline = asyncio.get_running_loop().time() + 25
        last: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                self.ws = await self.session.ws_connect(url, heartbeat=30)
                return
            except (aiohttp.ClientError, OSError) as exc:
                last = exc
                await asyncio.sleep(0.5)
        raise BiDiError(f"could not connect to Firefox at {url}: {last}")

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if self.ws is None:
            raise BiDiError("browser is not running")
        self._id += 1
        await self.ws.send_json(
            {"id": self._id, "method": method, "params": params or {}}
        )
        while True:
            msg = await self.ws.receive_json(timeout=self.call_timeout)
            if msg.get("id") != self._id:
                continue
            if "error" in msg:
                raise BiDiError(f"{method}: {msg['error']}")
            return msg.get("result", {})

    async def _pick_context(self) -> None:
        tree = await self.call("browsingContext.getTree", {})
        contexts = tree.get("contexts", [])
        if not contexts:
            raise BiDiError("Firefox opened no browsing context")
        self.context = contexts[0]["context"]

    async def navigate(self, url: str) -> None:
        await self.call(
            "browsingContext.navigate",
            {"context": self.context, "url": url, "wait": "complete"},
        )

    async def current_url(self) -> str:
        tree = await self.call("browsingContext.getTree", {})
        for node in tree.get("contexts", []):
            if node.get("context") == self.context:
                return node.get("url", "")
        return ""

    async def evaluate(self, expression: str) -> Any:
        result = await self.call(
            "script.evaluate",
            {
                "expression": expression,
                "target": {"context": self.context},
                "awaitPromise": False,
                "resultOwnership": "none",
            },
        )
        if result.get("type") != "success":
            raise BiDiError(f"script failed: {result}")
        value = result.get("result", {})
        return value.get("value")

    async def page_text(self) -> str:
        return await self.evaluate(visible_text_expression()) or ""

    async def screenshot(self) -> str:
        result = await self.call("browsingContext.captureScreenshot", {"context": self.context})
        return result["data"]

    async def click_text(self, label: str) -> str:
        return await self.evaluate(click_text_expression(label)) or "not-found"

    async def click_at(self, x: int, y: int) -> None:
        await self.call(
            "input.performActions",
            {
                "context": self.context,
                "actions": [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {"type": "pointerMove", "x": int(x), "y": int(y)},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            },
        )

    async def type_text(self, text: str) -> None:
        actions = []
        for char in text:
            actions.append({"type": "keyDown", "value": char})
            actions.append({"type": "keyUp", "value": char})
        await self.call(
            "input.performActions",
            {"context": self.context, "actions": [{"type": "key", "id": "keyboard", "actions": actions}]},
        )

    async def press(self, key: str) -> None:
        value = key_value(key)
        await self.call(
            "input.performActions",
            {
                "context": self.context,
                "actions": [
                    {
                        "type": "key",
                        "id": "keyboard",
                        "actions": [
                            {"type": "keyDown", "value": value},
                            {"type": "keyUp", "value": value},
                        ],
                    }
                ],
            },
        )

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                logger.debug("websocket close failed", exc_info=True)
            self.ws = None
        if self.session is not None:
            await self.session.close()
            self.session = None
        if self.proc is not None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.to_thread(self.proc.wait, 10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


async def openrouter_complete(
    messages: list[dict[str, Any]],
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
) -> str:
    """Ask OpenRouter for the next action as a raw string."""
    key = api_key or os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise BiDiError("OPENROUTER_API_KEY is not set")
    url = os.environ.get("LLM_URL", DEFAULT_OPENROUTER_URL)
    # No response_format: several vision models reject it, and parse_action
    # already pulls JSON out of fenced or chatty replies.
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    retryable = {429, 500, 502, 503, 504}
    last_error = "unknown error"
    async with aiohttp.ClientSession() as session:
        for attempt in range(3):
            try:
                async with session.post(
                    url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=90)
                ) as resp:
                    body = await resp.json()
                    if resp.status == 200:
                        return body["choices"][0]["message"]["content"]
                    last_error = f"model call failed ({resp.status}): {body}"
                    if resp.status not in retryable:
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = f"model call failed: {exc}"
            if attempt < 2:
                await asyncio.sleep(1 + attempt)
    raise BiDiError(last_error)


def build_messages(
    task: str,
    url: str,
    step: int,
    text: str,
    screenshot_b64: str,
    history: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    recent = ""
    if history:
        lines = []
        for item in history[-5:]:
            detail = item.get("text") or item.get("key") or item.get("url") or ""
            lines.append(f"- {item.get('action')} {detail}: {item.get('outcome')}")
        recent = "Recent actions:\n" + "\n".join(lines) + "\n"
    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Task: {task}\n"
                f"Current URL: {url}\n"
                f"Step: {step}\n"
                f"{recent}"
                f"Visible text: {text[:3000]}"
            ),
        },
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"},
        },
    ]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


async def run_task(
    url: str,
    task: str,
    *,
    profile: Path | None = None,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    headless: bool = True,
    max_steps: int = 40,
    complete: CompleteFn | None = None,
    keep_profile: bool = False,
    record: Path | None = None,
    cvv_prompt: Callable[[], str] | None = None,
    status_hook: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run a text task in Firefox and return a small result dict.

    When record is set, one frame is saved before and after each action and the
    frames are rendered into that mp4 file with ffmpeg.
    """
    source = Path(profile) if profile else find_default_profile()
    workdir = Path(tempfile.mkdtemp(prefix="bp-firefox-"))
    session_dir = prepare_profile(source, workdir)
    complete = complete or (lambda messages: openrouter_complete(messages, model, api_key))
    frames_dir = workdir / "frames"
    frame_count = 0

    def save_frame(shot_b64: str) -> None:
        nonlocal frame_count
        try:
            write_frame(frames_dir, frame_count + 1, shot_b64)
        except ValueError as exc:
            logger.warning("skipping frame: %s", exc)
            return
        frame_count += 1

    def finish(status: str, message: str) -> dict[str, Any]:
        result = _finish(status, message, history)
        if record and frame_count:
            try:
                result["video"] = str(render_video(frames_dir, Path(record)))
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("could not render video: %s", exc)
        return result

    browser = FirefoxBiDi()
    history: list[dict[str, Any]] = []
    last_action: str | None = None
    try:
        await browser.start(session_dir, headless=headless)
        await browser.navigate(url)
        for step in range(1, max_steps + 1):
            shot = await browser.screenshot()
            if record:
                save_frame(shot)
            text = await browser.page_text()
            action = parse_action(
                await complete(
                    build_messages(task, await browser.current_url(), step, text, shot, history)
                )
            )

            outcome = "ok"
            if action["action"] == "click_text":
                outcome = await browser.click_text(action["text"])
            elif action["action"] == "click_at":
                await browser.click_at(action["x"], action["y"])
            elif action["action"] == "type":
                await browser.type_text(action["text"])
            elif action["action"] == "key":
                try:
                    await browser.press(action["key"])
                except ValueError:
                    outcome = f"unsupported-key: {action['key']}"
            elif action["action"] == "navigate":
                await browser.navigate(action["url"])
            elif action["action"] == "cvv":
                if last_action not in ("click_text", "click_at", "key", "type"):
                    return finish(
                        "stopped", "CVV requested before any field was focused"
                    )
                if cvv_prompt is None:
                    return finish("stopped", "CVV required but no prompt is configured")
                try:
                    secret = cvv_prompt().strip()
                except (EOFError, OSError) as exc:
                    return finish("stopped", f"CVV prompt failed: {exc}")
                if not secret:
                    return finish("stopped", "CVV prompt returned nothing")
                await browser.type_text(secret)
                outcome = "typed"
            elif action["action"] == "done":
                return finish("done", action.get("summary", ""))
            elif action["action"] == "stop":
                return finish("stopped", action.get("reason", ""))

            history.append({**action, "outcome": outcome})
            last_action = action["action"]
            if status_hook:
                status_hook({"step": step, "action": action, "outcome": outcome})
            await asyncio.sleep(1)
            if record:
                save_frame(await browser.screenshot())
        return finish("max_steps", f"gave up after {max_steps} steps")
    finally:
        await browser.close()
        if not keep_profile:
            shutil.rmtree(workdir, ignore_errors=True)


def write_frame(directory: Path, index: int, shot_b64: str) -> Path:
    """Decode one screenshot into a numbered PNG frame."""
    try:
        data = base64.b64decode(shot_b64 or "")
    except ValueError as exc:
        raise ValueError("screenshot is not valid base64") from exc
    if not data.startswith(b"\x89PNG"):
        raise ValueError("screenshot is not a PNG")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"frame-{index:05d}.png"
    path.write_bytes(data)
    return path


def render_video(frames_dir: Path, out_path: Path, fps: int = 1) -> Path:
    """Join numbered frames into an mp4 with ffmpeg, atomically."""
    if not any(frames_dir.glob("frame-*.png")):
        raise ValueError(f"no frames in {frames_dir}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    partial = out_path.with_name(f"{out_path.stem}.part{out_path.suffix}")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-framerate", str(fps),
                "-i", str(frames_dir / "frame-%05d.png"),
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(partial),
            ],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode(errors="replace")[-400:]
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed: {stderr}") from exc
    partial.replace(out_path)
    return out_path



def _finish(status: str, message: str, history: list[dict[str, Any]]) -> dict[str, Any]:
    return {"status": status, "message": message, "steps": history}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a text task in Firefox")
    parser.add_argument("url")
    parser.add_argument("task")
    parser.add_argument("--profile", type=Path, help="Firefox profile to clone")
    parser.add_argument("--model", default=os.environ.get("LLM_MODEL", DEFAULT_MODEL))
    parser.add_argument("--max-steps", type=int, default=40)
    parser.add_argument("--headful", action="store_true", help="show the browser window")
    parser.add_argument("--record", type=Path, help="write an mp4 of the run")
    parser.add_argument(
        "--ask-cvv",
        action="store_true",
        help="ask for the CVV in the terminal when checkout requires it",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    result = asyncio.run(
        run_task(
            args.url,
            args.task,
            profile=args.profile,
            model=args.model,
            headless=not args.headful,
            max_steps=args.max_steps,
            record=args.record,
            cvv_prompt=(lambda: getpass.getpass("CVV: ")) if args.ask_cvv else None,
            status_hook=lambda event: print(json.dumps(event, ensure_ascii=False)),
        )
    )
    print(json.dumps({**result, "steps": len(result["steps"])}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
