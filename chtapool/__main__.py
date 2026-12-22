"""Cheetahcoin solo pool: python -m chtapool. Configured from the environment."""
import asyncio
import logging
import os
import signal

from aiohttp import web

from .history import History
from .rpc import Rpc
from .settings import Settings
from .stats import Stats
from .stratum import StratumServer
from .template import Templates
from .timing import Timing
from .web import Web
from .zmqtip import TipFeed


class Pool:
    pass


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


async def watch_blocks(pool):
    """Follows the blocks the pool found as the chain grows."""
    tip = None
    while True:
        await asyncio.sleep(15)
        height = pool.templates.chain.get("blocks")
        if height is not None and height != tip:
            tip = height
            await pool.stats.check_blocks(pool.rpc, height)


async def save_often(pool):
    """Worker totals, chart history and reaction times, written every 5 minutes."""
    while True:
        await asyncio.sleep(300)
        await pool.stats.save_async()
        await pool.history.save_async()
        await pool.timing.save_async()


async def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    data = env("DATA_DIR", "/data")
    os.makedirs(data, exist_ok=True)
    network = env("NETWORK", "main")
    if network not in ("main", "test", "regtest"):
        raise SystemExit("NETWORK must be main, test or regtest")

    pool = Pool()
    pool.network = network
    pool.rpc = Rpc(env("RPC_HOST", "127.0.0.1"), int(env("RPC_PORT", "8536")), env("RPC_USER", ""), env("RPC_PASS", ""))
    pool.settings = Settings(os.path.join(data, "settings.json"), float(env("START_DIFFICULTY", "1024")),
                             int(env("EARLY_CHEETAH", "26")))
    pool.history = History(os.path.join(data, "history.json"))
    pool.stats = Stats(os.path.join(data, "pool.json"), pool.history)
    pool.timing = Timing(os.path.join(data, "timing.json"))
    pool.templates = Templates(pool.rpc, pool.settings, network, ntime_roll=int(env("NTIME_ROLL", "30")),
                               max_txs=int(env("MAX_TXS", "25000")), timing=pool.timing)
    stratum_port = int(env("STRATUM_PORT", "54327"))
    stratum = StratumServer(pool.templates, pool.stats, pool.settings, network, float(env("MIN_DIFFICULTY", "0.001")))
    trusted = [s.strip() for s in env("TRUSTED_PROXY", "").split(",") if s.strip()]
    site = Web(pool, int(env("STRATUM_PUBLIC_PORT", str(stratum_port))), trusted)

    runner = web.AppRunner(site.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(env("WEB_PORT", "3000"))).start()
    logging.getLogger("web").info("Page on port %s", env("WEB_PORT", "3000"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    jobs = [pool.templates.run(), stratum.serve("0.0.0.0", stratum_port), watch_blocks(pool), save_often(pool)]
    # The node's zmqpubhashblock address, for example tcp://node:28536: new blocks reach the pool
    # the moment the node has them instead of at the next tip check
    zmq_url = env("ZMQ_URL", "")
    if zmq_url:
        pool.templates.zmq = True

        async def feed():
            if await TipFeed(zmq_url, pool.templates.tip_pushed).run() is False:
                pool.templates.zmq = False
        jobs.append(feed())
    tasks = [asyncio.create_task(t) for t in jobs]
    await stop.wait()
    for t in tasks:
        t.cancel()
    pool.stats.save()
    pool.history.save()
    pool.timing.save()
    await pool.rpc.close()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
