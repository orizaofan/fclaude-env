"""Bound the optional mitmweb history cache.

Only completed, unmarked entries in the in-memory UI are eligible. No network
data is modified, and the persistent audit logs are independent of this cache.
"""
import asyncio
import logging


class WebHistoryBudget:
    name = "prism_web_history_budget"
    max_entries = 256
    max_bytes = 32 * 1024 * 1024

    def __init__(self):
        self._timer = None
        self._stopped = False

    @staticmethod
    def payload_size(flow):
        # raw_content avoids decompressing bodies just to measure them.
        size = sum(len(getattr(part, "raw_content", None) or b"")
                   for part in (getattr(flow, "request", None), getattr(flow, "response", None)))
        for stream in (flow, getattr(flow, "websocket", None)):
            size += sum(len(getattr(msg, "content", None) or b"")
                        for msg in (getattr(stream, "messages", None) or ()))
        return size

    def trim(self, view):
        kept = used = 0
        expired = []
        for flow in reversed(view.resolve("@all")):
            if flow.live or flow.intercepted or flow.marked or flow.killable:
                continue
            size = self.payload_size(flow)
            if kept >= self.max_entries or used + size > self.max_bytes:
                expired.append(flow)
            else:
                kept += 1
                used += size
        # mitmproxy 11 emits a user-facing ALERT for a multi-flow removal.
        # Single removals keep the UI in sync without muting unrelated logging.
        for flow in expired:
            view.remove([flow])
        return len(expired)

    def running(self):
        from mitmproxy import ctx
        self.done()
        self._stopped = False
        view = ctx.master.addons.get("view")
        if view is not None:
            self._schedule(view)
            print(f"[history-budget] active entries={self.max_entries} bytes={self.max_bytes}", flush=True)

    def _schedule(self, view):
        if self._stopped:
            return
        self._timer = asyncio.get_running_loop().call_later(3, self._tick, view)

    def _tick(self, view):
        try:
            self.trim(view)
        except Exception:
            logging.exception("Unable to trim web history cache")
        finally:
            self._schedule(view)

    def done(self):
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


# The gateway supplies its own list when loading mounted addons.
if "addons" in globals():
    addons.append(WebHistoryBudget())
