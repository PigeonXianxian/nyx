"""Read persisted Codex items in conversation order, without resuming a thread."""

from datetime import datetime, timezone


async def _pages(rpc, method, thread_id, **options):
    params = dict(threadId=thread_id, sortDirection="asc", limit=100, **options)
    while True:
        page = await rpc.request(method, params)
        yield page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return
        params = dict(params, cursor=cursor)


def _timestamp(entry, turn):
    # Item times are milliseconds (on the entry or item), turn times are seconds.
    for key in ("startedAtMs", "completedAtMs"):
        for source in (entry, entry["item"]):
            value = source.get(key)
            if value is not None:
                return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()
    for key in ("startedAt", "completedAt"):
        value = turn.get(key)
        if value is not None:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
    return ""


async def load_items(rpc, thread_id) -> list[tuple[dict, str, str]]:
    """Propagate RPC errors, including missing threads, even on the first page."""
    turns = {}
    async for page in _pages(rpc, "thread/turns/list", thread_id, itemsView="notLoaded"):
        turns.update((turn["id"], turn) for turn in page)

    items = []
    async for page in _pages(rpc, "thread/items/list", thread_id):
        for entry in page:
            tid = entry["turnId"]
            items.append((entry["item"], tid, _timestamp(entry, turns.get(tid, {}))))
    return items
