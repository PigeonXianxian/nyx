"""Nyx · GPT tabs: the chat page's tabs run GPT models through Codex as well as Claude through Claude Code.

A GPT tab is a thread in the Codex app-server daemon on this machine (`codex app-server daemon`, the one the Codex desktop
app reaches over SSH), driven from here over its control socket (codex_rpc.py). The page does not need to know which engine
a tab runs: it calls the same routes as for a Claude tab (/app/cc/*, /app/window/*, /app/meter, /app/busy), and those hand a
GPT tab's requests here (owns(sid)).

  The transcript  Codex's items as the page's messages (codex_items.py): what you wrote, its words, its reasoning summaries,
                  each command / edit / tool call with its result folded under it; live, as each item completes.
  Writing         turn/start; mid-turn, turn/steer (it reads the words at its next step, as Claude Code takes typed-ahead).
  Stop            turn/interrupt. Approvals and its questions come as the page's question card, as a Claude box does.
  Model · effort  per tab, sent with the next turn. Mode (ask first / accept edits / plan / auto) as sandbox + approvals.
  Switching       a tab changes engine mid-conversation when a model of the other engine is picked. The tab keeps its id and
                  its transcript reads on across the switch (a divider names the new model); the new engine is handed the
                  conversation: Codex as history (thread/inject_items), Claude Code as its first prompt. Switching back
                  carries on that engine's own earlier session, handed only what was said since. A tab is a chain of at
                  most two sessions, one per engine; when it has a Claude session, that session's id is the tab's id (so
                  every Claude route works as before), else the Codex thread's.
  The main tab    can switch too. While it is on GPT, the app's notes for the companion (the private chat's messages)
                  go to its thread instead of to the Claude window, which stays open and idle; the group chat and the
                  notes about the window itself stay with the window.
  Usage           from the model relay's own records (cpa-usage-keeper's database, read-only): this conversation,
                  today, this week; the upstream account's windows (5 hours, a week: whichever it reports).
                  RELAY_KEEPER_DB, RELAY_KEEPER_KEY_ALIAS; RELAY_CODEX_PLAN names the line in the gauge's head.

Mounted from nyx_cc.register. Part of the Nyx relay, a modified Tidal Echo, GNU AGPL v3.
"""
import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException

import codex_items
from codex_history import load_items
from codex_rpc import CodexError, CodexRPC
from nyx_device import split_mark

KEEPER_DB = os.environ.get("RELAY_KEEPER_DB", "")
KEEPER_ALIAS = os.environ.get("RELAY_KEEPER_KEY_ALIAS", "")
CODEX_PLAN = os.environ.get("RELAY_CODEX_PLAN", "")   # what the gauge's head says after "codex", e.g. the relay's name
USER_TZ = timezone(timedelta(hours=int(os.environ.get("RELAY_USER_UTC_OFFSET", "8"))))   # "today" and "this week" on the person's clock
GPT_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
SWITCH_MARK = "(Nyx · model switch)"   # the first words of a hand-over typed into a window: read back as the divider, not as words of yours
MAX_GPT = max(1, int(os.environ.get("RELAY_MAX_GPT_TABS", "4") or 4))
HANDOVER_CHARS = 16000
# The permission modes, as Codex's sandbox and approvals. auto: it goes ahead inside the sandbox (this machine's files under
# the working folder and /tmp, the network) and a reviewer model decides on anything that would go past it.
MODES = {
    "default": {"approvalPolicy": "untrusted", "sandbox": {"type": "workspaceWrite", "networkAccess": True}, "approvalsReviewer": "user"},
    "acceptEdits": {"approvalPolicy": "on-request", "sandbox": {"type": "workspaceWrite", "networkAccess": True}, "approvalsReviewer": "user"},
    "plan": {"approvalPolicy": "on-request", "sandbox": {"type": "readOnly", "networkAccess": True}, "approvalsReviewer": "user", "plan": True},
    "auto": {"approvalPolicy": "on-request", "sandbox": {"type": "workspaceWrite", "networkAccess": True}, "approvalsReviewer": "auto_review"},
}
# where Codex's mode does other than Claude Code's of the same name, the page says what this one does
MODE_DESC = {"default": "Asks before edits and commands; reading goes ahead.",
             "acceptEdits": "Edits and runs in its sandbox; asks to go outside."}
SANDBOX_NAME = {"workspaceWrite": "workspace-write", "readOnly": "read-only", "dangerFullAccess": "danger-full-access"}


ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")   # a Codex thread's id
TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$")
KEEPER_TZ = timezone(timedelta(hours=int(os.environ.get("RELAY_KEEPER_UTC_OFFSET", "8"))))   # the clock the keeper writes its times in


def cut(text, n):
    """At most n characters; where it was cut, it says how long it was."""
    return text if len(text) <= n else text[:n] + f" … ({len(text)} characters)"


def _id_time(t):
    """When a thread began, from its id (a UUID v7 starts with the time in milliseconds); 0 if it doesn't say."""
    h = str(t or "").replace("-", "")
    try:
        return int(h[:12], 16) / 1000 if len(h) == 32 and h[12] == "7" else 0
    except ValueError:
        return 0


def _epoch(s):
    """An ISO time as the keeper writes it (nanoseconds, Z or an offset) → unix seconds, or None."""
    m = TS_RE.match(str(s or "").strip())
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7]
    tz = m.group(3) or "+00:00"
    try:
        return datetime.fromisoformat(m.group(1) + frac + ("+00:00" if tz == "Z" else tz)).timestamp()
    except ValueError:
        return None


def _keeper_ts(d):
    return d.astimezone(KEEPER_TZ).strftime("%Y-%m-%dT%H:%M:%S") + d.astimezone(KEEPER_TZ).strftime("%z")[:3] + ":" + d.astimezone(KEEPER_TZ).strftime("%z")[3:]


