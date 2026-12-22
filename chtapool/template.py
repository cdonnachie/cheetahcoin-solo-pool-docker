"""Block templates from the node, turned into stratum jobs.

One job serves every miner: the merkle branch from the coinbase never includes the coinbase's
own hash, so each connection builds its own coinbase, paying its own address, on the same job.

Cheetahcoin's difficulty depends on the block's timestamp (difficulty.py), so each job carries
one ntime with the bits computed for it, and miners may not change it. Every template is also
checked against the node: the bits computed for the node's own curtime must be the node's bits,
or the pool uses the node's curtime and bits as they are."""
import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field

from . import consensus as c
from . import difficulty as d
from .rpc import RpcError
from .timing import Timing

log = logging.getLogger("template")

JOBS_KEPT = 10

# Retarget interval (blocks), spacing (seconds) and proof-of-work limit, per network
CHAIN_PARAMS = {
    "main": (720, 120, (1 << 224) - 1),
    "test": (2016, 600, (1 << 224) - 1),
    "regtest": (2016, 600, (1 << 255) - 1),
}
# Nodes refuse a block timestamped more than 30 s ahead of their clock
FUTURE_LIMIT = 30

# Tip checks: once a second normally, ten times a second in a burst. After a retarget from a
# cheetah block the difficulty falls to 1 and blocks come about every second; any miner finds
# one in milliseconds, so the race is who starts on the new tip first.
SLOW_POLL = 1.0
FAST_POLL = 0.1
BURST_TIPS = 4  # tip changes looked at
BURST_GAP = 20  # average seconds between them that makes a burst
INFO_EVERY = 5  # seconds between getblockchaininfo calls while the tip stands still
# With a ZeroMQ feed that has proved itself, the tip checks are only a backstop. A block the feed
# has not announced ZMQ_GRACE s after a check found it means the feed is not to be relied on.
ZMQ_POLL = 5.0
ZMQ_GRACE = 2.0


def in_burst(tip_times, now: float) -> bool:
    """Whether the last BURST_TIPS tip changes came on average under BURST_GAP s apart,
    the latest within 2 * BURST_GAP of now."""
    if len(tip_times) < BURST_TIPS:
        return False
    recent = list(tip_times)[-BURST_TIPS:]
    return (recent[-1] - recent[0]) / (BURST_TIPS - 1) < BURST_GAP and now - recent[-1] < 2 * BURST_GAP


@dataclass
class Job:
    id: str
    height: int
    prev_hash: str  # as the node shows it
    version: int
    bits: str
    target: int
    ntime: int
    value: int
    tag: bytes
    txs: list  # raw transactions, hex
    branch: list  # merkle branch, bytes
    clean: bool
    kind: str = "normal"  # normal, cheetah or spike (difficulty.py)
    normal_target: int = 0  # the network's normal difficulty, whatever this job's
    change_at: float | None = None  # when a newer job would get easier work
    issued_at: float = field(default_factory=time.time)
    _coinbases: dict = field(default_factory=dict)

    @property
    def prev_le(self) -> bytes:
        return bytes.fromhex(self.prev_hash)[::-1]

    @property
    def prev_stratum(self) -> str:
        # Stratum sends the header-order hash with each 4-byte word reversed
        le = self.prev_le
        return b"".join(le[i:i + 4][::-1] for i in range(0, 32, 4)).hex()

    @property
    def network_diff(self) -> float:
        return c.target_to_diff(self.target)

    @property
    def normal_diff(self) -> float:
        return c.target_to_diff(self.normal_target or self.target)

    def coinbase(self, script: bytes):
        if script not in self._coinbases:
            self._coinbases[script] = c.coinbase_parts(self.height, self.tag, self.value, script)
        return self._coinbases[script]

    def notify_params(self, script: bytes) -> list:
        cb1, cb2 = self.coinbase(script)
        return [
            self.id, self.prev_stratum, cb1.hex(), cb2.hex(), [h.hex() for h in self.branch],
            self.version.to_bytes(4, "big").hex(), self.bits, self.ntime.to_bytes(4, "big").hex(), self.clean,
        ]


