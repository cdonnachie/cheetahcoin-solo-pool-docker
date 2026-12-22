"""Stratum v1 for SHA256d miners. Each connection is paid to the address in its username
(ADDRESS.worker).

Two things differ from a Bitcoin pool, both from Cheetahcoin's time-dependent difficulty:
  * a job's bits hold only for its ntime, so a share with another ntime is refused;
  * a job's difficulty can be far below a miner's usual share difficulty: cheetah work, and
    the normal difficulty itself when it has fallen to single figures, as it does for hours at a
    time. Then the first hash under the job's target takes the block, so the miner is given a
    low share difficulty ("sprint") for that job, rather than one that would hold back a
    block-winning hash for seconds or flood the pool with shares. Its usual difficulty is kept
    for when the job is harder again."""
import asyncio
import json
import logging
import time
from collections import deque

from . import consensus as c
from .rpc import RpcError
from .vardiff import VarDiff

log = logging.getLogger("stratum")

MAX_LINE = 16384
MAX_CONNECTIONS = 256
# Version bits a miner may roll (BIP320's range)
VERSION_MASK = 0x1FFFE000
# The lowest sprint share difficulty is the miner's usual one divided by this: at a share every
# 20 s, one every 10 ms. Lower would flood the pool on cheetah jobs (difficulty 0.002); above
# it, a sprint is the job's own difficulty, so no block-winning hash is held back.
SPRINT_DIVISOR = 2000