def _iso(t):
    try:
        return datetime.fromtimestamp(float(t), timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def register(app, g, c):
    """c: what nyx_cc.register shares — its read_log, models, window helpers and the page's message helpers."""
    broadcast, now_iso, data_dir = g["broadcast"], g["now_iso"], c["data_dir"]
    WORK_DIR, COMPANION_DIR = Path(c["WORK_DIR"]), Path(c["COMPANION_DIR"])
    store_file = data_dir / "gpt_tabs.json"
    seq_dir = data_dir / "gpt_ids"   # per thread: {item key: its place}, so a thread read again gives each message the id it had
    rpc = CodexRPC(name="nyx", title="Nyx", version="1")

    # ---------------- what is kept: the chains, and each GPT thread's settings ----------------
    # chains: {root: {"segs": [{"e": "claude"|"codex", "sid", "lo", "hi", "off", "model", "at"}]}}
    #   a segment shows its session's messages with lo < id <= hi (hi None: still going), each id moved up by off, so the
    #   ids of a tab grow from one segment to the next; the id off+lo is the divider's.
    # gpt: {thread: {"tab", "model", "effort", "mode", "open", "opened"}}; pend: {root: model} a switch waiting for a quiet moment
    try:
        S = json.loads(store_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        S = {}
    for k in ("chains", "gpt", "pend"):
        S.setdefault(k, {})

    def save():
        tmp = store_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(S, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(store_file)

    def segs(root):
        return (S["chains"].get(root) or {}).get("segs") or []

    def root_of(sid):
        """The tab a session belongs to: its chain's root, or itself."""
        if not sid:
            return sid
        if sid in S["chains"]:
            return sid
        for r, ch in S["chains"].items():
            if any(s["sid"] == sid for s in ch.get("segs") or []):
                return r
        return sid

    def cur(root):
        s = segs(root)
        return s[-1] if s else None

    def member(root, engine):
        return next((s["sid"] for s in reversed(segs(root)) if s["e"] == engine), None)

    def on_gpt(sid):
        """The Codex thread this tab runs now, or None (a Claude tab, or not a tab at all)."""
        r = root_of(sid)
        s = cur(r)
        if s and s["e"] == "codex":
            return s["sid"]
        if not s and sid in S["gpt"]:
            return sid
        return None

    def gpt_tabs():
        """The open GPT tabs: [(root, thread)]."""
        out = []
        for t, v in S["gpt"].items():
            if v.get("open"):
                r = v.get("tab") or t
                if on_gpt(r) == t:
                    out.append((r, t))
        return out

    # ---------------- the threads as they run ----------------
    TH = {}   # thread -> runtime state

    def th(t):
        if t not in TH:
            TH[t] = {"msgs": [], "seq": seq_read(t), "done": set(), "loaded": False, "loading": None, "buf": [], "turn": None,
                     "since": 0.0, "tool": None, "detail": "", "tool_since": 0.0, "q": None, "qq": [], "item_turn": {}, "ctx": None, "items": {},
                     "info": {}, "lock": asyncio.Lock(), "seq_saved": 0}
        return TH[t]

    def seq_read(t):
        try:
            d = json.loads((seq_dir / f"{t}.json").read_text(encoding="utf-8"))
            return {str(k): int(v) for k, v in d.items()} if isinstance(d, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def seq_save(t, T):
        if len(T["seq"]) == T["seq_saved"] or not ID_RE.match(t):
            return
        try:
            seq_dir.mkdir(parents=True, exist_ok=True)
            f = seq_dir / f"{t}.json"
            f.with_suffix(".tmp").write_text(json.dumps(T["seq"]), encoding="utf-8")
            f.with_suffix(".tmp").replace(f)
            T["seq_saved"] = len(T["seq"])
        except OSError as e:
            print(f"[codex] couldn't keep the ids of {t}: {e}")

    def tab_of_thread(t):
        v = S["gpt"].get(t) or {}
        return v.get("tab") or root_of(t)

    def outbox_att(rel, size):
        return c["outbox_att"](rel, size)

    def note_from_channel(body):
        """A message that came in as an app note (<channel …> blocks): its words as the person's, a note for the rest."""
        CH = re.compile(r'<channel source="[^"]*"([^>]*)>\n?(.*?)\n?</channel>', re.S)
        out = []
        for m in CH.finditer(body):
            who = re.search(r'user="([^"]*)"', m.group(1))
            who = who.group(1) if who else "human"
            out.append((who, m.group(2)))
        return out

    def to_msgs(item, ts, base):
        ms = codex_items.item_messages(item, ts, base, att=outbox_att, split_mark=split_mark)
        if item.get("type") == "userMessage" and ms:
            text = ms[0]["text"]
            if text.lstrip().startswith(SWITCH_MARK):   # the hand-over: the divider says it
                return []
            if "<channel " in text:
                out = []
                for k, (who, words) in enumerate(note_from_channel(text)):
                    if who in ("human", ""):
                        body, dev = split_mark(words)
                        out.append({"id": base + k, "ts": ts, "from": "human", "kind": "user", "text": body.strip(), "meta": {"via": "channel", **dev}})
                    else:
                        out.append({"id": base + k, "ts": ts, "from": "ai", "kind": "note", "text": f"{who} · " + words.strip()[:400], "meta": {}})
                return out
        return ms

    def place(T, key):
        """An item's place in its thread (in the order items started), so its messages' ids stay where they were."""
        if key not in T["seq"]:
            T["seq"][key] = len(T["seq"])
        return T["seq"][key] * 8

    def put(T, key, ms):
        """New messages of a thread, kept in id order."""
        if not ms:
            return []
        T["msgs"].extend(ms)
        if len(T["msgs"]) > 1 and T["msgs"][-len(ms) - 1]["id"] > ms[0]["id"]:
            T["msgs"].sort(key=lambda m: m["id"])
        return ms

    async def load(t, resume=True):
        """Subscribe to a thread and read it whole (once; again after the line to Codex was down)."""
        T = th(t)
        if T["loading"]:
            await T["loading"]
            return T
        fut = asyncio.get_running_loop().create_future()
        T["loading"] = fut
        try:
            if resume:
                r = await rpc.request("thread/resume", {"threadId": t, "excludeTurns": True}, timeout=60)
                T["info"] = r.get("thread") or {}
            items = await load_items(rpc, t)
            turns = {}
            try:
                turns = await turn_notes(t)
            except CodexError:
                pass
            T["msgs"], T["done"] = [], set()   # the ids stay as they were (seq), in the order they were first seen
            last_turn = None
            for item, turn_id, ts in items:
                if last_turn and turn_id != last_turn and turns.get(last_turn) and "turn:" + last_turn not in T["done"]:
                    k = "turn:" + last_turn
                    put(T, k, [{"id": place(T, k), "ts": ts, "from": "ai", "kind": "note", "text": turns[last_turn], "meta": {}}])
                    T["done"].add(k)
                last_turn = turn_id
                if item.get("type") in ("commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"):
                    T["items"][item.get("id")] = item
                    T["item_turn"][item.get("id")] = turn_id
                key = item.get("id") or f"{turn_id}:{len(T['seq'])}"
                put(T, key, to_msgs(item, ts, place(T, key)))
                T["done"].add(key)
            for tid, n in turns.items():   # notes of turns not placed yet (the last one, or one whose items came back late)
                k = "turn:" + tid
                if tid != "_active" and tid != turns.get("_active") and k not in T["done"]:
                    put(T, k, [{"id": place(T, k), "ts": now_iso(), "from": "ai", "kind": "note", "text": n, "meta": {}}])
                    T["done"].add(k)
            T["turn"] = turns.get("_active")
            T["since"] = T["since"] or (time.time() if T["turn"] else 0)
            T["loaded"] = True
            seq_save(t, T)
            while T["buf"]:   # what came while it was being read, in order; what comes meanwhile waits in a fresh list
                buf, T["buf"] = T["buf"], []
                for method, p in buf:
                    await apply_event(t, T, method, p)
        finally:
            T["loading"] = None
            if not T["loaded"]:
                T["buf"] = []
            fut.set_result(True)
        return T

    async def turn_notes(t):
        """{turn id: its note (failed, interrupted)}, and "_active": the turn still running, if one is."""
        out, cursor = {}, None
        while True:
            p = {"threadId": t, "sortDirection": "asc", "limit": 100, "itemsView": "notLoaded"}
            if cursor:
                p["cursor"] = cursor
            page = await rpc.request("thread/turns/list", p)
            for turn in page.get("data") or []:
                n = codex_items.turn_note(turn)
                if n:
                    out[turn["id"]] = n
                if turn.get("status") == "inProgress":
                    out["_active"] = turn["id"]
            cursor = page.get("nextCursor")
            if not cursor:
                return out

    async def emit(t, ms):
        if not ms:
            return
        r = tab_of_thread(t)
        s = cur(r)
        if not s or s["e"] != "codex" or s["sid"] != t:   # not the segment on show
            return
        out = [dict(m, id=m["id"] + s["off"]) for m in ms if m["id"] > s["lo"]]
        if out:
            await broadcast(g["app_subs"], {"type": "cc", "sid": r, "main": r == main_sid(), "messages": out})
            said = [m for m in out if m["kind"] == "reply"]
            if said and not g["app_subs"]:
                try:
                    await g["push_to_all"](g["notification_from_message"]({"id": said[-1]["id"], "ts": said[-1]["ts"], "text": said[-1]["text"]}))
                except Exception:
                    pass

    TOOLS = {"commandExecution": "Shell", "fileChange": "Edit", "mcpToolCall": "Tool", "dynamicToolCall": "Tool",
             "webSearch": "Web search", "collabAgentToolCall": "Agent", "subAgentActivity": "Agent", "imageView": "View image",
             "imageGeneration": "Image"}

    async def on_event(method, p):
        t = p.get("threadId") if isinstance(p, dict) else None
        if not t or t not in TH:
            return
        T = TH[t]
        if T["loading"]:   # being read: kept for load() to play once it has the history
            T["buf"].append((method, p))
            return
        if T["loaded"]:
            await apply_event(t, T, method, p)

    async def apply_event(t, T, method, p):
        r = tab_of_thread(t)
        if method == "item/started":
            item = p.get("item") or {}
            key = item.get("id")
            if key:
                place(T, key)
            if key and item.get("type") in ("commandExecution", "fileChange"):   # what an approval card asks about
                T["items"][key] = item
                T["item_turn"][key] = p.get("turnId")
            if item.get("type") in TOOLS:
                T["tool"], T["tool_since"] = TOOLS[item["type"]], time.time()
                T["detail"] = codex_items._line(item.get("command") or item.get("query") or item.get("tool") or "", 60)
        elif method == "item/completed":
            item = p.get("item") or {}
            key = item.get("id") or f"{p.get('turnId')}:{len(T['seq'])}"
            if key in T["done"]:
                return
            T["done"].add(key)
            if item.get("type") in ("commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"):
                T["items"][key] = item
            if item.get("type") in TOOLS:
                T["tool"] = None
            ms = to_msgs(item, now_iso(), place(T, key))
            await emit(t, put(T, key, ms))
        elif method == "turn/started":
            T["turn"], T["since"] = ((p.get("turn") or {}).get("id")), time.time()
            await broadcast(g["app_subs"], {"type": "typing", "active": True, "sid": r})
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            T["turn"], T["tool"], T["ran"] = None, None, None
            for Q in list(T["qq"]):   # what it was asking went with the turn (stopped mid-question)
                if not Q["fut"].done():
                    Q["fut"].set_result(no_answer(Q))
            n = codex_items.turn_note(turn)
            if n:
                k = "turn:" + str(turn.get("id"))
                if k not in T["done"]:
                    T["done"].add(k)
                    await emit(t, put(T, k, [{"id": place(T, k), "ts": now_iso(), "from": "ai", "kind": "note", "text": n, "meta": {}}]))
            seq_save(t, T)
            await broadcast(g["app_subs"], {"type": "typing", "active": False, "sid": r})
            if S["pend"].get(r):   # a switch picked mid-turn
                asyncio.get_running_loop().create_task(run_pending(r))
        elif method == "thread/tokenUsage/updated":
            u = p.get("tokenUsage") or {}
            last = u.get("last") or {}
            T["ctx"] = {"used": int(last.get("inputTokens") or 0) + int(last.get("outputTokens") or 0),
                        "size": u.get("modelContextWindow"), "total": u.get("total") or {}}
        elif method == "thread/name/updated":
            T["info"]["name"] = p.get("threadName") or p.get("name")

    rpc.on_notification(on_event)

    async def reconnected():
        """The line to Codex is (back) up: every open GPT tab subscribes again and reads on from where it was."""
        await models_refresh()
        for r, t in gpt_tabs():
            try:
                T = th(t)
                before = {m["id"] for m in T["msgs"]}
                T["loaded"] = False
                await load(t)
                new = [m for m in T["msgs"] if m["id"] not in before]
                await emit(t, new)
            except CodexError as e:
                print(f"[codex] couldn't resume {t}: {e.message}")
    rpc.on_connect(reconnected)

    # ---------------- questions: approvals and its own questions, as the page's question card ----------------
    DECISION = {"accept": "Yes", "acceptForSession": "Yes, and don’t ask again this session",
                "decline": "No, and tell it what to do instead", "cancel": "No, and stop"}

    def label_of(d):
        if isinstance(d, str):
            return DECISION.get(d, d)
        if isinstance(d, dict):
            if "acceptWithExecpolicyAmendment" in d:
                cmd = " ".join((d["acceptWithExecpolicyAmendment"] or {}).get("execpolicy_amendment") or [])
                return "Yes, and always allow `" + cmd[:60] + "`"
            k = next(iter(d), "")
            return k
        return str(d)

    async def ask(kind, p):
        t = p.get("threadId")
        if t not in TH:
            raise CodexError(-32601, "not a thread this page shows")
        T, r = TH[t], tab_of_thread(t)
        text, options, answers = [], [], None
        if kind == "command":
            if p.get("reason"):
                text.append({"t": str(p["reason"])})
            text.append({"t": "Run this command?"})
            text.append({"t": "`" + cut(str(p.get("command") or ""), 4000) + "`"})
            if p.get("cwd"):
                text.append({"t": "in " + str(p["cwd"])})
            ds = p.get("availableDecisions") or ["accept", "acceptForSession", "decline", "cancel"]
            options = [{"n": i + 1, "label": label_of(d), "on": i == 0, "own": d == "decline", "d": d} for i, d in enumerate(ds)]
        elif kind == "edit":
            item = T["items"].get(p.get("itemId")) or {}
            files = [ch.get("path") for ch in item.get("changes") or [] if ch.get("path")]
            text.append({"t": str(p.get("reason") or "Make these edits?")})
            for f in files[:12]:
                text.append({"t": "`" + f + "`"})
            if len(files) > 12:
                text.append({"t": f"and {len(files) - 12} more"})
            if p.get("grantRoot"):
                text.append({"t": "and write under `" + str(p["grantRoot"]) + "` from now on"})
            ds = ["accept", "acceptForSession", "decline", "cancel"]
            options = [{"n": i + 1, "label": label_of(d), "on": i == 0, "own": d == "decline", "d": d} for i, d in enumerate(ds)]
        elif kind == "permissions":
            text.append({"t": str(p.get("reason") or "It asks for more access")})
            text.append({"t": "`" + cut(json.dumps(p.get("permissions") or {}, ensure_ascii=False), 4000) + "`"})
            options = [{"n": 1, "label": "Allow for this turn", "on": True, "d": {"permissions": p.get("permissions") or {}, "scope": "turn"}},
                       {"n": 2, "label": "Allow for this conversation", "d": {"permissions": p.get("permissions") or {}, "scope": "session"}},
                       {"n": 3, "label": "No", "d": {"permissions": {}, "scope": "turn"}}]
        elif kind == "input":
            answers = {}
        fut = asyncio.get_running_loop().create_future()
        qs = list(p.get("questions") or []) if kind == "input" else []

        def card():
            if kind == "input":
                q = qs[len(answers)]
                lines = ([{"t": "**" + q["header"] + "**"}] if q.get("header") else []) + [{"t": str(q.get("question") or "")}]
                opts = [{"n": i + 1, "label": o.get("label") or "", "desc": o.get("description") or "", "on": i == 0, "d": o.get("label")}
                        for i, o in enumerate(q.get("options") or [])]
                if q.get("isOther") or q.get("isSecret") or not opts:
                    opts.append({"n": len(opts) + 1, "label": "Type something.", "own": True, "d": None})
                return lines, opts
            return text, options

        sig = f"{kind}:{p.get('itemId')}:{p.get('approvalId') or ''}:{len(answers or {})}"
        Q = {"kind": kind, "p": p, "fut": fut, "card": card, "answers": answers, "qs": qs, "sig": sig}
        T["qq"].append(Q)   # more than one at a time (tools run side by side): shown one after another
        if not T["q"]:
            T["q"] = Q
        await tell(r, t)
        try:
            return await fut
        finally:
            T["qq"] = [x for x in T["qq"] if x is not Q]
            if T["q"] is Q:
                T["q"] = T["qq"][0] if T["qq"] else None
            await tell(r, t)

    def no_answer(Q):
        if Q["kind"] == "input":
            return {"answers": {}}
        if Q["kind"] == "permissions":
            return {"permissions": {}, "scope": "turn"}
        return {"decision": "cancel"}

    def q_view(t):
        T = TH.get(t)
        if not T or not T["q"]:
            return None
        Q = T["q"]
        lines, opts = Q["card"]()
        return {"sig": Q["sig"], "text": lines, "options": [{k: v for k, v in o.items() if k != "d"} for o in opts], "keys": ["Escape"],
                "hint": "Esc to cancel", "head": "GPT asks"}

    async def tell(r, t):
        await broadcast(g["app_subs"], {"type": "cc_question", "sid": r, "q": q_view(t), "held": []})

    for method, kind in (("item/commandExecution/requestApproval", "command"), ("item/fileChange/requestApproval", "edit"),
                         ("item/permissions/requestApproval", "permissions"), ("item/tool/requestUserInput", "input")):
        rpc.on_request(method, (lambda k: (lambda p: ask(k, p)))(kind))

    async def answer(sid, b):
        t = on_gpt(sid)
        T = TH.get(t) if t else None
        if not T or not T["q"]:
            raise HTTPException(status_code=409, detail="there's no question up any more")
        Q = T["q"]
        if b.get("sig") and b["sig"] != Q["sig"]:
            raise HTTPException(status_code=409, detail="the question has changed; look again")
        lines, opts = Q["card"]()
        if b.get("key") == "Escape":
            Q["fut"].set_result(no_answer(Q))
            return {"ok": True, "q": None}
        o = next((o for o in opts if o["n"] == int(b.get("pick") or 0)), None)
        if not o:
            raise HTTPException(status_code=400, detail="no such choice")
        words = str(b.get("text") or "").strip()
        if Q["kind"] == "input":
            q = Q["qs"][len(Q["answers"])]
            Q["answers"][q["id"]] = {"answers": [words if o.get("own") else o["d"]]}
            if len(Q["answers"]) < len(Q["qs"]):   # the next question
                Q["sig"] = Q["sig"].rsplit(":", 1)[0] + f":{len(Q['answers'])}"
                await tell(tab_of_thread(t), t)
                return {"ok": True, "q": q_view(t)}
            Q["fut"].set_result({"answers": Q["answers"]})
        elif Q["kind"] == "permissions":
            Q["fut"].set_result(o["d"])
        else:
            Q["fut"].set_result({"decision": o["d"]})
            if o.get("own") and words:   # what to do instead: it reads it at its next step
                asyncio.get_running_loop().create_task(say(sid, words, []))
        return {"ok": True, "q": None}

    # ---------------- the models Codex offers ----------------
    MODELS = {"list": [], "at": 0.0}

    async def models_refresh(force=False):
        if not force and MODELS["list"] and time.time() - MODELS["at"] < 1800:
            return MODELS["list"]
        try:
            r = await rpc.request("model/list", {}, timeout=20)
        except CodexError:
            return MODELS["list"]
        out = []
        for i, m in enumerate(x for x in r.get("data") or [] if not x.get("hidden")):
            mid = str(m.get("id") or m.get("model") or "")
            if not mid:
                continue
            out.append({"id": mid, "model": mid, "name": m.get("displayName") or mid, "desc": m.get("description") or "",
                        "efforts": [e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or [] if e.get("reasoningEffort") in GPT_LEVELS],
                        "default_effort": m.get("defaultReasoningEffort"), "engine": "codex", "more": i >= 4, "default": bool(m.get("isDefault"))})
        if out:
            MODELS.update(list=out, at=time.time())
        return MODELS["list"]

    def gpt_model(mid):
        return next((m for m in MODELS["list"] if m["id"] == mid), None)

    def is_gpt(mid):
        return bool(gpt_model(mid)) or bool(re.match(r"^gpt-", str(mid or "")))

    def default_model():
        m = next((m for m in MODELS["list"] if m.get("default")), None) or (MODELS["list"][0] if MODELS["list"] else None)
        return m["id"] if m else "gpt-6.3-astra"

    def name_of(mid):
        m = gpt_model(mid)
        if m:
            return m["name"]
        cm = next((x for x in c["models"]() if x["id"] == mid or x.get("model") == mid), None)
        return (cm or {}).get("name") or mid

    # ---------------- what a GPT window is told: the same persona and rules as a Claude window ----------------
    def instructions(model):
        def read(p):
            try:
                return Path(p).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        human = g.get("HUMAN_NAME", "the person")
        persona = read(COMPANION_DIR / "CLAUDE.md")
        persona = re.sub(r"^You are Claude\b", f"You are {name_of(model)} (a GPT model, running in Codex)", persona)
        parts = [persona,
                 f"How this window is reached: {human} reads this whole conversation on the Nyx web page, in a tab that can switch "
                 f"between Claude and GPT models mid-conversation; what they write there arrives as an ordinary message, and your "
                 f"ordinary replies are what they read, so just answer normally in text. Messages wrapped in <channel> tags are "
                 f"automatic notes from the app (the group chat, the context line); answer them in text too. When the result of a "
                 f"task is a file, give it to them with the shell command `nyx-hand-over <absolute path> --note \"a line to go with it\"` "
                 f"(it becomes a card in the chat they can download; pictures are previewed); never ask them to fetch it from this "
                 f"machine, and don't paste a file's contents instead. The reply tool and hand_over tool mentioned above belong to "
                 f"Claude Code windows; you don't have them."]
        glob = read(Path.home() / ".claude" / "CLAUDE.md")
        if glob:
            parts.append("The machine's standing instructions (the ones the Claude Code windows here get), which you follow too:\n\n" + glob)
        mem_dir = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(WORK_DIR)) / "memory"
        idx = read(mem_dir / "MEMORY.md")
        if idx:
            parts.append(f"The working memory shared with the Claude windows lives in {mem_dir}: one fact per .md file, and an index, "
                         f"MEMORY.md, one line per file. Here is the index as it stood when this window opened. Read a file before you "
                         f"act on something it covers; when you learn something worth keeping across windows (a decision, a correction, "
                         f"how something works here), write or update its file there and its index line, the way the existing ones are "
                         f"written. Never save a password, token or key.\n\n" + idx)
        kf = c.get("KEYS_FILE")
        if kf:
            parts.append(f"API keys the user saved from the app are in {kf} (NAME='value' lines; it may change while you run). When a "
                         f"command needs one, load the file inside that same command: set -a; . {kf}; set +a; your-command ... $NAME. To "
                         f"see which names exist: grep -oE '^[A-Z_][A-Z0-9_]*' {kf}. Never print, echo, cat or log the values, and never "
                         f"paste them into the chat.")
        return "\n\n".join(p for p in parts if p)

    def mode_of(t):
        md = (S["gpt"].get(t) or {}).get("mode") or "auto"
        return md if md in MODES else "auto"

    async def start_thread(model, effort, mode):
        md = MODES[mode]
        r = await rpc.request("thread/start", {
            "cwd": str(WORK_DIR), "model": model, "developerInstructions": instructions(model),
            "sandbox": SANDBOX_NAME[md["sandbox"]["type"]], "approvalPolicy": md["approvalPolicy"],
            "approvalsReviewer": md["approvalsReviewer"], "threadSource": "nyx", "serviceName": "nyx",
            "config": {"model_reasoning_effort": effort} if effort else None}, timeout=60)
        t = r["thread"]["id"]
        T = th(t)
        T["info"], T["loaded"] = r["thread"], True
        return t

    async def ensure(t):
        T = th(t)
        if not T["loaded"]:
            await load(t)
        return T

    # ---------------- what you write ----------------
    async def say(sid, text, atts):
        t = on_gpt(sid)
        if not t or not (S["gpt"].get(t) or {}).get("open"):
            raise HTTPException(status_code=404, detail="that GPT tab is closed")
        T = await ensure(t)
        v = S["gpt"].setdefault(t, {"tab": root_of(sid), "open": True})
        inp = [{"type": "text", "text": text}] + [{"type": "localImage", "path": p} for p in atts]
        if T["turn"]:
            try:
                await rpc.request("turn/steer", {"threadId": t, "expectedTurnId": T["turn"], "input": inp}, timeout=30)
                return {"ok": True, "queued": True}
            except CodexError as e:
                if e.code == -32001:   # no answer in time: it may well have gone in
                    raise HTTPException(status_code=504, detail="it may have gone in — look before sending it again")
                for _ in range(20):   # refused: if it is because the turn has just ended, the words start a turn of their own
                    if not T["turn"]:
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise HTTPException(status_code=502, detail="Codex said: " + e.message[:200])
        md_id = mode_of(t)
        md = MODES[md_id]
        p = {"threadId": t, "input": inp, "model": v.get("model") or default_model(), "summary": "auto",
             "approvalPolicy": md["approvalPolicy"], "approvalsReviewer": md["approvalsReviewer"], "sandboxPolicy": md["sandbox"]}
        p["effort"] = v.get("effort") or (gpt_model(p["model"]) or {}).get("default_effort") or "medium"
        p["collaborationMode"] = {"mode": "plan" if md.get("plan") else "default",
                                  "settings": {"model": p["model"], "reasoning_effort": p["effort"], "developer_instructions": None}}
        try:
            r = await rpc.request("turn/start", p, timeout=60)
        except CodexError as e:
            if "collaboration" in e.message.lower() or e.code == -32602:
                p.pop("collaborationMode", None)
                r = await rpc.request("turn/start", p, timeout=60)
            else:
                raise HTTPException(status_code=502, detail="Codex said: " + e.message[:200])
        T["turn"], T["since"] = (r.get("turn") or {}).get("id") or T["turn"], time.time()
        T["ran"] = {"model": p["model"], "effort": p["effort"], "mode": md_id}
        await broadcast(g["app_subs"], {"type": "typing", "active": True, "sid": root_of(sid)})
        return {"ok": True, "queued": False}

    async def stop(sid):
        t = on_gpt(sid)
        T = TH.get(t) if t else None
        if not T or not T["turn"]:
            return {"ok": True, "stopped": False, "state": "idle"}
        turn = T["turn"]
        try:
            await rpc.request("turn/interrupt", {"threadId": t, "turnId": turn}, timeout=20)
        except CodexError as e:
            raise HTTPException(status_code=502, detail="Codex said: " + e.message[:200])
        await end_commands(t, T, turn)
        for _ in range(20):
            await asyncio.sleep(0.4)
            if not T["turn"]:
                break
        return {"ok": True, "stopped": not T["turn"], "state": "busy" if T["turn"] else "idle"}

    async def end_commands(t, T, turn=None):
        """Stopping a turn stops the commands it began, as Esc does in Claude Code (Codex would keep a long one going as a
        background terminal); closing the tab (turn None) stops all of them. False if one is left running."""
        try:
            if turn is None:
                await rpc.request("thread/backgroundTerminals/clean", {"threadId": t}, timeout=20)
                return True
            got = await rpc.request("thread/backgroundTerminals/list", {"threadId": t}, timeout=20)
        except CodexError as e:
            print(f"[codex] the commands of {t[:8]} didn't stop: {e.message[:120]}")
            return False
        ok = True
        for x in got.get("data") or []:
            if T["item_turn"].get(x.get("itemId")) == turn:
                try:
                    await rpc.request("thread/backgroundTerminals/terminate", {"threadId": t, "processId": x["processId"]}, timeout=20)
                except CodexError as e:
                    ok = False
                    print(f"[codex] a command of {t[:8]} didn't stop: {e.message[:120]}")
        return ok

    async def compact(sid):
        t = on_gpt(sid)
        if not t:
            raise HTTPException(status_code=404, detail="not a GPT tab")
        if TH.get(t, {}).get("turn"):
            raise HTTPException(status_code=409, detail="busy")
        await ensure(t)
        try:
            await rpc.request("thread/compact/start", {"threadId": t}, timeout=30)
        except CodexError as e:
            raise HTTPException(status_code=502, detail="Codex said: " + e.message[:200])
        return {"ok": True, "applied": True, "started": True}

    # ---------------- the transcript of a tab: its segments, one after the other ----------------
    def seg_msgs(s):
        if s["e"] == "claude":
            L = c["read_log"](s["sid"])
            return (L or {}).get("msgs") or []
        return (TH.get(s["sid"]) or {}).get("msgs") or []

    def divider(prev, s):
        return {"id": s["off"] + s["lo"], "ts": _iso(s.get("at")) or now_iso(), "from": "ai", "kind": "note",
                "text": s.get("name") or name_of(s.get("model") or ""), "meta": {"switch": True, "engine": s["e"], "model": s.get("model"),
                                                                                "was": (prev.get("name") or name_of(prev.get("model") or "")) if prev else ""}}

    def composed(root):
        out, prev = [], None
        for i, s in enumerate(segs(root)):
            if i:
                out.append(divider(prev, s))
            for m in seg_msgs(s):
                if m["id"] <= s["lo"] or (s["hi"] is not None and m["id"] > s["hi"]) or (m.get("meta") or {}).get("handover"):
                    continue
                out.append(dict(m, id=m["id"] + s["off"]))
            prev = s
        return out

    def chained(sid):
        return bool(sid) and (sid in S["chains"] or root_of(sid) != sid)

    async def log(sid, after=-1, before=0, tail=200):
        r = root_of(sid)
        t = on_gpt(r)
        if t:
            try:
                if (S["gpt"].get(t) or {}).get("open"):
                    await ensure(t)
                elif not th(t)["loaded"]:
                    await load(t, resume=False)
            except CodexError as e:
                raise HTTPException(status_code=404 if e.code in (-32600, -32602) else 502, detail="Codex said: " + e.message[:200])
        elif not segs(r):   # an earlier GPT conversation, opened from Sessions to read
            try:
                if not th(r)["loaded"]:
                    await load(r, resume=False)
            except CodexError as e:
                TH.pop(r, None)
                raise HTTPException(status_code=404, detail="no such conversation: " + e.message[:120])
            t = r
        for s in segs(r):   # an earlier GPT part of a chain on Claude now: read it once
            if s["e"] == "codex" and not (TH.get(s["sid"]) or {}).get("loaded"):
                try:
                    th(s["sid"])
                    await load(s["sid"], resume=False)
                except CodexError:
                    pass
        ms = await asyncio.to_thread(composed, r) if segs(r) else list((TH.get(t) or {}).get("msgs") or [])
        tail = max(1, min(int(tail), 1000))
        if after >= 0:
            out = [m for m in ms if m["id"] > after]
        elif before:
            out = [m for m in ms if m["id"] < before][-tail:]
        else:
            out = ms[-tail:]
        more = bool(out) and bool(ms) and ms[0]["id"] < out[0]["id"]
        live = (t is not None and any(x == t for _, x in gpt_tabs())) or bool(await asyncio.to_thread(c["window_of"], r))
        return {"sid": r, "messages": out, "live": live, "main": r == main_sid(), "elsewhere": None, "more": more,
                "readonly": False, "title": title(r), "engine": "codex" if t else "claude"}

    def claude_event(sid, ms):
        """New messages of a Claude window, as the page's tab sees them: (tab, messages) — moved up by its segment's offset
        in a chain, none while the chain is on GPT."""
        r = root_of(sid)
        if r not in S["chains"]:
            return sid, ms
        s = cur(r)
        if not s or s["e"] != "claude" or s["sid"] != sid:
            return r, []
        return r, [dict(m, id=m["id"] + s["off"]) for m in ms if m["id"] > s["lo"] and not (m.get("meta") or {}).get("handover")]

    # ---------------- switching engine ----------------
    def hand_text(root, since_seg_of_engine, target):
        """The conversation so far (or since the target engine last had it), for the engine taking over: what the two of you
        said, the newest kept when it's long, and where the whole record is."""
        ss = segs(root)
        last = max((i for i, s in enumerate(ss) if s["e"] == since_seg_of_engine), default=-1)
        lines, used = [], 0
        human = g.get("HUMAN_NAME", "them")
        msgs = []
        for i, s in enumerate(ss):
            if i <= last:
                continue
            nm = name_of(s.get("model") or "") or ("Claude" if s["e"] == "claude" else "GPT")
            for m in seg_msgs(s):
                if m["id"] <= s["lo"] or (s["hi"] is not None and m["id"] > s["hi"]) or m["kind"] not in ("user", "reply"):
                    continue
                msgs.append((m.get("ts") or "", human if m["kind"] == "user" else nm, m["text"]))
        for ts, who, text in reversed(msgs):
            line = f"[{str(ts)[5:16].replace('T', ' ')}] {who}: {text.strip()}"
            if used + len(line) > HANDOVER_CHARS and lines:
                lines.append("… (earlier messages left out; the full record is below)")
                break
            lines.append(line)
            used += len(line) + 1
        lines.reverse()
        where = []
        for s in ss:
            if s["e"] == "claude":
                f = c["session_file"](s["sid"])
                if f:
                    where.append(f"Claude Code session {s['sid']}: {f}")
            else:
                p = (TH.get(s["sid"]) or {}).get("info", {}).get("path")
                where.append(f"Codex thread {s['sid']}" + (f": {p}" if p else ""))
        was = ", ".join(dict.fromkeys(name_of(s.get("model") or "") for s in ss if s["e"] != ("codex" if is_gpt(target) else "claude"))) or "another model"
        head = (f"{SWITCH_MARK} {human} switched this tab of the Nyx page to you ({name_of(target)}) in the middle of the conversation; "
                f"until now it was with {was}. Below is what was said since you last had it, word for word (tool calls and "
                f"thinking left out), so you can carry on where it left off; the full records are listed at the end if you need "
                f"more. Don't answer this note; answer {human}'s next message.")
        where = list(dict.fromkeys(where))   # a session gone back to more than once is one record
        return head + "\n\n" + "\n".join(lines) + ("\n\nFull records:\n" + "\n".join(where) if where else "")

    sw_lock = asyncio.Lock()
    TAB_LOCKS = {}

    def tab_lock(sid):
        """One tab, one thing at a time: what you send to it and a change of its engine wait for each other (a message
        never lands in the side that is being left). Keyed by the tab's id as it is when taken."""
        r = root_of(sid or main_sid()) or ""
        return TAB_LOCKS.setdefault(r, asyncio.Lock())

    def unpend(sid):
        if S["pend"].pop(root_of(sid), None):
            save()

    async def switch(sid, target, effort=None):
        """The tab on sid goes on with a model of the other engine. Raises HTTPException where it can't."""
        async with sw_lock:
            r = root_of(sid)
            async with tab_lock(r):
                return await switch_now(r, target, effort)

    async def switch_now(r, target, effort):
        ss = segs(r)
        going_gpt = is_gpt(target)
        if not ss:   # a plain Claude tab until now: it becomes a chain of one
            if going_gpt:
                m0 = await asyncio.to_thread(c["model_of"], r)
                ss = S["chains"].setdefault(r, {"segs": [{"e": "claude", "sid": r, "lo": -1, "hi": None, "off": 0,
                                                         "model": m0, "name": name_of(m0 or ""), "at": time.time()}]})["segs"]
            else:
                raise HTTPException(status_code=400, detail="already on Claude")
        s = ss[-1]
        if (s["e"] == "codex") == going_gpt:
            raise HTTPException(status_code=400, detail="same engine")

        async def end_here():   # where the segment on show ends: only once the other side is ready (a switch that fails changes nothing)
            ms = await asyncio.to_thread(seg_msgs, s)
            s["hi"] = max([m["id"] for m in ms if m["id"] > s["lo"]], default=s["lo"])
            return s["hi"] + s["off"]
        if going_gpt:
            t = member(r, "codex")
            text = await asyncio.to_thread(hand_text, r, "codex", target)
            v = S["gpt"].get(t) or {}
            if t:
                T = th(t)
                T["loaded"] = False
                await load(t)
                lo = max([m["id"] for m in T["msgs"]], default=-1)
            else:
                t = await start_thread(target, effort or v.get("effort"), "auto")
                lo = -1
            if not effort:   # the effort the tab had on Claude, where this model has that level; else the thread's own
                e0 = await asyncio.to_thread(c["effort_of"], r)
                effort = e0 if e0 in ((gpt_model(target) or {}).get("efforts") or []) else v.get("effort")
            await rpc.request("thread/inject_items", {"threadId": t, "items": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}]}, timeout=60)
            md0 = v.get("mode") or await asyncio.to_thread(c["mode_of"], r) or "auto"
            top = await end_here()
            ss.append({"e": "codex", "sid": t, "lo": lo, "hi": None, "off": top + 1 - lo + 1, "model": target, "name": name_of(target), "at": time.time()})
            S["gpt"][t] = {**v, "tab": r, "model": target, "open": True, "opened": v.get("opened") or time.time(),
                           "effort": effort or v.get("effort"), "mode": md0 if md0 in MODES else "auto"}
            save()
            if r != main_sid():   # its Claude window is let go (the session stays, to come back to)
                try:
                    await c["close_side"](r)
                except HTTPException:
                    pass
        else:
            a = member(r, "claude")
            text = await asyncio.to_thread(hand_text, r, "claude", target)
            if a:
                name = await asyncio.to_thread(c["window_of"], a)
                if not name:
                    name, now = await c["open_side"](a)
                    if now and now != a:
                        raise HTTPException(status_code=500, detail="the window opened another session")
                lo = next((x["hi"] for x in reversed(ss) if x["e"] == "claude" and x["hi"] is not None), -1)
            else:   # born on GPT: a Claude window opens for it, and the tab takes its id
                name, a = await c["open_side"]("")
                lo = -1
            top = await end_here()
            ss.append({"e": "claude", "sid": a, "lo": lo, "hi": None, "off": top + 1 - lo + 1, "model": target, "name": name_of(target), "at": time.time()})
            if r != a:   # the tab's id becomes the Claude session's (every Claude route keys on it)
                was = title(r)   # and keeps its name (else Claude Code names it after the hand-over it is given first)
                S["chains"][a] = S["chains"].pop(r)
                for v in S["gpt"].values():
                    if v.get("tab") == r:
                        v["tab"] = a
                c["move_meta"](r, a)
                if was and not (c["meta_items"]().get(a) or {}).get("title"):
                    c["set_title"](a, was)
                await broadcast(g["app_subs"], {"type": "cc_moved", "from": r, "to": a})
                r = a
            for t2, v in S["gpt"].items():
                if v.get("tab") == r:
                    v["open"] = False
            save()
            c["prefix"][r] = text
            e1 = next((S["gpt"][x["sid"]].get("effort") for x in reversed(ss) if x["e"] == "codex" and x["sid"] in S["gpt"]), None)
            asyncio.get_running_loop().create_task(c["claude_model"](name, target, e1))
        await broadcast(g["app_subs"], {"type": "cc_switch", "sid": r, "engine": "codex" if going_gpt else "claude", "model": target})
        return {"ok": True, "sid": r, "engine": "codex" if going_gpt else "claude", "model": target}

    async def run_pending(r):
        target = S["pend"].pop(r, None)
        save()
        if target:
            try:
                await switch(r, target)
            except HTTPException as e:
                await c["say"](f"didn’t switch to {name_of(target)}: {e.detail}", sid=r)

    async def pending_watch():
        """A switch picked on a Claude tab mid-turn goes once that window is quiet (a GPT tab's waits for turn/completed)."""
        while True:
            await asyncio.sleep(3)
            for r in list(S["pend"]):
                if on_gpt(r):
                    continue
                try:
                    if await c["ready"](r):
                        await run_pending(r)
                except HTTPException:
                    continue
                except Exception:
                    continue

    # ---------------- picks: model, effort, mode ----------------
    async def set_model(sid, mid, effort=None):
        r = root_of(sid)
        t = on_gpt(r)
        await models_refresh()
        if t:
            if is_gpt(mid):
                S["pend"].pop(r, None)
                v = S["gpt"].setdefault(t, {"tab": r, "open": True})
                v["model"] = mid
                m = gpt_model(mid) or {}
                if v.get("effort") and m.get("efforts") and v["effort"] not in m["efforts"]:
                    v["effort"] = m.get("default_effort")
                save()
                return {"ok": True, "model": mid, "confirmed": True, "pending": running(t, "model", mid)}
            if TH.get(t, {}).get("turn"):
                S["pend"][r] = mid
                save()
                return {"ok": True, "pending": True, "model": mid}
            return await switch(r, mid)
        # a Claude tab, and a GPT model was picked
        if not await c["ready"](r):
            S["pend"][r] = mid
            save()
            return {"ok": True, "pending": True, "model": mid}
        return await switch(r, mid, effort)

    def set_effort(sid, lv):
        t = on_gpt(sid)
        v = S["gpt"].setdefault(t, {"tab": root_of(sid), "open": True})
        m = gpt_model(v.get("model") or default_model()) or {}
        if lv not in (m.get("efforts") or GPT_LEVELS):
            raise HTTPException(status_code=400, detail="that model's efforts are " + ", ".join(m.get("efforts") or GPT_LEVELS))
        v["effort"] = lv
        save()
        return {"ok": True, "level": lv, "confirmed": True, "pending": running(t, "effort", lv)}

    def set_mode(sid, md):
        if md not in MODES:
            raise HTTPException(status_code=400, detail="mode is one of " + ", ".join(MODES))
        t = on_gpt(sid)
        S["gpt"].setdefault(t, {"tab": root_of(sid), "open": True})["mode"] = md
        save()
        return {"ok": True, "mode": md, "pending": running(t, "mode", md)}

    def running(t, k, now):
        """A turn under way keeps the model, effort and permissions it started with (Codex takes them per turn): what is
        picked meanwhile is for the next one. True when that is so."""
        T = TH.get(t) or {}
        if not T.get("turn"):
            return False
        was = (T.get("ran") or {}).get(k)
        return was is None or was != now   # a turn begun before a restart: what it has isn't known, so it can't be this

    # ---------------- tabs ----------------
    def main_sid():
        return c["main_sid"]()

    def title(r):
        it = c["meta_items"]().get(r) or {}
        if it.get("title"):
            return it["title"]
        t = member(r, "codex") or (r if r in S["gpt"] else None)
        info = (TH.get(t) or {}).get("info") or {} if t else {}
        if info.get("name"):
            return info["name"][:60]
        a = member(r, "claude")
        if a:
            ct = c["title_of"](a)
            if ct:
                return ct
        first = next((m["text"] for m in (TH.get(t) or {}).get("msgs") or [] if m["kind"] == "user"), "") if t else ""
        return re.sub(r"\s+", " ", first or info.get("preview") or "").strip()[:60]

    def windows():
        """The GPT tabs that no Claude window stands for: [{sid, main, title, engine}]."""
        return [{"sid": r, "main": False, "title": title(r), "engine": "codex", "model": name_of((S["gpt"].get(t) or {}).get("model") or default_model())}
                for r, t in gpt_tabs() if r != main_sid()]

    def engine_of(sid):
        return "codex" if on_gpt(sid) else "claude"

    async def open_new(model=None, effort=None, mode=None):
        if len(gpt_tabs()) >= MAX_GPT:
            raise HTTPException(status_code=409, detail=f"{MAX_GPT} GPT tabs are open, the most at once; close one first")
        await models_refresh()
        model = model if is_gpt(model) else default_model()
        mode = mode if mode in MODES else "auto"
        try:
            t = await start_thread(model, effort, mode)
        except CodexError as e:
            raise HTTPException(status_code=502, detail="Codex said: " + e.message[:200])
        S["gpt"][t] = {"tab": t, "model": model, "effort": effort, "mode": mode, "open": True, "opened": time.time()}
        S["chains"][t] = {"segs": [{"e": "codex", "sid": t, "lo": -1, "hi": None, "off": 0, "model": model, "at": time.time()}]}
        save()
        await broadcast_windows()
        return t

    async def open_thread(sid):
        """An earlier GPT conversation (or a tab's chain now on GPT), opened in a tab again."""
        r = root_of(sid)
        t = on_gpt(r) or (sid if sid not in S["chains"] and not segs(r) else None)
        if not t:
            return None
        if len(gpt_tabs()) >= MAX_GPT and not (S["gpt"].get(t) or {}).get("open"):
            raise HTTPException(status_code=409, detail=f"{MAX_GPT} GPT tabs are open, the most at once; close one first")
        v = S["gpt"].setdefault(t, {"tab": r, "mode": "auto", "opened": time.time()})
        v["open"] = True
        if r not in S["chains"]:
            S["chains"][r] = {"segs": [{"e": "codex", "sid": t, "lo": -1, "hi": None, "off": 0, "model": v.get("model"), "at": time.time()}]}
        save()
        try:
            T = th(t)
            T["loaded"] = False
            await load(t)
            if not v.get("model"):
                v["model"] = (T["info"] or {}).get("model") or default_model()
                save()
        except CodexError as e:
            v["open"] = False
            save()
            raise HTTPException(status_code=404 if e.code in (-32600, -32602) else 502, detail="Codex said: " + e.message[:200])
        await broadcast_windows()
        return r

    async def close(sid):
        r = root_of(sid)
        t = on_gpt(r)
        if not t:
            return None
        if r == main_sid():
            raise HTTPException(status_code=409, detail="the channel hasn't moved to a fresh window yet")
        if S["pend"].pop(r, None):   # a switch picked mid-turn doesn't fire as the turn is stopped
            save()
        T = TH.get(t)
        if T:   # what it is doing stops with it, as when a window is closed
            for Q in list(T["qq"]):
                if not Q["fut"].done():
                    Q["fut"].set_result(no_answer(Q))
            if T["turn"]:
                try:
                    await rpc.request("turn/interrupt", {"threadId": t, "turnId": T["turn"]}, timeout=20)
                except CodexError:
                    pass
                for _ in range(50):
                    if not T["turn"]:
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise HTTPException(status_code=502, detail="it didn't stop; the tab stays open — try again")
            if not await end_commands(t, T):   # before it is let go: a thread no one holds is unloaded, and what it ran is out of reach
                raise HTTPException(status_code=502, detail="a command it ran didn't stop; the tab stays open — try again")
        S["gpt"].setdefault(t, {})["open"] = False
        SCACHE["at"] = 0
        save()
        try:
            await rpc.request("thread/unsubscribe", {"threadId": t}, timeout=10)
        except CodexError:
            pass
        TH.pop(t, None)
        await broadcast_windows()
        return t

    async def broadcast_windows():
        pass   # the relay's log watch sees the tabs change within a second and tells the page

    # ---------------- what it is doing ----------------
    def busy(sid):
        t = on_gpt(sid)
        T = TH.get(t) if t else None
        if not rpc.connected:
            return {"state": "offline"}
        if not T:
            return {"state": "idle"}
        if T["q"]:
            return {"state": "waiting", "asking": True}
        if not T["turn"]:
            return {"state": "idle"}
        now = time.time()
        out = {"state": "busy", "secs": int(now - T["since"]) if T["since"] else None, "verb": "Thinking"}
        if T["tool"]:
            out.update(tool=T["tool"], detail=T["detail"], tool_secs=int(now - T["tool_since"]))
        return out

    # ---------------- usage: the model relay's own records ----------------
    UCACHE = {}

    def keeper():
        if not KEEPER_DB or not Path(KEEPER_DB).exists():
            return None
        db = sqlite3.connect(f"file:{KEEPER_DB}?mode=ro", uri=True, timeout=5)
        return db

    def prices(db):
        out = {}
        for m, pp, cp, crp, mul in db.execute("select model, prompt_price_per1_m, completion_price_per1_m, cache_read_price_per1_m, price_multiplier from model_price_settings"):
            out[m] = (pp or 0, cp or 0, crp or 0, mul or 1)
        return out

    def tally(rows, pr):
        """rows: (model, input, output, cache_read, reasoning) → tokens, and the cost where every model has a price."""
        tok = {"input": 0, "cached": 0, "output": 0, "reasoning": 0}
        cost, priced = 0.0, True
        for m, i, o, cr, rs in rows:
            i, o, cr, rs = int(i or 0), int(o or 0), int(cr or 0), int(rs or 0)
            tok["input"] += i
            tok["cached"] += cr
            tok["output"] += o
            tok["reasoning"] += rs
            p = pr.get(m)
            if not p:
                priced = False
                continue
            cost += ((max(0, i - cr)) * p[0] + cr * p[2] + o * p[1]) / 1e6 * p[3]
        tok["total"] = tok["input"] + tok["output"]
        return {**tok, "cost": round(cost, 4) if priced else None, "cost_part": round(cost, 4)}

    def usage_for(threads):
        """This conversation's GPT turns (its threads and the helpers they started), today's and this week's for the key."""
        key = ("u",) + tuple(sorted(threads))
        hit = UCACHE.get(key)
        if hit and time.time() - hit[0] < 45:
            return hit[1]
        db = keeper()
        if not db or not KEEPER_ALIAS:
            return None
        try:
            pr = prices(db)
            now = datetime.now(USER_TZ)
            day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            week = day - timedelta(days=day.weekday())
            fmt = _keeper_ts
            base = ("select e.model, sum(e.input_tokens), sum(e.output_tokens), sum(e.cache_read_tokens), sum(e.reasoning_tokens) "
                    "from usage_events e where e.api_group_key = (select api_key from cpa_api_keys where key_alias = ? and is_deleted = 0 limit 1) "
                    "and e.timestamp >= ?")
            out = {"today": tally(db.execute(base + " group by e.model", (KEEPER_ALIAS, fmt(day))).fetchall(), pr),
                   "week": tally(db.execute(base + " group by e.model", (KEEPER_ALIAS, fmt(week))).fetchall(), pr)}
            if threads:
                since = min([(TH.get(t) or {}).get("info", {}).get("createdAt") or _id_time(t) for t in threads] or [0])
                since_s = fmt(datetime.fromtimestamp(since, USER_TZ)) if since else fmt(week - timedelta(days=60))
                qs = ",".join("?" * len(threads))
                rows = db.execute(base + f" and (e.session_id in ({qs}) or e.parent_session_id in ({qs})) group by e.model",
                                  (KEEPER_ALIAS, since_s, *threads, *threads)).fetchall()
                out["chat"] = tally(rows, pr)
            out["at"] = time.time()
        except sqlite3.Error as e:
            out = {"error": str(e)[:120]}
        finally:
            db.close()
        UCACHE[key] = (time.time(), out)
        return out

    def quota():
        """The upstream accounts' windows (5 hours, a week), as the keeper last saw them: one per kind of window, the
        mean of the accounts seen in the last three days."""
        hit = UCACHE.get("q")
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        db = keeper()
        if not db:
            return []
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
            rows = db.execute(
                "select c.auth_index, c.window_seconds, c.reset_at, c.last_observed_at, "
                "(select remaining_percent from quota_percent_segments s where s.cycle_id = c.id order by s.last_observed_at desc limit 1) "
                "from quota_cycles c where c.provider = 'codex' and c.last_observed_at >= ? and c.id in "
                "(select max(id) from quota_cycles group by provider, auth_index, quota_key)", (since,)).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            db.close()
        by = {}
        for auth, secs, reset, seen, left in rows:
            if left is None:
                continue
            by.setdefault(int(secs or 0), []).append((100 - int(left), reset, seen))
        out = []
        for secs in sorted(by):
            xs = by[secs]
            label = "5h" if secs <= 6 * 3600 else "week" if secs >= 6 * 86400 else f"{round(secs / 3600)}h"
            reset = min((x[1] for x in xs if x[1]), default=None)
            seen = max((x[2] for x in xs if x[2]), default=None)
            out.append({"key": "upstream_" + label, "label": label, "used": round(sum(x[0] for x in xs) / len(xs), 1),
                        "resets_at": _epoch(reset), "seen": _epoch(seen), "accounts": len(xs)})
        UCACHE["q"] = (time.time(), out)
        return out

    # ---------------- the gauge and the legend ----------------
    def all_models():
        return [dict(m, engine="claude") for m in c["models"]()] + list(MODELS["list"])

    async def state(sid):
        await models_refresh()
        try:
            await c["refresh"](wait=6)   # the Claude models, for the picker (Claude Code's own list)
        except Exception:
            pass
        r = root_of(sid)
        t = on_gpt(r)
        v = S["gpt"].get(t) or {}
        mid = v.get("model") or default_model()
        m = gpt_model(mid) or {}
        T = TH.get(t) or {}
        ctx = T.get("ctx") or {}
        q = await asyncio.to_thread(quota)
        eff, md = v.get("effort") or m.get("default_effort"), mode_of(t)
        pend = {"model": S["pend"][r]} if S["pend"].get(r) else {}
        ran = (T.get("ran") or {}) if T.get("turn") else {}
        if ran.get("model") and ran["model"] != mid and not pend:
            pend["model"], mid = name_of(mid), ran["model"]
            m = gpt_model(mid) or {}
        if ran.get("effort") and ran["effort"] != eff:
            pend["effort"], eff = eff, ran["effort"]
        if ran.get("mode") and ran["mode"] != md:
            pend["mode"], md = md, ran["mode"]
        return {"sid": r, "main": r == main_sid(), "online": rpc.connected, "engine": "codex",
                "model": {"id": mid, "model": mid, "name": m.get("name") or mid}, "effort": eff,
                "efforts": m.get("efforts") or list(GPT_LEVELS), "mode": md, "fast": None,
                "pending": pend, "models": all_models(),
                "limits": q, "limits_at": max((x.get("seen") or 0 for x in q), default=None) or None, "plan": CODEX_PLAN,
                "modes": [dict({"id": k, "name": k}, **({"desc": MODE_DESC[k]} if k in MODE_DESC else {})) for k in MODES],
                "probe_error": None if rpc.connected else "Codex isn't answering",
                "context": {"used_pct": round(100 * ctx["used"] / ctx["size"], 1), "size": ctx["size"], "used": ctx["used"]} if ctx.get("size") and ctx.get("used") else None}

    async def meter(sid):
        st = await state(sid)
        r = st["sid"]
        threads = [s["sid"] for s in segs(r) if s["e"] == "codex"] or ([on_gpt(r)] if on_gpt(r) else [])
        use = await asyncio.to_thread(usage_for, threads)
        return {"backend": "codex", "cc": True, "model": st["model"], "models": st["models"], "limits": st["limits"],
                "limits_at": st["limits_at"], "plan": st["plan"], "context": st["context"], "effort": st["effort"],
                "efforts": st["efforts"], "mode": st["mode"], "modes": st["modes"], "fast": None, "pending": st["pending"],
                "online": st["online"], "model_applies": "live", "usage": use, "engine": "codex", "ts": time.time()}

    def window_info(sid):
        t = on_gpt(sid)
        T = TH.get(t) or {}
        ctx = T.get("ctx") or {}
        created = ((T.get("info") or {}).get("createdAt"))
        return {"backend": "codex", "used": ctx.get("used") or 0, "sid": t, "started_at": created, "size": ctx.get("size")}

    # ---------------- earlier GPT conversations, for Sessions ----------------
    SCACHE = {"at": 0.0, "list": []}

    async def sessions():
        if time.time() - SCACHE["at"] < 20:
            return SCACHE["list"]
        out, cursor = [], None
        try:
            for _ in range(3):
                p = {"limit": 100, "archived": False, "sortKey": "updated_at", "sortDirection": "desc",
                     "sourceKinds": ["cli", "vscode", "appServer", "unknown"]}
                if cursor:
                    p["cursor"] = cursor
                page = await rpc.request("thread/list", p, timeout=20)
                for t in page.get("data") or []:
                    if t.get("parentThreadId") or t.get("ephemeral") or isinstance(t.get("source"), dict):
                        continue
                    if not str(t.get("cwd") or "").startswith(str(WORK_DIR)):
                        continue
                    out.append(t)
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except CodexError:
            return SCACHE["list"]
        open_ = {t for _, t in gpt_tabs()}
        res = []
        for t in out:
            tid = t["id"]
            r = root_of(tid)   # part of a tab: listed under the tab's id (its Claude session, when the list has that, stands for it)
            if any(x["sid"] == r for x in res):
                continue
            res.append({"sid": r, "started": _iso(t.get("createdAt")), "messages": 0, "first_text": str(t.get("preview") or "")[:80],
                        "last_text": "", "usage_tokens": 0, "cc_title": str(t.get("name") or "")[:80], "model": t.get("model") or "",
                        "last": _iso(t.get("updatedAt") or t.get("recencyAt")), "current": False, "open": tid in open_, "elsewhere": None,
                        "readonly": False, "folder": "", "engine": engine_of(r)})
        SCACHE.update(at=time.time(), list=res)
        return res

    async def rename(sid, t_):
        t = member(root_of(sid), "codex") or (sid if sid in S["gpt"] else None)
        if t and t_:
            try:
                await rpc.request("thread/name/set", {"threadId": t, "name": t_}, timeout=10)
            except CodexError:
                pass

    # ---------------- the main tab on GPT: the app's notes go to its thread ----------------
    def main_thread():
        m = main_sid()
        return on_gpt(m) if m else None

    def will_route(payload):
        """Whether a note for the companion goes to the GPT thread: the main tab is on GPT, and it is the private chat's
        (notes about the Claude window itself, and the group chat, answered with the window's reply tool, stay there)."""
        return bool(main_thread()) and not payload.get("window_only") and str(payload.get("chat_id") or "me") == "me"

    async def route_note(payload):
        """A note for the companion while the main tab runs on GPT: written into its thread, as the channel would."""
        if not will_route(payload):
            return False
        who = str(payload.get("user") or "human")
        text = str(payload.get("content") or "").strip()
        for a in payload.get("attachments") or []:
            url = str((a or {}).get("url") or "")
            nm = url.split("/")[-1].split("?")[0]
            if re.fullmatch(r"[A-Za-z0-9_.-]+", nm) and (g["UPLOAD_DIR"] / nm).exists():
                text += f"\n[{'image' if a.get('kind') == 'image' else 'file'}: {a.get('name') or nm}] {g['UPLOAD_DIR'] / nm}"
        body = f'<channel source="companion" user="{who}" ts="{payload.get("ts") or now_iso()}">\n{text}\n</channel>'
        try:
            await say(main_sid(), body, [])
        except HTTPException as e:
            if e.status_code == 504:   # no answer in time: it may well have gone in, and twice would be worse
                print("[codex] a note for the main tab may not have gone in (no answer in time)")
                return True
            print(f"[codex] a note for the main tab didn't go in, so it goes to the window: {e.detail}")
            return False
        except Exception as e:
            print(f"[codex] a note for the main tab didn't go in, so it goes to the window: {e}")
            return False
        return True

    async def startup():
        await rpc.start()
        while True:   # what was picked mid-turn goes once the tab is quiet
            try:
                await pending_watch()
            except Exception:
                await asyncio.sleep(5)

    g.setdefault("NYX_STARTUP", []).append(startup)

    return {"owns": on_gpt, "root_of": root_of, "chained": chained, "engine_of": engine_of, "is_gpt": is_gpt,
            "windows": windows, "gpt_tabs": gpt_tabs, "log": log, "claude_event": claude_event, "say": say, "stop": stop,
            "compact": compact, "question": q_view, "answer": answer, "set_model": set_model, "set_effort": set_effort,
            "set_mode": set_mode, "open_new": open_new, "open_thread": open_thread, "close": close, "busy": busy,
            "state": state, "meter": meter, "window_info": window_info, "sessions": sessions, "rename": rename,
            "route_note": route_note, "main_thread": main_thread, "tab_lock": tab_lock, "unpend": unpend, "will_route": will_route, "models": models_refresh, "all_models": all_models,
            "segs": segs, "rpc": rpc, "SWITCH_MARK": SWITCH_MARK, "title": title}
