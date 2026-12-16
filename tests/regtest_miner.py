"""A slow CPU stratum miner for tests on regtest, where almost any hash is a block.

  python tests/regtest_miner.py HOST PORT USERNAME [PASSWORD] [SHARES]

Connects, mines until SHARES shares are accepted, prints one JSON line per submit and exits
non-zero if a share was rejected."""
import hashlib
import json
import os
import socket
import subprocess
import sys

# Path to the compiled tests/grind.c, for a faster nonce search
GRIND = os.environ.get("GRIND")


def dsha(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def powh(b):
    return dsha(b)


def main():
    host, port, user = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    password = sys.argv[4] if len(sys.argv) > 4 else "x"
    want = int(sys.argv[5]) if len(sys.argv) > 5 else 3
    s = socket.create_connection((host, port), timeout=180)
    f = s.makefile("rw")
    mid = 0

    def send(method, params):
        nonlocal mid
        mid += 1
        f.write(json.dumps({"id": mid, "method": method, "params": params}) + "\n")
        f.flush()
        return mid

    # VERSION_ROLL=1: negotiate version rolling and roll bit 13 of the version
    roll = os.environ.get("VERSION_ROLL") == "1"
    mask = 0
    if roll:
        f.write(json.dumps({"id": 100, "method": "mining.configure",
                            "params": [["version-rolling"], {"version-rolling.mask": "ffffffff"}]}) + "\n")
        f.flush()
    send("mining.subscribe", ["regtest-miner/1"])
    send("mining.authorize", [user, password])
    en1 = None
    diff = 1.0
    job = None
    accepted = 0
    failures = 0
    pending = {}
    en2_counter = 0
    submitted = 0
    while accepted + failures < want:
        msg = json.loads(f.readline())
        if msg.get("id") == 100:
            mask = int(msg["result"]["version-rolling.mask"], 16)
            print(json.dumps({"configure": msg["result"]}))
            continue
        if msg.get("id") == 1:
            en1 = bytes.fromhex(msg["result"][1])
            continue
        if msg.get("id") == 2:
            if msg.get("error"):
                print(json.dumps({"authorize": msg["error"]}))
                sys.exit(2)
            continue
        if msg.get("method") == "mining.set_difficulty":
            diff = msg["params"][0]
            continue
        if msg.get("id") in pending:
            ok = msg.get("result") is True
            print(json.dumps({"share": pending.pop(msg["id"]), "accepted": ok, "error": msg.get("error")}), flush=True)
            if ok:
                accepted += 1
            else:
                failures += 1
            continue
        if msg.get("method") != "mining.notify" or submitted >= want:
            continue
        job = msg["params"]
        jid, prev, cb1, cb2, branch, ver, bits, ntime = job[:8]
        prev_b = bytes.fromhex(prev)
        prev_le = b"".join(prev_b[i:i + 4][::-1] for i in range(0, 32, 4))
        target = int(0x00000000FFFF0000000000000000000000000000000000000000000000000000 / diff)
        version = int(ver, 16)
        bits_sent = None
        if roll and mask:
            version = version ^ (0x2000 & mask)
            bits_sent = format(version & mask, "08x")

        def header76():
            cb = bytes.fromhex(cb1) + en1 + en2 + bytes.fromhex(cb2)
            root = dsha(cb)
            for b in branch:
                root = dsha(root + bytes.fromhex(b))
            return version.to_bytes(4, "little") + prev_le + root + bytes.fromhex(ntime)[::-1] + bytes.fromhex(bits)[::-1]

        en2_counter += 1
        en2 = en2_counter.to_bytes(4, "big")
        hdr76 = header76()
        if GRIND:
            # The C search: for shares at difficulty 1 and up, too many hashes for Python. At
            # about difficulty 1, a third of extranonces have no share in any nonce: try the next.
            while True:
                out = subprocess.run([GRIND, hdr76.hex(), format(min(target, (1 << 256) - 1), "064x"), "20"],
                                     capture_output=True, text=True).stdout.strip()
                if out != "none":
                    break
                en2_counter += 1
                en2 = en2_counter.to_bytes(4, "big")
                hdr76 = header76()
            nonces = [int.from_bytes(bytes.fromhex(out), "little")]
        else:
            nonces = range(1 << 32)
        for nonce in nonces:
            n = nonce.to_bytes(4, "little")
            hdr = hdr76 + n
            if int.from_bytes(powh(hdr), "little") <= target:
                params = [user, jid, en2.hex(), ntime, n[::-1].hex()] + ([bits_sent] if bits_sent else [])
                sid = send("mining.submit", params)
                pending[sid] = {"job": jid, "nonce": n[::-1].hex(), "hash": powh(hdr)[::-1].hex()}
                submitted += 1
                # Enough shares in flight; otherwise keep going on this job, as a share that is
                # not a block brings no new job
                if submitted >= want:
                    break
    s.close()
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
