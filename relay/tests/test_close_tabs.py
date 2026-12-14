"""Exercise the real chat routes with isolated session files and no live tmux, model or network calls."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI, HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import nyx_cc

MAIN, SIDE, FRESH, THREAD = [str(i) * 8 + "-1111-2222-3333-444444444444" for i in range(1, 5)]


class CloseTabs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.windows = {"main": MAIN, "second": SIDE}
        self.state = "idle"
        self.restart = AsyncMock(side_effect=self.replace_main)
        self.mount()

    async def replace_main(self, *, closing):
        self.assertEqual(self.windows["main"], closing)
        self.windows["main"] = FRESH

    def mount(self):
        app = FastAPI()
        def live():
            return [dict(name=k, sid=v, main=k == "main") for k, v in self.windows.items()]

        async def close_side(sid):
            self.assertEqual(self.windows["second"], sid)
            self.windows.pop("second")
            return "second"

        g = dict(check_auth=lambda req: None, broadcast=AsyncMock(), now_iso=Mock(), save_message=Mock(),
                 app_payload=Mock(), HOOKS={"plugin_payload": []}, app_subs=set())
        x = dict(tmux=Mock(), TMUX="main", session_meta=lambda name="main": {"sessionId": self.windows.get(name)},
                 claude_busy=lambda name: {"state": self.state}, input_box_showing=Mock(), backend=lambda: "claude",
                 data_dir=self.path, model_file=self.path/"model", CLAUDE_PROJECT=self.path, COMPANION_DIR=self.path,
                 WORK_DIR=self.path, CHAT_MODE="cc", USAGE_FILE=self.path/"usage", window_model=Mock(),
                 EFFORT_FILE=self.path/"effort", EFFORT_PENDING=self.path/"pending", tgt=Mock(), live_windows=live,
                 window_of=lambda sid: next((k for k, v in self.windows.items() if v == sid), None),
                 is_window=Mock(), open_side=AsyncMock(), close_side=close_side, side_picks={}, MAX_WINDOWS=5,
                 window_room=lambda n: (n < 5, "", 2000), claude_restart=self.restart)
        self.cx = nyx_cc.register(app, g, x)["codex"]
        self.cx["rpc"].request = AsyncMock(return_value={"data": []})
        self.routes = {route.path: route.endpoint for route in app.routes}

    async def request(self, route, **body):
        return await self.routes["/app/" + route](SimpleNamespace(json=AsyncMock(return_value=body)))

    async def ids(self):
        return [w["sid"] for w in (await self.request("cc/where"))["windows"]]

    async def test_main_with_side_and_reload(self):
        history = self.path / (MAIN + ".jsonl")
        history.write_text('{"type":"user","message":{"role":"user","content":"hello"}}\n')
        await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [SIDE])
        self.mount()
        self.assertEqual(await self.ids(), [SIDE])
        self.assertIn("hello", history.read_text())
        sessions = (await self.request("cc/sessions"))["sessions"]
        self.assertEqual({w["sid"]: w["open"] for w in sessions}, {MAIN: False, SIDE: True})
        await self.request("window/close", sid=SIDE)
        self.assertEqual(await self.ids(), [FRESH])
        self.restart.assert_awaited_once()

    async def test_close_only_tab(self):
        self.windows.pop("second")
        await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [FRESH])

    async def test_busy_and_stale_request(self):
        self.state = "busy"
        with self.assertRaises(HTTPException) as cm:
            await self.request("window/close", sid=MAIN)
        self.assertEqual(cm.exception.status_code, 409)
        self.restart.assert_not_awaited()
        await self.request("window/close", sid=MAIN, confirmed=True)
        with self.assertRaises(HTTPException):
            await self.request("window/close", sid=MAIN, confirmed=True)
        self.restart.assert_awaited_once()

    async def test_failure_keeps_old_tab(self):
        self.restart.side_effect = HTTPException(500, "did not start")
        with self.assertRaises(HTTPException):
            await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [MAIN, SIDE])

    async def test_gpt_on_main(self):
        store = self.path / "gpt_tabs.json"
        store.write_text(json.dumps({"chains": {MAIN: {"segs": [
            {"e": "claude", "sid": MAIN}, {"e": "codex", "sid": THREAD}]}},
            "gpt": {THREAD: {"tab": MAIN, "open": True}}, "pend": {MAIN: "opus"}}))
        self.mount()
        self.assertEqual(self.cx["main_thread"](), THREAD)
        await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [SIDE])
        self.assertIsNone(self.cx["main_thread"]())
        saved = json.loads(store.read_text())
        self.assertFalse(saved["gpt"][THREAD]["open"])
        self.assertIn(MAIN, saved["chains"])
        self.assertNotIn(MAIN, saved["pend"])
        self.cx["rpc"].request.assert_awaited_once_with("thread/unsubscribe", {"threadId": THREAD}, timeout=10)
        with self.assertRaises(HTTPException):
            await self.cx["say"](MAIN, "late send", [])
        self.cx["rpc"].request.assert_awaited_once()

    async def test_incoming_message_shows_the_new_conversation(self):
        await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [SIDE])
        (self.path / (FRESH + ".jsonl")).write_text('{"type":"user","message":{"role":"user","content":"new note"}}\n')
        self.assertEqual(await self.ids(), [FRESH, SIDE])
        self.assertEqual((await self.request("cc/where"))["sid"], FRESH)

    async def test_reuse_standby_for_new_tab(self):
        await self.request("window/close", sid=MAIN)
        self.assertEqual(await self.ids(), [SIDE])
        result = await self.request("cc/sessions/new", alongside=True)
        self.assertEqual(result["sid"], FRESH)
        self.assertEqual(await self.ids(), [FRESH, SIDE])
