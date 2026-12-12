"""Translate Codex ThreadItems into Nyx bubbles, without reading files or the network."""

import json
import re
import shlex


_ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_HANDOVER = re.compile(r"handed over: ([^\r\n]+?) \((\d+) bytes\)")


def _text(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _line(value, limit=140):
    return " ".join(_text(value).split())[:limit]


def _blocks(content):
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            kind = block.get("type")
            if kind in ("image", "localImage", "inputImage"):
                parts.append("[image]")
            elif kind in ("audio", "localAudio", "inputAudio"):
                parts.append("[audio]")
            elif block.get("text"):
                parts.append(block["text"])
    return "\n".join(parts)


def _argument(args):
    if isinstance(args, dict):
        for key in ("description", "command", "cmd", "query", "prompt", "file_path",
                    "path", "pattern", "url", "subject", "text", "message", "name"):
            if args.get(key):
                return args[key]
        return next((v for v in args.values() if isinstance(v, str) and v.strip()), "")
    return args


def _handover_note(command):
    """Read positional or --note descriptions, including inside bash -lc '...'."""
    try:
        words = shlex.split(command)
        for i, word in enumerate(words):
            if word in ("-c", "-lc") and i + 1 < len(words) and "nyx-hand-over" in words[i + 1]:
                words = shlex.split(words[i + 1])
                break
    except ValueError:
        return None
    for i, word in enumerate(words):
        if word.rsplit("/", 1)[-1] != "nyx-hand-over":
            continue
        args = []
        for arg in words[i + 1:]:
            if arg in (";", "&&", "||", "|", ">", ">>"):
                break
            args.append(arg)
        for j, arg in enumerate(args):
            if arg.startswith("--note="):
                return arg[7:]
            if arg == "--note" and j + 1 < len(args):
                return args[j + 1]
        return " ".join(args[1:])
    return None


def item_messages(item: dict, ts: str, base: int, att=None, split_mark=None) -> list[dict]:
    messages = []
    kind = item.get("type")
    tid = item.get("id")
    status = item.get("status")
    failed = status in ("failed", "declined", "interrupted", "cancelled")

    def add(kind, text, **meta):
        messages.append({"id": base + len(messages), "ts": ts,
                         "from": "human" if kind == "user" else "ai",
                         "kind": kind, "text": text, "meta": meta})

    def tool(name, summary):
        add("tool", _line(summary), tool=name, tid=tid)

    def result(value, error=False):
        add("result", _ANSI.sub("", _text(value))[:4000], tid=tid, error=bool(error or failed))

    def file(path, size, note):
        attachment = att(path, size) if att else {
            "name": path.rsplit("/", 1)[-1], "path": path, "size": size,
        }
        add("file", note, attachments=[attachment])

    if kind == "userMessage":
        body = _blocks(item.get("content"))
        body, meta = split_mark(body) if split_mark else (body, {})
        add("user", body, **meta)
    elif kind in ("agentMessage", "plan"):
        text = item.get("text") or ""
        if text.strip():
            add("reply", ("**The plan**\n\n" if kind == "plan" else "") + text)
    elif kind == "reasoning":
        summary = "\n".join(item.get("summary") or [])
        if summary.strip():
            add("thinking", summary)
    elif kind == "commandExecution":
        command = item.get("command") or ""
        output = item.get("aggregatedOutput") or ""
        match = _HANDOVER.search(output) if "nyx-hand-over" in command else None
        note = _handover_note(command) if match else None
        if note is not None:
            file(match[1], int(match[2]), note)
        else:
            tool("Shell", command)
            result(output, item.get("exitCode") not in (None, 0))
    elif kind == "fileChange":
        changes = item.get("changes") or []
        paths = [change["path"] for change in changes]
        tool("Edit", ", ".join("…/" + p.rsplit("/", 1)[-1] if len(p) > 48 and "/" in p else p
                               for p in paths))
        result("\n".join(c.get("diff") or "" for c in changes))
    elif kind in ("mcpToolCall", "dynamicToolCall"):
        name = item.get("tool") or ""
        server = item.get("server") or item.get("namespace")
        tool(f"{server} · {name}" if server else name, _argument(item.get("arguments")))
        error = item.get("error")
        data = item.get("result") or {}
        if isinstance(data, dict):
            output = _blocks(data.get("content") or item.get("contentItems")) or data.get("structuredContent")
        else:
            output = data
        if error:
            output = error.get("message") if isinstance(error, dict) else error
        result(output or status, error or item.get("success") is False)
    elif kind == "webSearch":
        tool("Web search", item.get("query"))
    elif kind in ("collabAgentToolCall", "subAgentActivity"):
        tool("Agent", item.get("prompt") or item.get("agentPath") or item.get("tool"))
        result(status or item.get("kind"))
    elif kind == "imageView":
        tool("View image", item.get("path"))
    elif kind == "contextCompaction":
        add("note", "compacted")
    elif kind in ("enteredReviewMode", "exitedReviewMode"):
        label = "entered review mode" if kind == "enteredReviewMode" else "exited review mode"
        review = _line(item.get("review"))
        add("note", f"{label} · {review}" if review else label)
    elif kind == "sleep":
        add("note", f"waited {item.get('durationMs', 0) / 1000:g}s")
    elif kind == "imageGeneration":
        # savedPath can be absolute. The caller decides how to serve local images.
        if item.get("savedPath"):
            file(item["savedPath"], None, item.get("revisedPrompt") or "")
        else:
            add("note", _line(f"image generation · {status or 'finished'}"))
    return messages


def turn_note(turn: dict) -> str | None:
    if turn.get("status") == "interrupted":
        return "interrupted"
    error = turn.get("error")
    if turn.get("status") == "failed" or error is not None:
        message = error.get("message") if isinstance(error, dict) else error
        return f"the API answered {_line(message, 300)} · gave up" if message else "turn failed · gave up"
    return None
