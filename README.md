# Cheetahcoin Solo Pool

A solo mining pool for [Cheetahcoin](https://github.com/ShorelineCrypto/cheetahcoin) (CHTA) on your own node: a Stratum v1 server for SHA256d miners and a page that shows them. Each miner logs in with its own Cheetahcoin address, and a block it finds pays that address the whole reward. It is the app behind the Cheetahcoin Solo Pool for umbrelOS, and runs anywhere next to a Cheetahcoin Core node.

## Cheetahcoin's difficulty, and what the pool does about it

Between retargets, the difficulty a Cheetahcoin block needs depends on its own timestamp (`GetNextWorkRequired` in the node's `src/pow.cpp`):

- more than 4 minutes after the previous block, **cheetah** difficulty, 0.002: almost no work, so the block goes to whoever is first;
- within 80 seconds of the previous block's time, by a rule on the timestamps and height, sometimes **spike** difficulty, about 20 billion, which nothing mines in practice;
- otherwise the normal difficulty.

So a header's bits are right only for its own timestamp. The pool:

- gives each job one ntime, with the bits worked out for it, and refuses a share whose ntime was changed (version rolling is fine);
- picks that ntime to avoid spike seconds, stepping back a second or two when the current one is a spike;
- claims cheetah difficulty early: from 215 seconds after the previous block, a job carries the timestamp of the 241st second, 26 seconds ahead of the clock, as other Cheetahcoin pools do. Nodes accept a block up to 30 seconds in their future, so this leaves 4 seconds for clocks that disagree. The Settings tab sets how early, from 0 (wait for the clock) to 26;
- sends a new, clean job the second cheetah difficulty can be claimed, without waiting for the node;
- while a job's difficulty is below a miner's usual share difficulty (cheetah work, and the normal difficulty itself, which on mainnet falls to single figures for hours at a time), gives that miner a share difficulty 200 times below its usual one (but not below the job's), so a block-winning hash reaches the pool within moments instead of being held back, and keeps its usual difficulty for when jobs are harder again;
- submits one block per height: on cheetah work several miners can find one at once, and only the first can join the chain;
- when the node answers a block with "inconclusive", looks at the chain at that height to tell whether the block joined it.

Every template is checked against the node: the bits the pool computes for the node's own `curtime` must be the node's bits, or the pool uses the node's time and bits as they are and logs why. `tests/proposal_check.py` goes further, running the pool's jobs past the node's `getblocktemplate` proposal mode, which checks everything but proof of work.

Otherwise:

- Every connection gets its own coinbase, paying its own address: P2PKH (`C…`) and P2SH (`3…`). Segregated witness is not active on Cheetahcoin, so there is no witness commitment.
- One Python process with one dependency (aiohttp). New blocks are noticed by asking the node every second; the pool makes no connection anywhere but the node.
- Blocks found and the best shares are kept in `pool.json` in the data directory; workers and hashrate start again with the pool.

## Running

```sh
docker run -d -p 54327:54327 -p 3000:3000 -v chta-pool:/data \
  -e RPC_HOST=cheetahcoin-node -e RPC_USER=chta -e RPC_PASS=change-me \
  ghcr.io/cdonnachie/cheetahcoin-solo-pool:1.0.0
```

Point miners at `stratum+tcp://HOST:54327` with the username `CHTA_ADDRESS.worker`. The password is ignored, except that `d=4096` asks for a starting difficulty of 4096.

| Variable | Default | Meaning |
|---|---|---|
| `RPC_HOST`, `RPC_PORT` | `127.0.0.1`, `8536` | The node's RPC |
| `RPC_USER`, `RPC_PASS` | empty | RPC credentials |
| `NETWORK` | `main` | `main`, `test` or `regtest`; which addresses are accepted and which chain rules apply |
| `STRATUM_PORT` | `54327` | Port miners connect to |
| `STRATUM_PUBLIC_PORT` | `STRATUM_PORT` | Port the page tells miners to use, if a mapping changes it |
| `WEB_PORT` | `3000` | Port of the page |
| `DATA_DIR` | `/data` | Where `pool.json` and `settings.json` are kept |
| `START_DIFFICULTY` | `1024` | Starting difficulty until one is set on the page |
| `MIN_DIFFICULTY` | `0.001` | Lowest difficulty vardiff goes to |
| `NTIME_ROLL` | `30` | Seconds between new jobs within a block, for new transactions and time |
| `EARLY_CHEETAH` | `26` | Seconds, up to 26, by which a job claims cheetah difficulty early, until one is set on the page (see above) |
| `MAX_TXS` | `25000` | Most transactions in a job; the rest, and their fees, wait for the next block |
| `TRUSTED_PROXY` | none | Where the proxy in front of the page connects from (host names, or `gateway` for the container's default gateway); only requests from it may change settings |

The page has no login of its own. Run it behind one (umbrelOS puts its login in front of every app) or only on a network you trust. The Settings tab sets the name written into each block's coinbase (`/cheetah-solo/NAME/`), the starting difficulty and how early cheetah work starts; changes apply without a restart.

## Testing

```sh
python -m unittest discover -s tests          # needs aiohttp
```

The unit tests check the difficulty rules second by second against the node's rule as written in `src/pow.cpp`.

On regtest, blocks need difficulty 1 (regtest's genesis bits) and, after height 20, follow the first randomSpike rules, with an 18-second spike window. `tests/regtest_miner.py` is a stratum test miner; with `GRIND` pointing at a build of `tests/grind.c` (`cc -O3 -pthread -o grind tests/grind.c -lcrypto`) it can mine those blocks through the pool. The node's `getblocktemplate` needs a peer even on regtest, and `-maxtipage` set high so a fresh chain does not count as still syncing.

## Licence

MIT, see [LICENSE](LICENSE). The Inter font in `chtapool/static/fonts` is under the SIL Open Font License. The pool icon and banner in `chtapool/static/` (`pool-icon.png`, `pool-banner.jpg`) are Cheetahcoin Solo Pool artwork.