class Templates:
    def __init__(self, rpc, settings, network: str = "main", ntime_roll: int = 120, max_txs: int = 25000, timing=None):
        self.rpc = rpc
        self.timing = timing if timing is not None else Timing(None)
        self.settings = settings
        self.network = network
        self.interval, self.spacing, self.pow_limit = CHAIN_PARAMS[network]
        self.ntime_roll = ntime_roll
        self.max_txs = max_txs
        self.jobs: dict[str, Job] = {}
        self.current: Job | None = None
        self.counter = 0
        self.listeners = []  # async callables taking the new job
        self.error: str | None = None
        self.chain: dict = {}
        self._refresh = asyncio.Event()
        self._wake = asyncio.Event()  # a refresh, or a block pushed over ZeroMQ
        self.zmq = False  # a ZeroMQ feed is set up
        self.zmq_trusted = False  # and has announced a block before a tip check found it
        self._pushed = None  # (hash, time) of the last block the feed announced
        self._unannounced = None  # (hash, time) of a block a check found first
        self._headers: dict = {}  # block hash -> header, for walking back

    def job(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def refresh_soon(self):
        self._refresh.set()
        self._wake.set()

    def tip_pushed(self, block_hash: str, at: float):
        """A block announced over ZeroMQ: check the tip now."""
        self._pushed = (block_hash, at)
        if self._unannounced and self._unannounced[0] == block_hash:
            self._unannounced = None  # late, but it came
        self._wake.set()

    def _zmq_found(self, pushed: bool, now: float, best: str):
        """Judges the feed by who saw a new tip first."""
        if pushed:
            if not self.zmq_trusted:
                log.info("ZeroMQ announced a new block first: checking the tip every %.0f s as a backstop", ZMQ_POLL)
            self.zmq_trusted = True
        elif self.zmq_trusted:
            self._unannounced = (best, now)

    def _zmq_check(self, now: float):
        if self._unannounced and now - self._unannounced[1] > ZMQ_GRACE:
            log.warning("ZeroMQ did not announce block %s: back to checking the tip every second", self._unannounced[0])
            self.zmq_trusted = False
            self._unannounced = None

    @property
    def tip_source(self) -> str:
        return "zmq" if self.zmq_trusted else "zmq-unproven" if self.zmq else "poll"

    async def _header(self, block_hash: str) -> dict:
        h = self._headers.get(block_hash)
        if h is None:
            h = await self.rpc.call("getblockheader", block_hash)
            if len(self._headers) > 5000:
                self._headers.clear()
            self._headers[block_hash] = h
        return h

    async def tip(self, prev_hash: str) -> d.Tip:
        """What the difficulty rules read from the chain below a block on prev_hash."""
        prev = await self._header(prev_hash)
        one_back = await self._header(prev["previousblockhash"]) if prev.get("previousblockhash") else prev
        two_back = await self._header(one_back["previousblockhash"]) if one_back.get("previousblockhash") else one_back
        era = d.era_for(prev["height"])
        h = prev
        if era is not None:
            # Back over cheetah (and, in later eras, spike) blocks, but not past a retarget
            cheetah, spike = d.special_bits(era, self.pow_limit)
            skip = {cheetah, spike} if era.walk_skips_spike else {cheetah}
            while h.get("previousblockhash") and h["height"] % self.interval != 0 and int(h["bits"], 16) in skip:
                h = await self._header(h["previousblockhash"])
        return d.Tip(height=prev["height"], time=prev["time"], time_two_back=two_back["time"],
                     last_normal_bits=int(h["bits"], 16), interval=self.interval, spacing=self.spacing,
                     pow_limit=self.pow_limit)

    async def _timing(self, t: dict, now: int):
        """(ntime, bits as hex, kind, normal target, change_at) for a job from template t."""
        node_bits = t["bits"]
        try:
            tip = await self.tip(t["previousblockhash"])
            if d.is_retarget(tip):
                return max(now, t["mintime"]), node_bits, "normal", int(t["target"], 16), None
            # The check against the node: the same rules on the node's own time
            if format(d.bits_for(tip, t["curtime"]), "08x") != node_bits:
                raise d.UnknownEra(f"computed bits for {t['curtime']} differ from the node's {node_bits}")
            # Cheetah work goes to whoever is first, and other miners claim it before the clock
            # reaches it, with a timestamp up to 30 s ahead (all nodes accept). So may we.
            early = max(0, min(self.settings.early_cheetah(), FUTURE_LIMIT - 4))
            latest = 0
            boundary = d.next_change(tip, now)
            if boundary is not None and early and now >= boundary - early:
                latest = boundary
            # Nodes take a block up to FUTURE_LIMIT seconds ahead of their clock, and in a reset
            # the others' timestamps run that far ahead, so the node's mintime can be too
            ceiling = now + FUTURE_LIMIT
            ntime = d.choose_ntime(tip, now, t["mintime"], latest, ceiling)
            bits = d.bits_for(tip, ntime)
            change = d.next_change(tip, ntime)
            if change is not None:
                change -= early
            if d.kind(tip, bits) == "spike":
                # Every second from mintime to the ceiling is a spike: try again when the
                # clock has moved the ceiling on
                log.info("Height %d: every allowed timestamp from %d to %d is a spike", tip.height + 1,
                         t["mintime"], ceiling)
                change = now + 1
            return (ntime, format(bits, "08x"), d.kind(tip, bits),
                    d.compact_to_int(tip.last_normal_bits), change)
        except d.UnknownEra as e:
            log.warning("Using the node's time and bits: %s", e)
            return t["curtime"], node_bits, "normal", int(t["target"], 16), None

    async def _make_job(self) -> Job:
        t = await self.rpc.call("getblocktemplate", {})
        txs = t["transactions"]
        value = int(t["coinbasevalue"])
        if self.max_txs and len(txs) > self.max_txs:
            # Leave the rest for the next block; their fees leave the coinbase with them
            dropped = txs[self.max_txs:]
            if all("fee" in tx for tx in dropped):
                value -= sum(int(tx["fee"]) for tx in dropped)
                txs = txs[:self.max_txs]
        ntime, bits, kind, normal_target, change_at = await self._timing(t, int(time.time()))
        new_block = self.current is None or self.current.prev_hash != t["previousblockhash"]
        easier = self.current is not None and not new_block and kind != self.current.kind
        self.counter += 1
        return Job(
            id=format(self.counter, "x"),
            height=t["height"],
            prev_hash=t["previousblockhash"],
            version=t["version"],
            bits=bits,
            target=d.compact_to_int(int(bits, 16)),
            ntime=ntime,
            value=value,
            tag=self.settings.coinbase_tag(),
            txs=[tx["data"] for tx in txs],
            branch=c.merkle_branch([bytes.fromhex(tx["txid"])[::-1] for tx in txs]),
            # A new block makes older work worthless, and so does a change of difficulty kind.
            # Some ASIC firmware also ignores a job without transactions unless it is clean.
            clean=new_block or easier or not txs,
            kind=kind,
            normal_target=normal_target,
            change_at=change_at,
        )

    async def _publish(self, job: Job):
        self.current = job
        self.jobs[job.id] = job
        for old in sorted(self.jobs, key=lambda k: int(k, 16))[:-JOBS_KEPT]:
            del self.jobs[old]
        log.info("Job %s: height %d, %s difficulty %.4g, ntime %d, %d transactions%s", job.id, job.height,
                 job.kind, job.network_diff, job.ntime, len(job.txs), ", clean" if job.clean else "")
        for listener in self.listeners:
            await listener(job)
        self.timing.job_sent(job, time.time())

    async def run(self):
        """Keeps a current job: a new one at each new block (announced over ZeroMQ, or checked
        every second, every FAST_POLL in a burst), the moment the cheetah rule applies, each ntime_roll seconds for
        new transactions, and when asked."""
        last_job_at = 0.0
        last_info_at = 0.0
        best_seen = None
        tip_times = deque(maxlen=BURST_TIPS)
        burst = False
        last_check = None  # when the check before this one started
        while True:
            self._wake.clear()
            try:
                check = time.time()
                best = await self.rpc.call("getbestblockhash")
                now = time.time()
                if best != best_seen:
                    pushed = self._pushed if self._pushed and self._pushed[0] == best else None
                    if best_seen is not None:
                        tip_times.append(now)
                        # Noticed within: since the push, or since the check before this one
                        gap = now - pushed[1] if pushed else now - (last_check or check)
                        self.timing.tip_seen(best, now, gap, burst, "zmq" if pushed else "poll")
                        if self.zmq:
                            self._zmq_found(pushed is not None, now, best)
                    best_seen = best
                    last_info_at = 0.0
                last_check = check
                if now - last_info_at >= INFO_EVERY:
                    self.chain = await self.rpc.call("getblockchaininfo")
                    last_info_at = now
                info = self.chain
                cur = self.current
                # This node's getblockchaininfo has no initialblockdownload; getblocktemplate
                # refuses while it is downloading, which lands below as an RpcError
                if info.get("initialblockdownload"):
                    self.error = "The node is still synchronising; mining starts once it has caught up."
                elif (cur is None or best != cur.prev_hash or self._refresh.is_set()
                        or now - last_job_at >= self.ntime_roll
                        or (cur.change_at is not None and now >= cur.change_at)):
                    self._refresh.clear()
                    await self._publish(await self._make_job())
                    last_job_at = time.time()
                    self.error = None
            except RpcError as e:
                self.error = str(e)
                log.warning("Node: %s", e)
                await asyncio.sleep(4)
            except Exception:
                log.exception("Template update failed")
                self.error = "Block templates cannot be built; the log says why."
                await asyncio.sleep(4)
            if in_burst(tip_times, time.time()) != burst:
                burst = not burst
                log.info("Blocks are coming every few seconds: checking the tip every %.1f s" if burst
                         else "Blocks have slowed: checking the tip every %.0f s",
                         FAST_POLL if burst else SLOW_POLL)
            if self.zmq:
                self._zmq_check(time.time())
            wait = ZMQ_POLL if self.zmq_trusted else FAST_POLL if burst else SLOW_POLL
            if self._unannounced:
                wait = min(wait, ZMQ_GRACE)
            if self.current and self.current.change_at:
                wait = max(0.05, min(wait, self.current.change_at - time.time()))
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except asyncio.TimeoutError:
                pass