class StratumError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class Session:
    def __init__(self, pool, reader, writer, extranonce1: bytes):
        self.pool, self.reader, self.writer = pool, reader, writer
        self.peer = writer.get_extra_info("peername")
        self.extranonce1 = extranonce1
        self.script: bytes | None = None
        self.worker = None
        self.vardiff: VarDiff | None = None
        self.sprint: float | None = None  # share difficulty while the current job is easy
        self.sprint_shares, self.sprint_low = 0, None  # shares sent at this sprint, lowest difficulty
        self.version_mask = 0
        self.software = ""
        self.submitted: deque = deque(maxlen=500)
        self.last_activity = time.time()
        self.closed = False

    # --- sending ---
    async def send(self, obj: dict):
        if self.closed:
            return
        try:
            self.writer.write((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            await asyncio.wait_for(self.writer.drain(), 10)
        except (ConnectionError, asyncio.TimeoutError, RuntimeError):
            self.close()

    async def notify(self, method: str, params: list):
        await self.send({"id": None, "method": method, "params": params})

    async def set_difficulty(self, diff: float):
        self.worker.difficulty = diff
        await self.notify("mining.set_difficulty", [diff])

    def easy(self, job) -> bool:
        """Whether a block on this job needs less than the miner's usual share difficulty."""
        return job.network_diff * 0.9 < self.vardiff.difficulty

    def assigned(self, job) -> float:
        """The share difficulty this connection works to on this job."""
        if self.sprint is not None and self.easy(job):
            return self.sprint
        return self.vardiff.difficulty

    async def send_job(self, job):
        if self.script is None:
            return
        if self.easy(job):
            vd = self.vardiff.difficulty
            sprint = max(job.network_diff * 0.9, vd / SPRINT_DIVISOR)
            if sprint != self.sprint:
                self.log_sprint()
                self.sprint = sprint
                await self.set_difficulty(sprint)
        elif self.sprint is not None:
            self.log_sprint()
            self.sprint = None
            await self.set_difficulty(self.vardiff.difficulty)
        await self.notify("mining.notify", job.notify_params(self.script))
        self.last_activity = time.time()

    def log_sprint(self):
        """Whether the miner sent shares down to the sprint difficulty it was given: a miner
        whose firmware has a higher floor holds back block-winning hashes."""
        if self.sprint is not None and self.sprint_shares:
            log.info("%s sprint at difficulty %.4g: %d shares, lowest %.4g", self.worker.name, self.sprint,
                     self.sprint_shares, self.sprint_low)
        self.sprint_shares, self.sprint_low = 0, None

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.writer.close()
            except Exception:
                pass

    # --- the connection ---
    async def run(self):
        try:
            while not self.closed:
                try:
                    line = await asyncio.wait_for(self.reader.readline(), 600)
                except (asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError):
                    break
                if not line:
                    break
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    break
                await self.handle(msg)
        except ConnectionError:
            pass
        finally:
            self.close()
            self.pool.gone(self)

    async def handle(self, msg: dict):
        method, params, mid = msg.get("method"), msg.get("params") or [], msg.get("id")
        handler = {
            "mining.subscribe": self.subscribe,
            "mining.authorize": self.authorize,
            "mining.submit": self.submit,
            "mining.configure": self.configure,
            "mining.extranonce.subscribe": self.extranonce_subscribe,
            "mining.suggest_difficulty": self.suggest_difficulty,
        }.get(method)
        try:
            if handler is None:
                raise StratumError(20, "Unknown method")
            result = await handler(*params) if isinstance(params, list) else await handler(**params)
            await self.send({"id": mid, "result": result, "error": None})
            if method == "mining.authorize" and result is True:
                await self.start_mining()
        except StratumError as e:
            await self.send({"id": mid, "result": None, "error": [e.code, str(e), None]})
        except TypeError:
            await self.send({"id": mid, "result": None, "error": [20, "Wrong parameters", None]})

    async def subscribe(self, software="", *_, **__):
        self.software = str(software)[:64]
        sid = self.extranonce1.hex()
        return [[["mining.set_difficulty", sid], ["mining.notify", sid]], self.extranonce1.hex(), c.EXTRANONCE2_SIZE]

    async def configure(self, extensions=None, params=None, *_, **__):
        result = {}
        if isinstance(extensions, list) and "version-rolling" in extensions:
            asked = VERSION_MASK
            if isinstance(params, dict):
                try:
                    asked = int(str(params.get("version-rolling.mask", "1fffe000")), 16)
                except ValueError:
                    pass
            self.version_mask = asked & VERSION_MASK
            result["version-rolling"] = True
            result["version-rolling.mask"] = format(self.version_mask, "08x")
        return result

    async def extranonce_subscribe(self, *_, **__):
        return True

    async def suggest_difficulty(self, *_, **__):
        # Bitaxe firmware sends this; vardiff decides
        return True

    async def authorize(self, username="", password="", *_, **__):
        username = str(username).strip()
        address, _, worker = username.partition(".")
        try:
            script = c.address_script(address, self.pool.network)
        except ValueError:
            raise StratumError(24, f"Log in with a Cheetahcoin address, as ADDRESS.worker ({address or 'none given'} is not one)")
        name = f"{address}.{worker}" if worker else address
        self.script = script
        self.worker = self.pool.stats.worker(name[:80], address)
        self.worker.software = self.software
        self.worker.connected(time.time())
        # "d=512" in the password asks for a starting difficulty
        start = self.pool.settings.start_difficulty()
        for part in str(password).split(","):
            k, _, v = part.partition("=")
            if k.strip() == "d":
                try:
                    start = float(v)
                except ValueError:
                    pass
        self.vardiff = VarDiff(start, minimum=self.pool.min_difficulty)
        log.info("%s authorised from %s (%s)", name, self.peer[0] if self.peer else "?", self.software or "unknown miner")
        return True

    async def start_mining(self):
        job = self.pool.templates.current
        await self.set_difficulty(self.vardiff.difficulty)
        if job:
            await self.send_job(job)

    async def keepalive(self):
        """Lowers the difficulty of a miner that has gone quiet, and keeps the line busy."""
        if self.vardiff is None:
            return
        # Sprint shares do not reach vardiff, so its silence then is not a stalled miner
        lowered = self.vardiff.idle_check() if self.sprint is None else None
        if lowered:
            await self.set_difficulty(lowered)
        elif time.time() - self.last_activity > 45:
            await self.set_difficulty(self.sprint if self.sprint is not None else self.vardiff.difficulty)
            self.last_activity = time.time()

    # --- shares ---
    def _check(self, job, en2: bytes, nonce_le: bytes, version: int):
        cb1, cb2 = job.coinbase(self.script)
        coinbase = cb1 + self.extranonce1 + en2 + cb2
        root = c.merkle_root(c.dsha256(coinbase), job.branch)
        header = c.header80(version, job.prev_le, root, job.ntime, job.bits, nonce_le)
        h = c.pow_hash(header)
        value = int.from_bytes(h, "little")
        return header, coinbase, h, value, c.DIFF1 / max(1, value)

    async def submit(self, worker="", job_id="", extranonce2="", ntime="", nonce="", version_bits=None, *_, **__):
        if self.script is None:
            raise StratumError(24, "Not authorised")
        self.last_activity = time.time()
        try:
            en2 = bytes.fromhex(extranonce2)
            ntime_i = int(ntime, 16)
            nonce_le = bytes.fromhex(nonce)[::-1]
            if len(en2) != c.EXTRANONCE2_SIZE or len(nonce_le) != 4:
                raise ValueError
        except (ValueError, TypeError):
            raise StratumError(20, "Malformed share")
        templates = self.pool.templates
        job = templates.job(job_id)
        if job is None:
            cur = templates.current
            self.pool.stats.share(self.worker, self.vardiff.difficulty, 0, False, 0, cur.normal_diff if cur else None)
            raise StratumError(21, "Job not found (stale)")
        assigned = self.assigned(job)
        if ntime_i != job.ntime:
            # The bits in the header were worked out for the job's ntime only
            self.pool.stats.share(self.worker, assigned, 0, False, job.height, job.normal_diff)
            raise StratumError(20, "ntime may not change on this coin")
        key = (job_id, extranonce2, nonce, version_bits)
        if key in self.submitted:
            raise StratumError(22, "Duplicate share")

        version = job.version
        if version_bits and self.version_mask:
            try:
                version = (job.version & ~self.version_mask) | (int(version_bits, 16) & self.version_mask)
            except ValueError:
                raise StratumError(20, "Malformed version bits")

        header, coinbase, h, value, share_diff = self._check(job, en2, nonce_le, version)
        if self.sprint is not None and self.easy(job):
            self.sprint_shares += 1
            self.sprint_low = share_diff if self.sprint_low is None else min(self.sprint_low, share_diff)
        is_block = value <= job.target
        if not is_block and share_diff < assigned * 0.99:
            self.pool.stats.share(self.worker, assigned, share_diff, False, job.height, job.normal_diff)
            raise StratumError(23, f"Low difficulty share ({share_diff:.3g} < {assigned:.3g})")

        self.submitted.append(key)
        self.pool.stats.share(self.worker, assigned, share_diff, True, job.height, job.normal_diff)
        templates.timing.share(job, self.worker.name, time.time())
        if is_block:
            await self.pool.found_block(self, job, header, coinbase, h)
        if not self.easy(job):
            changed = self.vardiff.record()
            if changed and self.sprint is None:
                await self.set_difficulty(changed)
        return True


class StratumServer:
    def __init__(self, templates, stats, settings, network: str, min_difficulty: float):
        self.templates, self.stats, self.settings = templates, stats, settings
        self.network, self.min_difficulty = network, min_difficulty
        self.sessions: set[Session] = set()
        self.counter = int(time.time()) & 0xFFFF0000  # extranonce1 differs across restarts
        # Previous-block hashes a block has been accepted on: on cheetah work every miner can
        # find one within moments, and only the first can join the chain
        self.solved: deque = deque(maxlen=20)
        templates.listeners.append(self.broadcast)

    async def serve(self, host: str, port: int):
        server = await asyncio.start_server(self.accept, host, port, limit=MAX_LINE)
        log.info("Stratum on port %d", port)
        asyncio.create_task(self._keepalive())
        async with server:
            await server.serve_forever()

    async def accept(self, reader, writer):
        if len(self.sessions) >= MAX_CONNECTIONS:
            writer.close()
            return
        self.counter = (self.counter + 1) & 0xFFFFFFFF
        s = Session(self, reader, writer, self.counter.to_bytes(4, "big"))
        self.sessions.add(s)
        await s.run()

    def gone(self, s: Session):
        self.sessions.discard(s)
        if s.worker:
            s.worker.connections = max(0, s.worker.connections - 1)
            if s.worker.connections == 0:
                s.worker.disconnected_at = time.time()
            log.info("%s disconnected", s.worker.name)

    async def broadcast(self, job):
        await asyncio.gather(*(s.send_job(job) for s in list(self.sessions)), return_exceptions=True)

    async def _keepalive(self):
        while True:
            await asyncio.sleep(30)
            for s in list(self.sessions):
                try:
                    await s.keepalive()
                except Exception:
                    log.exception("Keepalive failed")

    async def found_block(self, session: Session, job, header: bytes, coinbase: bytes, pow_le: bytes):
        if job.prev_hash in self.solved:
            # Another miner here already took this height; this one is only a share
            return
        self.solved.append(job.prev_hash)
        found_at = time.time()
        block_hash = pow_le[::-1].hex()
        block = header + c.var_int(1 + len(job.txs)) + coinbase + b"".join(bytes.fromhex(t) for t in job.txs)
        log.info("Block candidate at height %d (%s) from %s: %s", job.height, job.kind, session.worker.name, block_hash)
        reason = None
        try:
            result = await self.templates.rpc.call("submitblock", block.hex(), timeout=60)
            if result is None or result == "duplicate":
                status = "pending"
            elif result in ("inconclusive", "duplicate-inconclusive"):
                # The node took the block but did not say whether it joined the chain; the
                # chain at this height does
                try:
                    on_chain = await self.templates.rpc.call("getblockhash", job.height) == block_hash
                except RpcError:
                    on_chain = False
                if on_chain:
                    status = "pending"
                else:
                    status, reason = "stale", "Another block at this height came first."
            else:
                status, reason = "rejected", str(result)
        except RpcError as e:
            status, reason = "rejected", str(e)
        if status == "pending":
            log.info("Block %d accepted: %s", job.height, block_hash)
        else:
            log.warning("Block %d %s: %s", job.height, status, reason)
            if status == "rejected":
                # Let a later share on this height try again
                self.solved.remove(job.prev_hash)
        self.stats.block(session.worker, job.height, block_hash, job.value, status, reason)
        self.templates.timing.candidate(job, session.worker.name, found_at, status)
        self.templates.refresh_soon()
