"""Run one live, read-only turn against the local Codex daemon."""

import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_history import load_items
from codex_items import item_messages, turn_note
from codex_rpc import CodexError, CodexRPC


async def main():
    rpc = CodexRPC()
    events = asyncio.Queue()
    thread_id = None

    @rpc.on_notification
    def receive(method, params):
        if thread_id and params.get("threadId") == thread_id:
            events.put_nowait((method, params))

    await rpc.start()
    try:
        started = await rpc.request("thread/start", {
            "cwd": "/tmp", "ephemeral": True, "model": "gpt-6-luna",
            "sandbox": "read-only", "approvalPolicy": "never",
        })
        thread_id = started["thread"]["id"]
        print("thread/start", thread_id, started.get("model"))
        counts = Counter()
        positions = {}
        shell_ok = reply = False
        async with asyncio.timeout(120):
            response = await rpc.request("turn/start", {
                "threadId": thread_id, "effort": "low",
                "input": [{"type": "text", "text": "用 shell 跑一下 echo ok，然后用一句话说你看到了什么"}],
            })
            turn_id = response["turn"]["id"]
            while True:
                method, params = await events.get()
                if params.get("turnId", turn_id) != turn_id:
                    continue
                counts[method] += 1
                if method == "turn/completed" and params["turn"]["id"] == turn_id:
                    turn = params["turn"]
                    print(method, turn_note(turn) or turn["status"])
                    break
                if method == "item/agentMessage/delta":
                    print(method, repr(params["delta"]))
                elif method in ("item/started", "item/completed"):
                    item = params["item"]
                    base = positions.setdefault(item["id"], len(positions) * 8)
                    print(method, item["type"], item["id"])
                    if method == "item/completed":
                        ts = datetime.fromtimestamp(params["completedAtMs"] / 1000, timezone.utc).isoformat()
                        for msg in item_messages(item, ts, base):
                            print(json.dumps(msg, ensure_ascii=False))
                            if msg["kind"] == "reply":
                                reply = True
                            if item["type"] == "commandExecution" and msg["kind"] == "result":
                                shell_ok |= not msg["meta"]["error"] and "ok" in msg["text"].splitlines()
        print("notifications", dict(counts))
        try:
            history = await load_items(rpc, thread_id)
        except CodexError as exc:
            print("ephemeral history unavailable", exc.code, exc.message)
        else:
            print("ephemeral history", len(history), "items")
            for i, (item, tid, ts) in enumerate(history):
                print(tid, json.dumps(item_messages(item, ts, i * 8), ensure_ascii=False))
        if turn["status"] != "completed" or not shell_ok or not reply:
            raise SystemExit("Expected a completed turn with successful shell output and a reply")
    finally:
        await rpc.close()


if __name__ == "__main__":
    asyncio.run(main())
