"""Check the pool's jobs against a live node without mining them.

  RPC_HOST=... RPC_PORT=... RPC_USER=... RPC_PASS=... NETWORK=main python tests/proposal_check.py [SECONDS]

Every second for SECONDS (default 60), builds the job the pool would hand out, completes a
block from it with a dummy nonce and coinbase, and asks the node to check it with
getblocktemplate in proposal mode. The node checks everything but proof of work, including
that the bits suit the block's timestamp. Prints one line per job; exits non-zero if the node
objected to any."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from chtapool import consensus as c  # noqa: E402
from chtapool.rpc import Rpc  # noqa: E402
from chtapool.settings import Settings  # noqa: E402
from chtapool.template import Templates  # noqa: E402

# A P2PKH output to an all-zero key hash: only the block's shape matters here
SCRIPT = b"\x76\xa9\x14" + bytes(20) + b"\x88\xac"


async def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    env = os.environ.get
    rpc = Rpc(env("RPC_HOST", "127.0.0.1"), int(env("RPC_PORT", "8536")), env("RPC_USER", ""), env("RPC_PASS", ""))
    settings = Settings("/tmp/proposal-settings.json", 1.0)
    templates = Templates(rpc, settings, env("NETWORK", "main"))
    bad = 0
    end = time.time() + seconds
    try:
        while time.time() < end:
            job = await templates._make_job()
            templates.current = job
            cb1, cb2 = job.coinbase(SCRIPT)
            coinbase = cb1 + bytes(c.EXTRANONCE1_SIZE + c.EXTRANONCE2_SIZE) + cb2
            root = c.merkle_root(c.dsha256(coinbase), job.branch)
            header = c.header80(job.version, job.prev_le, root, job.ntime, job.bits, bytes(4))
            block = header + c.var_int(1 + len(job.txs)) + coinbase + b"".join(bytes.fromhex(t) for t in job.txs)
            tip = await templates.tip(job.prev_hash)
            verdict = await rpc.call("getblocktemplate", {"mode": "proposal", "data": block.hex()})
            ok = verdict is None
            bad += not ok
            print(f"height {job.height} ntime {job.ntime} (now {int(time.time())}, {job.ntime - tip.time:+d} s from tip) "
                  f"{job.kind:7s} bits {job.bits}: {'accepted' if ok else verdict}", flush=True)
            await asyncio.sleep(1)
    finally:
        await rpc.close()
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    asyncio.run(main())
