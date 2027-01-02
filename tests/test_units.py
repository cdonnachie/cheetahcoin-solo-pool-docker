"""Unit tests: python -m unittest discover -s tests (needs aiohttp installed)."""
import asyncio
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from chtapool import consensus as c  # noqa: E402
from chtapool import difficulty as d  # noqa: E402
from chtapool.settings import Settings  # noqa: E402
from chtapool.stats import Stats  # noqa: E402
from chtapool.stratum import Session, StratumError, StratumServer  # noqa: E402
from chtapool.template import CHAIN_PARAMS, ZMQ_GRACE, Job, Templates, in_burst  # noqa: E402


def naive_root(leaves):
    level = list(leaves)
    while len(level) > 1:
        if len(level) & 1:
            level.append(level[-1])
        level = [c.dsha256(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def b58check(payload: bytes) -> str:
    raw = payload + c.dsha256(payload)[:4]
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = c.B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


ADDR = b58check(bytes([28]) + bytes(range(20)))  # a mainnet P2PKH address, starting with C


class Consensus(unittest.TestCase):
    def test_addresses(self):
        self.assertTrue(ADDR.startswith("C"))
        self.assertEqual(c.address_script(ADDR, "main"), b"\x76\xa9\x14" + bytes(range(20)) + b"\x88\xac")
        p2sh = c.address_script(b58check(bytes([5]) + bytes(20)), "main")
        self.assertEqual(p2sh, b"\xa9\x14" + bytes(20) + b"\x87")
        regtest = b58check(bytes([88]) + bytes(20))
        self.assertEqual(c.address_script(regtest, "regtest")[:3], b"\x76\xa9\x14")
        # Bitcoin's own version bytes are not Cheetahcoin's
        for bad, net in [("1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "main"), (ADDR, "regtest"), (regtest, "main"),
                         (ADDR[:-1] + ("2" if ADDR[-1] != "2" else "3"), "main"), ("", "main"), ("0OIl", "main")]:
            with self.assertRaises(ValueError):
                c.address_script(bad, net)

    def test_script_height(self):
        self.assertEqual(c.script_height(1), b"\x51")
        self.assertEqual(c.script_height(16), b"\x60")
        self.assertEqual(c.script_height(17), b"\x01\x11")
        self.assertEqual(c.script_height(128), b"\x02\x80\x00")
        self.assertEqual(c.script_height(5300000), bytes([3]) + (5300000).to_bytes(3, "little"))

    def test_merkle(self):
        for n in range(0, 12):
            txids = [c.dsha256(bytes([i])) for i in range(n)]
            cb = c.dsha256(b"coinbase")
            self.assertEqual(c.merkle_root(cb, c.merkle_branch(txids)), naive_root([cb] + txids), n)

    def test_coinbase_limit(self):
        c.coinbase_parts(5300000, b"/cheetah-solo/" + b"x" * 32 + b"/", 1, b"\x51")
        with self.assertRaises(ValueError):
            c.coinbase_parts(5300000, b"x" * 90, 1, b"\x51")

    def test_pow_is_sha256d(self):
        # Bitcoin's genesis header hashes to its well-known block hash
        header = bytes.fromhex(
            "01000000" + "00" * 32
            + "3ba3edfd7a7b12b27ac72c3e67768f617fc81bc3888a51323a9fb8aa4b1e5e4a"
            + "29ab5f49" + "ffff001d" + "1dac2b7c")
        self.assertEqual(c.pow_hash(header)[::-1].hex(),
                         "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f")


MAIN_LIMIT = CHAIN_PARAMS["main"][2]
T = 1_800_000_000


def main_tip(height=5_300_000, normal=0x1B0404CB):
    return d.Tip(height=height, time=T, time_two_back=T - 200, last_normal_bits=normal,
                 interval=720, spacing=120, pow_limit=MAIN_LIMIT)


def spike_by_rule(tip, ntime):
    """The v1.14 rule written out as src/pow.cpp has it, for comparison."""
    seed = (tip.time_two_back + ntime + tip.height) & 0xFFFFFFFF
    delta = ntime - tip.time
    if delta > 240:
        return "cheetah"
    if abs(delta) > 80:
        return "normal"
    if abs(delta) > 60:
        return "spike" if seed % 8 == 0 else "normal"
    if abs(delta) > 20:
        return "spike" if seed % 4 == 0 else "normal"
    if abs(delta) > 1:
        return "spike" if seed % 2 != 0 else "normal"
    return "spike" if seed % 4 != 0 else "normal"


class Difficulty(unittest.TestCase):
    def test_compact(self):
        self.assertEqual(d.int_to_compact(MAIN_LIMIT), 0x1D00FFFF)
        for bits in (0x1D00FFFF, 0x1B0404CB, 0x207FFFFF, 0x1F01F3FF):
            self.assertEqual(d.int_to_compact(d.compact_to_int(bits)), bits)

    def test_special_bits(self):
        era = d.era_for(5_300_000)
        cheetah, spike = d.special_bits(era, MAIN_LIMIT)
        self.assertAlmostEqual(c.target_to_diff(d.compact_to_int(cheetah)), 0.002, places=5)
        self.assertAlmostEqual(c.target_to_diff(d.compact_to_int(spike)) / 2e10, 1, places=3)

    def test_bits_follow_the_rule(self):
        tip = main_tip()
        era = d.era_for(tip.height)
        cheetah, spike = d.special_bits(era, MAIN_LIMIT)
        names = {cheetah: "cheetah", spike: "spike", tip.last_normal_bits: "normal"}
        for ntime in range(T - 300, T + 400):
            self.assertEqual(names[d.bits_for(tip, ntime)], spike_by_rule(tip, ntime), ntime - T)

    def test_choose_avoids_spikes(self):
        tip = main_tip()
        for now in range(T - 5, T + 300):
            ntime = d.choose_ntime(tip, now, earliest=T - 1000, latest=0)
            self.assertLessEqual(ntime, now)
            self.assertNotEqual(d.kind(tip, d.bits_for(tip, ntime)), "spike", now - T)
            self.assertLess(now - ntime, 30)

    def test_choose_respects_mintime(self):
        # A tip whose own second is a spike, with mintime there and our clock 20 s behind it
        # (other miners stamp blocks ahead): no earlier second is allowed
        tip = next(t for t in (main_tip(5_300_000 + i) for i in range(40)) if spike_by_rule(t, T) == "spike")
        # With no room ahead, the spike second stays (the node would refuse an earlier one)
        self.assertEqual(d.choose_ntime(tip, T - 20, earliest=T, latest=0), T)
        # With room ahead, the nearest later second that is not a spike
        ntime = d.choose_ntime(tip, T - 20, earliest=T, latest=0, ceiling=T - 20 + 26)
        self.assertGreater(ntime, T)
        self.assertNotEqual(spike_by_rule(tip, ntime), "spike")
        self.assertTrue(all(spike_by_rule(tip, t) == "spike" for t in range(T, ntime)))
        # An earlier second, where one is allowed, still comes first
        earlier = d.choose_ntime(tip, T, earliest=T - 100, latest=0, ceiling=T + 26)
        self.assertLess(earlier, T)

    def test_reset_with_miners_ahead_of_the_clock(self):
        # As in the 4096 period of the 2026-12-22 reset: blocks 1 to 2 s apart, stamped up to
        # 30 s ahead of the pool's clock, mintime just under the tip's time
        spikes = 0
        for i in range(500):
            tip = main_tip(5_345_500 + i)
            now = T - 25
            ntime = d.choose_ntime(tip, now, earliest=T - 1, latest=0, ceiling=now + 30)
            spikes += spike_by_rule(tip, ntime) == "spike"
            self.assertLessEqual(ntime, now + 30)
        self.assertEqual(spikes, 0)

    def test_early_cheetah(self):
        tip = main_tip()
        boundary = d.next_change(tip, T + 225)
        self.assertEqual(boundary, T + 241)
        self.assertEqual(d.choose_ntime(tip, T + 225, earliest=0, latest=boundary), T + 241)
        self.assertEqual(d.kind(tip, d.bits_for(tip, T + 241)), "cheetah")
        self.assertIsNone(d.next_change(tip, T + 241))

    def test_regtest_era(self):
        tip = d.Tip(height=150, time=T, time_two_back=T - 7, last_normal_bits=0x207FFFFF,
                    interval=2016, spacing=600, pow_limit=CHAIN_PARAMS["regtest"][2])
        cheetah, spike = d.special_bits(d.era_for(150), tip.pow_limit)
        self.assertEqual(cheetah, 0x207FFFFF)
        self.assertEqual(d.bits_for(tip, T + 1201), cheetah)
        self.assertEqual(d.bits_for(tip, T + 19), 0x207FFFFF)
        for ntime in range(T - 18, T + 19):
            odd = (tip.time_two_back + ntime + tip.height) % 2 != 0
            self.assertEqual(d.bits_for(tip, ntime) == spike, odd, ntime - T)

    def test_unknown_era(self):
        with self.assertRaises(d.UnknownEra):
            d.era_for(3_000_000)
        self.assertIsNone(d.era_for(10))


class FakeWriter:
    def __init__(self):
        self.lines = []

    def write(self, b):
        self.lines.append(b)

    async def drain(self):
        pass

    def get_extra_info(self, _):
        return ("127.0.0.1", 1)

    def close(self):
        pass


class FakeRpc:
    def __init__(self):
        self.submitted = []

    async def call(self, method, *params, timeout=30):
        if method == "submitblock":
            self.submitted.append(params[0])
            return None
        raise AssertionError(method)


NTIME = 0x6B49D200


class Shares(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.settings = Settings(os.path.join(self.dir, "s.json"), 1.0)
        self.stats = Stats(os.path.join(self.dir, "p.json"))
        self.rpc = FakeRpc()
        self.templates = Templates(self.rpc, self.settings)
        self.pool = StratumServer(self.templates, self.stats, self.settings, "main", 1e-12)

    def job(self, jid, target=1, kind="normal", prev="00"):
        j = Job(id=jid, height=5300000, prev_hash=prev * 32, version=0x20000000, bits="1b0404cb", target=target,
                ntime=NTIME, value=10000 * 10**8, tag=b"/t/", txs=[], branch=[], clean=True, kind=kind)
        self.templates.jobs[jid] = j
        self.templates.current = j
        return j

    def session(self, en1="00000001"):
        s = Session(self.pool, None, FakeWriter(), bytes.fromhex(en1))
        asyncio.run(s.authorize(ADDR + ".rig", "d=1e-12"))
        return s

    def find_nonce(self, s, job, min_diff, start=0):
        for n in range(start, start + (1 << 20)):
            nonce_le = n.to_bytes(4, "little")
            *_, diff = s._check(job, bytes(4), nonce_le, job.version)
            if diff >= min_diff:
                return nonce_le[::-1].hex(), n
        raise AssertionError("no nonce")

    def submit(self, s, jid, nonce, ntime=NTIME):
        return asyncio.run(s.submit("w", jid, "00000000", format(ntime, "08x"), nonce))

    def test_bad_address(self):
        s = Session(self.pool, None, FakeWriter(), b"\0\0\0\1")
        with self.assertRaises(StratumError) as e:
            asyncio.run(s.authorize("1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2.rig", "x"))
        self.assertEqual(e.exception.code, 24)

    def test_unknown_job_and_duplicate(self):
        s = self.session()
        with self.assertRaises(StratumError) as e:
            self.submit(s, "ff", "00000000")
        self.assertEqual(e.exception.code, 21)
        j = self.job("1")
        nonce, _ = self.find_nonce(s, j, 1e-12)
        self.assertTrue(self.submit(s, "1", nonce))
        with self.assertRaises(StratumError) as e:
            self.submit(s, "1", nonce)
        self.assertEqual(e.exception.code, 22)
        self.assertEqual(s.worker.accepted, 1)

    def test_ntime_is_fixed(self):
        s = self.session()
        self.job("1")
        with self.assertRaises(StratumError) as e:
            self.submit(s, "1", "00000000", ntime=NTIME + 1)
        self.assertEqual(e.exception.code, 20)
        self.assertEqual(s.worker.rejected, 1)

    def test_low_difficulty(self):
        s = self.session()
        self.job("1")
        s.vardiff.difficulty = 1e6
        with self.assertRaises(StratumError) as e:
            self.submit(s, "1", "00000000")
        self.assertEqual(e.exception.code, 23)
        self.assertEqual(s.worker.rejected, 1)

    def test_block_submitted_with_own_payout(self):
        s = self.session()
        j = self.job("1", target=(1 << 256) - 1)
        nonce, _ = self.find_nonce(s, j, 1e-12)
        self.assertTrue(self.submit(s, "1", nonce))
        self.assertEqual(len(self.rpc.submitted), 1)
        self.assertIn(c.address_script(ADDR, "main").hex(), self.rpc.submitted[0])
        self.assertEqual(self.stats.blocks[0]["status"], "pending")

    def test_one_block_per_tip(self):
        """On cheetah work several hashes meet the target before the next job; one block is sent."""
        s = self.session()
        j = self.job("1", target=(1 << 256) - 1, kind="cheetah")
        first, n = self.find_nonce(s, j, 1e-12)
        second, _ = self.find_nonce(s, j, 1e-12, start=n + 1)
        self.assertTrue(self.submit(s, "1", first))
        self.assertTrue(self.submit(s, "1", second))
        self.assertEqual(len(self.rpc.submitted), 1)
        self.assertEqual(s.worker.accepted, 2)
        # The next height takes a block again
        self.job("2", target=(1 << 256) - 1, kind="cheetah", prev="11")
        third, _ = self.find_nonce(s, self.templates.jobs["2"], 1e-12)
        self.assertTrue(self.submit(s, "2", third))
        self.assertEqual(len(self.rpc.submitted), 2)

    def test_sprint_difficulty_on_cheetah_jobs(self):
        s = self.session()
        s.vardiff.difficulty = 4000.0
        cheetah_bits, _ = d.special_bits(d.era_for(5_300_000), MAIN_LIMIT)
        cheetah = self.job("1", target=d.compact_to_int(cheetah_bits), kind="cheetah")
        asyncio.run(s.send_job(cheetah))
        self.assertEqual(s.sprint, 4000.0 / 2000)
        self.assertEqual(s.assigned(cheetah), 2.0)
        # Never below the network's own (cheetah) difficulty
        s2 = self.session("00000002")
        s2.vardiff.difficulty = 0.1
        asyncio.run(s2.send_job(cheetah))
        self.assertAlmostEqual(s2.sprint, cheetah.network_diff * 0.9)
        # A normal job puts the usual difficulty back
        normal = self.job("2", target=d.compact_to_int(0x1B0404CB))
        asyncio.run(s.send_job(normal))
        self.assertIsNone(s.sprint)
        self.assertEqual(s.assigned(normal), 4000.0)
        # The normal difficulty itself falls to single figures for hours: a sprint too, at the
        # job's own difficulty once that is above the floor, and the usual difficulty is still
        # there when it rises
        low = self.job("3", target=c.DIFF1 // 4)
        asyncio.run(s.send_job(low))
        self.assertAlmostEqual(s.assigned(low), 4 * 0.9, places=6)
        self.assertEqual(s.vardiff.difficulty, 4000.0)
        asyncio.run(s.keepalive())
        self.assertEqual(s.vardiff.difficulty, 4000.0)
        asyncio.run(s.send_job(normal))
        self.assertEqual((s.sprint, s.assigned(normal)), (None, 4000.0))


    def test_sprint_logs_what_the_miner_sent(self):
        """A miner that never sends shares down to its sprint difficulty shows in the log."""
        s = self.session()
        s.vardiff.difficulty = 4000.0
        asyncio.run(s.send_job(self.job("1", target=c.DIFF1 // 4)))
        with self.assertRaises(StratumError):
            self.submit(s, "1", "00000000")  # far below the sprint difficulty: refused, but counted
        with self.assertLogs("stratum", "INFO") as logs:
            asyncio.run(s.send_job(self.job("2", target=d.compact_to_int(0x1B0404CB))))
        self.assertTrue(any("sprint at difficulty 3.6: 1 shares, lowest" in m for m in logs.output), logs.output)
        self.assertEqual((s.sprint_shares, s.sprint_low), (0, None))

class FakeChainRpc:
    """A node with a short chain: block i has time T0 + 300 i and normal bits, block 7 cheetah."""

    def __init__(self, cheetah_at=(), height0=5_300_000):
        era = d.era_for(height0)
        self.cheetah, self.spike = d.special_bits(era, MAIN_LIMIT)
        self.headers = {}
        prev = None
        for i in range(10):
            h = {"hash": f"{i:064x}", "height": height0 + i, "time": T + 300 * i,
                 "bits": format(self.cheetah if i in cheetah_at else 0x1B0404CB, "08x")}
            if prev:
                h["previousblockhash"] = prev
            self.headers[h["hash"]] = h
            prev = h["hash"]
        self.tip = prev

    async def call(self, method, *params, timeout=30):
        if method == "getblockheader":
            return self.headers[params[0]]
        raise AssertionError(method)


class Tips(unittest.TestCase):
    def test_walk_back_over_cheetah_blocks(self):
        rpc = FakeChainRpc(cheetah_at=(8, 9))
        rpc.headers[f"{7:064x}"]["bits"] = "1b0303cb"
        t = Templates(rpc, Settings(os.path.join(tempfile.mkdtemp(), "s.json"), 1.0))
        tip = asyncio.run(t.tip(rpc.tip))
        self.assertEqual(tip.last_normal_bits, 0x1B0303CB)
        self.assertEqual(tip.time, T + 2700)
        self.assertEqual(tip.time_two_back, T + 2100)
        self.assertEqual(tip.height, 5_300_009)

    def test_burst(self):
        self.assertFalse(in_burst([100, 101, 102], 103))  # too few tips yet
        self.assertTrue(in_burst([100, 101, 102, 103], 104))
        self.assertFalse(in_burst([100, 101, 102, 103], 150))  # stopped
        self.assertFalse(in_burst([0, 120, 240, 360], 361))  # ordinary spacing
        self.assertTrue(in_burst([0, 120, 240, 360, 365, 370, 375], 376))  # older tips ignored


class EarlyCheetah(unittest.TestCase):
    def templates(self, early):
        rpc = FakeChainRpc()
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        return rpc, Templates(rpc, Settings(path, 1.0, early))

    def template(self, rpc, t, now_offset):
        tip = rpc.headers[rpc.tip]
        tip_obj = asyncio.run(t.tip(rpc.tip))
        curtime = tip["time"] + now_offset
        return {"previousblockhash": rpc.tip, "curtime": curtime, "mintime": tip["time"] - 100,
                "bits": format(d.bits_for(tip_obj, curtime), "08x"), "target": "00" * 32}, tip

    def test_claims_cheetah_26_s_early(self):
        rpc, t = self.templates(26)
        g, tip = self.template(rpc, t, 216)
        ntime, bits, kind, _, change = asyncio.run(t._timing(g, tip["time"] + 216))
        self.assertEqual((ntime, kind, change), (tip["time"] + 241, "cheetah", None))
        self.assertEqual(int(bits, 16), rpc.cheetah)
        # One second sooner it is not yet time, and the job says when it will be
        g, tip = self.template(rpc, t, 214)
        ntime, _, kind, _, change = asyncio.run(t._timing(g, tip["time"] + 214))
        self.assertEqual((ntime, kind, change), (tip["time"] + 214, "normal", tip["time"] + 215))

    def test_zero_waits_for_the_clock(self):
        rpc, t = self.templates(0)
        g, tip = self.template(rpc, t, 230)
        ntime, _, kind, _, change = asyncio.run(t._timing(g, tip["time"] + 230))
        self.assertEqual((ntime, kind, change), (tip["time"] + 230, "normal", tip["time"] + 241))

    def test_setting(self):
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        self.assertEqual(Settings(path, 1.0).early_cheetah(), 26)
        # A file saved before the setting existed keeps the default
        with open(path, "w") as f:
            f.write('{"name": "x", "startDifficulty": 5.0}')
        s = Settings(path, 1.0)
        self.assertEqual((s.values["name"], s.early_cheetah()), ("x", 26))
        self.assertIsNone(s.save({"name": "x", "startDifficulty": 5.0, "earlyCheetah": 10}))
        self.assertEqual(Settings(path, 1.0).early_cheetah(), 10)
        for bad in (27, -1, 2.5, True, "10"):
            self.assertIsNotNone(s.save({"name": "x", "startDifficulty": 5.0, "earlyCheetah": bad}), bad)


class Inconclusive(unittest.TestCase):
    def run_block(self, chain_hash):
        class Rpc:
            async def call(self, method, *params, timeout=30):
                if method == "submitblock":
                    return "inconclusive"
                if method == "getblockhash":
                    return chain_hash
                raise AssertionError(method)
        d_ = tempfile.mkdtemp()
        settings = Settings(os.path.join(d_, "s.json"), 1.0)
        stats = Stats(os.path.join(d_, "p.json"))
        templates = Templates(Rpc(), settings)
        pool = StratumServer(templates, stats, settings, "main", 1e-12)
        s = Session(pool, None, FakeWriter(), b"\0\0\0\1")
        asyncio.run(s.authorize(ADDR + ".rig", "x"))
        job = Job(id="1", height=5300000, prev_hash="00" * 32, version=0x20000000, bits="1b0404cb", target=1,
                  ntime=NTIME, value=1, tag=b"/t/", txs=[], branch=[], clean=True)
        pow_le = bytes(range(32))
        asyncio.run(pool.found_block(s, job, bytes(80), bytes(10), pow_le))
        return stats.blocks[0]["status"], pow_le[::-1].hex()

    def test_on_chain_is_pending(self):
        status, _ = self.run_block(bytes(range(32))[::-1].hex())
        self.assertEqual(status, "pending")

    def test_elsewhere_is_stale(self):
        status, _ = self.run_block("ff" * 32)
        self.assertEqual(status, "stale")


class ActiveTime(unittest.TestCase):
    def test_reconnects_and_restarts(self):
        path = os.path.join(tempfile.mkdtemp(), "pool.json")
        stats = Stats(path)
        t = time.time() - 10000
        w = stats.worker(ADDR + ".rig", ADDR)
        w.connected(t)
        self.assertEqual(w.up_since, t)
        # Dropped and back within the grace: still active since t
        w.connections, w.disconnected_at = 0, t + 4000
        w.connected(t + 4200)
        self.assertEqual(w.up_since, t)
        self.assertEqual(w.active_since, t + 4200)  # the hashrate's own span starts again
        # A second connection while one is open changes nothing
        w.connected(t + 4300)
        self.assertEqual((w.up_since, w.connections), (t, 2))
        self.assertEqual(stats.summary(t + 4300)["workers"][0]["activeSince"], int(t))
        # Away longer than the grace: starts again
        w.connections, w.disconnected_at = 0, t + 5000
        w.connected(t + 5400)
        self.assertEqual(w.up_since, t + 5400)
        # A pool restart keeps it; the summary shows it only while connected
        w.connections, w.disconnected_at = 0, time.time() - 60
        self.assertIsNone(stats.summary(time.time())["workers"][0]["activeSince"])
        stats.save()
        w2 = Stats(path).workers[w.name]
        self.assertEqual(w2.up_since, t + 5400)
        w2.connected(time.time())
        self.assertEqual(w2.up_since, t + 5400)


class Earned(unittest.TestCase):
    def test_counts_only_blocks_on_the_chain(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        w = stats.worker(ADDR + ".rig", ADDR)
        for status in ("pending", "pending", "stale", "rejected"):
            stats.block(w, 1, "00", 100, status, None)
        stats.blocks[-1]["status"] = "mature"  # newest first: the last is the first pending
        stats.blocks.append({**stats.blocks[-1], "status": "orphaned"})
        self.assertEqual(stats.summary(time.time())["earned"], {"pending": 100, "mature": 100})

    def test_blocks_by_worker(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        a, b = stats.worker(ADDR + ".a", ADDR), stats.worker(ADDR + ".b", ADDR)
        a.connections = b.connections = 1
        for h, (w, status) in enumerate([(a, "mature"), (a, "pending"), (b, "mature"), (b, "stale"), (a, "orphaned")]):
            stats.block(w, h, "%064x" % h, 100, status, None)
        stats.blocks[-1]["time"] -= 2 * 86400  # the first block found, two days ago
        now = stats.blocks[0]["time"]
        rows = stats.blocks_by_worker(now)
        self.assertEqual([r["worker"] for r in rows], [ADDR + ".a", ADDR + ".b"])
        self.assertEqual(rows[0]["counts"], {"1h": 1, "6h": 1, "12h": 1, "24h": 1, "7d": 2, "all": 2})
        self.assertEqual((rows[0]["earned"], rows[1]["counts"]["all"]), (200, 1))
        self.assertEqual({w["name"]: w["blocks"] for w in stats.summary(now)["workers"]}, {ADDR + ".a": 2, ADDR + ".b": 1})



class Saving(unittest.TestCase):
    def test_saves_off_the_event_loop(self):
        import chtapool.stats as stats_mod
        path = os.path.join(tempfile.mkdtemp(), "pool.json")
        stats = Stats(path)
        w = stats.worker(ADDR + ".rig", ADDR)
        old_delay, stats_mod.SAVE_DELAY = stats_mod.SAVE_DELAY, 0.05

        async def run():
            stats.block(w, 10, "aa", 100, "pending", None)
            stats.block(w, 11, "bb", 100, "pending", None)  # the same save as the first
            self.assertFalse(os.path.exists(path))  # nothing written on the loop
            await asyncio.sleep(0.3)
        try:
            asyncio.run(run())
        finally:
            stats_mod.SAVE_DELAY = old_delay
        self.assertEqual([b["height"] for b in Stats(path).blocks], [11, 10])

    def test_old_stale_blocks_are_not_checked(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        w = stats.worker(ADDR + ".rig", ADDR)
        stats.block(w, 1000, "aa", 100, "stale", "x")
        stats.block(w, 1150, "bb", 100, "stale", "x")
        asked = []

        class Rpc:
            async def call(self, method, height):
                asked.append(height)
                return "cc"
        asyncio.run(stats.check_blocks(Rpc(), 1200))
        self.assertEqual(asked, [1150])


class TimingTests(unittest.TestCase):
    def test_times_each_tip_and_keeps_them(self):
        from types import SimpleNamespace as NS
        from chtapool.timing import Timing
        path = os.path.join(tempfile.mkdtemp(), "timing.json")
        t = Timing(path)
        with self.assertLogs("timing", "INFO") as logs:
            for i in range(5):
                at = 1000.0 + i
                job = NS(prev_hash="%064x" % i, height=100 + i)
                t.tip_seen(job.prev_hash, at, 0.08, burst=i > 0)
                t.job_sent(job, at + 0.03)
                t.share(NS(prev_hash="ff" * 32), "rig", at + 0.05)  # work on an older block: ignored
                t.share(job, "rig", at + 0.2)
                t.share(job, "rig", at + 0.4)  # only the first per tip counts
                if i % 2:
                    t.candidate(job, "rig", at + 0.25, "stale")
            t.tip_seen("ee" * 32, 1005.0, 0.1, True)
        self.assertEqual(len(t.records), 5)
        self.assertIn("Tip 101 (burst): noticed within 80 ms of the check before, job out +30 ms, "
                      "first share +200 ms (rig), candidate +250 ms (stale), next tip after 1000 ms", logs.output[1])
        s = t.summary()
        self.assertEqual((s["burst"]["tips"], s["normal"]["tips"]), (4, 1))
        self.assertAlmostEqual(s["burst"]["first"]["median"], 0.17)  # from the job going out
        self.assertEqual((s["burst"]["candidates"], s["burst"]["accepted"]), (2, 0))
        # A tip whose job never went out is not timed
        t.tip_seen("dd" * 32, 1006.0, 0.1, True)
        self.assertEqual(len(t.records), 5)
        t.save()
        self.assertEqual(len(Timing(path).records), 5)


class BlockPages(unittest.TestCase):
    def test_pages_newest_first(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        w = stats.worker(ADDR + ".rig", ADDR)
        for h in range(1, 138):
            stats.block(w, h, "%064x" % h, 100, "pending", None)
        self.assertEqual(stats.summary(time.time())["blocksTotal"], 137)
        p1 = stats.blocks_page(1, 50)
        self.assertEqual((p1["page"], p1["pages"], p1["total"], len(p1["blocks"])), (1, 3, 137, 50))
        self.assertEqual(p1["blocks"][0]["height"], 137)
        p3 = stats.blocks_page(3, 50)
        self.assertEqual([b["height"] for b in p3["blocks"]], list(range(37, 0, -1)))
        # Out of range pages are clamped
        self.assertEqual(stats.blocks_page(99, 50)["page"], 3)
        self.assertEqual(stats.blocks_page(0, 50)["page"], 1)
        empty = Stats(os.path.join(tempfile.mkdtemp(), "pool.json")).blocks_page(1, 50)
        self.assertEqual((empty["page"], empty["pages"], empty["blocks"]), (1, 1, []))

    def test_best_share_keeps_its_jobs_network_difficulty(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        w = stats.worker("addr.rig", "addr")
        stats.share(w, 0.004, 0.299, True, 100, 0.31)
        stats.share(w, 0.004, 0.1, True, 109, 0.2867)
        self.assertEqual((stats.best_since_block["difficulty"], stats.best_since_block["networkDifficulty"]), (0.299, 0.31))

    def test_filter_on_and_off_the_chain(self):
        stats = Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))
        w = stats.worker(ADDR + ".rig", ADDR)
        statuses = ["pending", "stale", "mature", "orphaned", "stale", "rejected", "mature"] * 20
        for h, status in enumerate(statuses):
            stats.block(w, h, "%064x" % h, 100, status, None)
        chain = stats.blocks_page(1, 50, "chain")
        self.assertEqual(chain["counts"], {"all": 140, "chain": 60, "off": 80})
        self.assertEqual((chain["total"], chain["pages"]), (60, 2))
        self.assertTrue(all(b["status"] in ("pending", "mature") for b in chain["blocks"]))
        off = stats.blocks_page(2, 50, "off")
        self.assertEqual((off["total"], len(off["blocks"])), (80, 30))
        self.assertTrue(all(b["status"] in ("stale", "orphaned", "rejected") for b in off["blocks"]))
        self.assertEqual(stats.blocks_page(1, 50, "bogus")["show"], "all")


class HistoryTests(unittest.TestCase):
    def test_series_and_reload(self):
        from chtapool.history import History
        path = os.path.join(tempfile.mkdtemp(), "h.json")
        h = History(path)
        for i in range(7):  # seven workers: five named, two folded into Other
            h.record(f"addr.w{i}", 100.0 * (i + 1), 500.0, True, 9e6)
        h.record("addr.w0", 100.0, 3.0, False, 9e6)
        h.save()
        s = History(path).series("24h")
        self.assertEqual(s["bucket"], 900)
        self.assertEqual(len(s["buckets"]), 96)
        self.assertEqual(s["workers"], ["addr.w6", "addr.w5", "addr.w4", "addr.w3", "addr.w2"])
        last = s["buckets"][-1]
        self.assertEqual((last["accepted"], last["rejected"]), (7, 1))
        self.assertEqual(last["best"], 500.0)
        self.assertEqual(last["net"], 9e6)
        self.assertGreater(last["other"], 0)

    def test_averages_count_only_running_time(self):
        import time
        from chtapool.history import History, STEP
        h = History(os.path.join(tempfile.mkdtemp(), "h.json"))
        now = time.time()
        h.runs = [[now - 2 * 3600, now]]  # up for the last 2 hours only
        h.record("addr.rig", 1000.0, 1000.0, True, None)
        old = int(now - 1.5 * 3600) // STEP * STEP
        h.steps[old] = {"net": None, "w": {"addr.rig": [5000.0, 1, 0, 1.0]}}
        a = h.averages()
        start = int(now - 3600) // STEP * STEP
        self.assertAlmostEqual(a[3600], 1000.0 * 2**32 / (now - start), delta=a[3600] * 0.01)
        # 6 h and 24 h divide by the 2 hours the pool ran, not the whole span
        self.assertAlmostEqual(a[6 * 3600], 6000.0 * 2**32 / 7200, delta=a[6 * 3600] * 0.01)
        self.assertEqual(a[6 * 3600], a[86400])
        self.assertIsNone(History(os.path.join(tempfile.mkdtemp(), "e.json")).averages()[3600])


class ZmqTrust(unittest.TestCase):
    """The feed is relied on only after announcing a block before a tip check found it, and not
    after a block it failed to announce within ZMQ_GRACE."""

    def templates(self):
        t = Templates(None, Settings(os.path.join(tempfile.mkdtemp(), "s.json"), 1.0))
        t.zmq = True
        return t

    def test_unproven_until_first_push(self):
        t = self.templates()
        self.assertEqual(t.tip_source, "zmq-unproven")
        t._zmq_found(False, 100.0, "a")  # a check found it first: no change while unproven
        self.assertEqual(t.tip_source, "zmq-unproven")
        t.tip_pushed("b", 200.0)
        self.assertTrue(t._wake.is_set())
        t._zmq_found(True, 200.001, "b")
        self.assertEqual(t.tip_source, "zmq")

    def test_missed_block_falls_back(self):
        t = self.templates()
        t._zmq_found(True, 100.0, "a")
        t._zmq_found(False, 200.0, "b")  # found by a check first
        t._zmq_check(200.0 + ZMQ_GRACE / 2)
        self.assertTrue(t.zmq_trusted)  # still within the grace
        t._zmq_check(200.0 + ZMQ_GRACE + 0.1)
        self.assertFalse(t.zmq_trusted)
        self.assertEqual(t.tip_source, "zmq-unproven")

    def test_late_push_within_grace_keeps_trust(self):
        t = self.templates()
        t._zmq_found(True, 100.0, "a")
        t._zmq_found(False, 200.0, "b")
        t.tip_pushed("b", 200.5)
        t._zmq_check(200.0 + ZMQ_GRACE + 1)
        self.assertTrue(t.zmq_trusted)

    def test_no_feed(self):
        t = Templates(None, Settings(os.path.join(tempfile.mkdtemp(), "s.json"), 1.0))
        self.assertEqual(t.tip_source, "poll")


if __name__ == "__main__":
    unittest.main()
