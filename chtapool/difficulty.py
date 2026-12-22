"""Cheetahcoin's time-dependent difficulty (GetNextWorkRequired in src/pow.cpp, randomSpike).

Between retargets the difficulty a block needs depends on its own timestamp:
  * more than two block spacings after the previous block: "cheetah" difficulty, far below normal;
  * within a band around the previous block's time: by a rule on the timestamps and height,
    sometimes "spike" difficulty, which nothing can mine in practice;
  * otherwise the last normal difficulty.

So a header's bits are only right for its own ntime. The pool fixes ntime per job, computes the
bits here, and picks an ntime that does not land on a spike.

Only the eras the pool can meet are here: the current mainnet rules (v1.14.x, after height
5221830) and the first rules (v1.6.x, heights 21 to 216200), which are what testnet and regtest
run under. Anything else raises, and the pool falls back to the node's own template."""
from dataclasses import dataclass


def compact_to_int(bits: int) -> int:
    exp, mant = bits >> 24, bits & 0x7FFFFF
    return mant >> (8 * (3 - exp)) if exp <= 3 else mant << (8 * (exp - 3))


def int_to_compact(n: int) -> int:
    """arith_uint256::GetCompact for a non-negative number."""
    size = (n.bit_length() + 7) // 8
    if size <= 3:
        compact = n << (8 * (3 - size))
    else:
        compact = n >> (8 * (size - 3))
    if compact & 0x00800000:
        compact >>= 8
        size += 1
    return compact | (size << 24)


@dataclass(frozen=True)
class Era:
    after_height: int  # applies when the previous block's height is above this
    cheetah_mul: int  # cheetah target = powLimit * mul / div
    cheetah_div: int
    spike_div: int  # spike target = powLimit / spike_div
    # (seconds outside which the rule is decided, spike test) from the widest band inward;
    # a test takes (two-back time + ntime + previous height) and says whether it is a spike
    bands: tuple
    walk_skips_spike: bool  # whether the walk back to the last normal block passes spikes too


_EVERY_OTHER = lambda s: s % 2 != 0  # noqa: E731

ERAS = (
    Era(5221830, 500, 1, 20_000_000_000, (
        (80, None),
        (60, lambda s: s % 8 == 0),
        (20, lambda s: s % 4 == 0),
        (1, _EVERY_OTHER),
        (-1, lambda s: s % 4 != 0),
    ), True),
    # Heights 216200 to 5221830 have rules of their own, which the pool never meets.
    Era(216200, 0, 1, 0, (), False),
    Era(20, 1, 1, 100_000_000_000, (
        (18, None),
        (-1, _EVERY_OTHER),
    ), False),
)


@dataclass
class Tip:
    """What the rules read from the chain, from the previous block back."""
    height: int  # of the previous block
    time: int  # of the previous block
    time_two_back: int  # of the block two below the previous one (pindexLast->pprev->pprev)
    last_normal_bits: int  # what the walk back over cheetah (and spike) blocks lands on
    interval: int  # blocks between retargets
    spacing: int  # target seconds between blocks
    pow_limit: int


class UnknownEra(Exception):
    pass


def era_for(height: int) -> Era | None:
    for era in ERAS:
        if height > era.after_height:
            if not era.bands:
                raise UnknownEra(f"no difficulty rules here for height {height}")
            return era
    return None


def special_bits(era: Era, pow_limit: int):
    cheetah = int_to_compact(pow_limit * era.cheetah_mul // era.cheetah_div)
    spike = int_to_compact(pow_limit // era.spike_div)
    return cheetah, spike


def is_retarget(tip: Tip) -> bool:
    return (tip.height + 1) % tip.interval == 0


def bits_for(tip: Tip, ntime: int) -> int:
    """The bits a block on this tip with this timestamp must carry. Not for a retarget block,
    whose bits do not depend on its time (take the node's)."""
    era = era_for(tip.height)
    if era is None:
        return tip.last_normal_bits
    cheetah, spike = special_bits(era, tip.pow_limit)
    if ntime > tip.time + tip.spacing * 2:
        return cheetah
    seed = tip.time_two_back + ntime + tip.height
    for edge, spikes in era.bands:
        if ntime > tip.time + edge or ntime < tip.time - edge:
            if spikes is not None and spikes(seed & 0xFFFFFFFF):
                return spike
            return tip.last_normal_bits
    raise AssertionError("bands end at -1, which every ntime is outside")


def kind(tip: Tip, bits: int) -> str:
    era = era_for(tip.height)
    if era is None:
        return "normal"
    cheetah, spike = special_bits(era, tip.pow_limit)
    return "cheetah" if bits == cheetah else "spike" if bits == spike else "normal"


def choose_ntime(tip: Tip, now: int, earliest: int, latest: int, ceiling: int = 0) -> int:
    """The timestamp for a job made at `now`: `now` itself unless that is a spike, in which case
    the nearest earlier second that is not, no earlier than `earliest` (the node's mintime).
    `latest` is an upper bound the caller allows (for an early cheetah block); 0 for none.

    When no earlier second will do, the nearest later one up to `ceiling` (0 for none). Other
    miners stamp blocks up to 30 s ahead, so in a reset the node's mintime is often past our
    clock and the only allowed second can be a spike, work no miner can finish."""
    ntime = max(now, earliest)
    if latest and latest > ntime:
        ntime = latest
    if kind(tip, bits_for(tip, ntime)) != "spike":
        return ntime
    for t in range(ntime - 1, earliest - 1, -1):
        if kind(tip, bits_for(tip, t)) != "spike":
            return t
    for t in range(ntime + 1, ceiling + 1):
        if kind(tip, bits_for(tip, t)) != "spike":
            return t
    return ntime


def next_change(tip: Tip, ntime: int) -> int | None:
    """When a job made later would get easier work than one made at `ntime`: the first second
    the cheetah rule applies, if that is still ahead."""
    if era_for(tip.height) is None:
        return None
    at = tip.time + tip.spacing * 2 + 1
    return at if ntime < at else None
