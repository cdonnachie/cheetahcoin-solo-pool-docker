"""How fast the pool reacts to a new block: the time from noticing it to the miners' first share
and block candidate on it. In a difficulty reset blocks come about every 0.25 s and every miner
finds one in milliseconds, so this is the whole race.

The node gives no time for when it received a block, so each tip is timed from when the pool
noticed it; "gap" is the time since the check before, which bounds how late that was."""
import asyncio
import json
import logging
import os
import statistics
import time
from collections import deque

log = logging.getLogger("timing")

KEEP = 10000  # tips kept, about two resets' worth


class Timing:
    def __init__(self, path: str | None):
        self.path = path
        self.records: deque = deque(maxlen=KEEP)
        self.current: dict | None = None
        if path:
            try:
                with open(path) as f:
                    self.records.extend(json.load(f).get("tips", []))
            except FileNotFoundError:
                pass
            except (ValueError, OSError, AttributeError) as e:
                log.warning("Could not read %s (%s); starting with no timings", path, e)

    # --- events ---
    def tip_seen(self, prev_hash: str, seen_at: float, gap: float, burst: bool, via: str = "poll"):
        """A new block on the node, found by a tip check or announced over ZeroMQ. Closes the
        record of the tip before."""
        self._close(seen_at)
        self.current = {"prev": prev_hash, "seen": seen_at, "gap": gap, "burst": burst, "via": via, "height": None,
                        "sent": None, "first": None, "firstBy": None, "workers": {}, "cand": None,
                        "candBy": None, "status": None, "lasted": None}

    def job_sent(self, job, at: float):
        r = self.current
        if r and r["sent"] is None and job.prev_hash == r["prev"]:
            r["height"], r["sent"] = job.height, at - r["seen"]

    def share(self, job, worker: str, at: float):
        r = self.current
        if not r or r["sent"] is None or job.prev_hash != r["prev"]:
            return
        after = at - r["seen"]
        if r["first"] is None:
            r["first"], r["firstBy"] = after, worker
        r["workers"].setdefault(worker, after)

    def candidate(self, job, worker: str, at: float, status: str):
        r = self.current
        if r and job.prev_hash == r["prev"] and r["cand"] is None:
            r["cand"], r["candBy"], r["status"] = at - r["seen"], worker, status

    def _close(self, now: float):
        r = self.current
        if r is None or r["sent"] is None:
            return
        r["lasted"] = now - r["seen"]
        self.records.append(r)
        ms = lambda s: "–" if s is None else f"{s * 1000:.0f} ms"
        via = "of the ZeroMQ push" if r.get("via") == "zmq" else "of the check before"
        log.info("Tip %d%s: noticed within %s %s, job out +%s, first share +%s%s, "
                 "candidate %s, next tip after %s",
                 r["height"], " (burst)" if r["burst"] else "", ms(r["gap"]), via, ms(r["sent"]), ms(r["first"]),
                 f" ({r['firstBy']})" if r["firstBy"] else "",
                 f"+{ms(r['cand'])} ({r['status']})" if r["cand"] is not None else "none", ms(r["lasted"]))
        self.current = None

    def _write(self, tips: list):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"tips": tips}, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("Could not save %s: %s", self.path, e)

    def save(self):
        if self.path:
            self._write(list(self.records))

    async def save_async(self):
        """Closed records do not change, so another thread can write them."""
        if self.path:
            await asyncio.to_thread(self._write, list(self.records))

    # --- summary for the page ---
    def summary(self) -> dict:
        def stats(values):
            values = sorted(v for v in values if v is not None)
            if not values:
                return None
            return {"median": statistics.median(values), "p90": values[min(len(values) - 1, int(len(values) * 0.9))],
                    "max": values[-1], "n": len(values)}

        def group(rs):
            first = [r["first"] - r["sent"] for r in rs if r["first"] is not None]
            return {
                "tips": len(rs),
                "from": rs[0]["seen"] if rs else None,
                "to": rs[-1]["seen"] if rs else None,
                "gap": stats(r["gap"] for r in rs),
                "sent": stats(r["sent"] for r in rs),
                "first": stats(first),  # from the job going out
                "cand": stats(r["cand"] for r in rs),
                "lasted": stats(r["lasted"] for r in rs),
                "candidates": sum(r["cand"] is not None for r in rs),
                "accepted": sum(r["status"] == "pending" for r in rs),
            }

        rs = list(self.records)
        return {"burst": group([r for r in rs if r["burst"]]), "normal": group([r for r in rs if not r["burst"]])}
