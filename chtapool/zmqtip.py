"""New blocks pushed by the node over ZeroMQ (zmqpubhashblock). Each one is only a hint to check
the tip at once: Templates still asks the node, and trusts the feed only once it has proved
itself (see Templates.tip_pushed)."""
import logging
import time

log = logging.getLogger("zmq")


class TipFeed:
    def __init__(self, url: str, on_block):
        self.url = url
        self.on_block = on_block  # called with (block hash as the node shows it, time received)

    async def run(self):
        """Runs until cancelled; returns False at once if the address cannot be used."""
        import zmq
        import zmq.asyncio

        ctx = zmq.asyncio.Context()
        sock = ctx.socket(zmq.SUB)
        sock.setsockopt(zmq.SUBSCRIBE, b"hashblock")
        # libzmq connects in the background and reconnects by itself after the node restarts;
        # blocks announced while it is away are lost, which the tip checks catch
        try:
            sock.connect(self.url)
        except zmq.ZMQError as e:
            # For example tcp://node: with no port, from a node app too old to export one
            log.warning("Not listening for new blocks over ZeroMQ: %s is not usable (%s)", self.url, e)
            sock.close(0)
            ctx.term()
            return False
        log.info("Listening for new blocks at %s", self.url)
        try:
            while True:
                parts = await sock.recv_multipart()
                if len(parts) >= 2 and parts[0] == b"hashblock" and len(parts[1]) == 32:
                    self.on_block(parts[1].hex(), time.time())
        finally:
            sock.close(0)
            ctx.term()
