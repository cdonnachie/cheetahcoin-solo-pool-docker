"""Settings changed on the pool's page, kept in a JSON file and applied without a restart."""
import json
import logging
import os
import re

log = logging.getLogger("settings")

NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{0,32}$")
# Difficulty 1024 gives a 1 TH/s Bitaxe a share every few seconds; vardiff moves from there
START_MIN, START_MAX = 0.001, 1e9
# Seconds before the clock reaches the cheetah rule that a job may claim it, with a timestamp
# that far ahead. Nodes refuse a block more than 30 s in their future, so 26 leaves 4 s for
# clocks that disagree.
EARLY_MAX = 26
DEFAULTS = {"name": "", "startDifficulty": 1024.0, "earlyCheetah": EARLY_MAX}


class Settings:
    def __init__(self, path: str, default_start: float, default_early: int = EARLY_MAX):
        self.path = path
        self.values = dict(DEFAULTS, startDifficulty=default_start,
                           earlyCheetah=max(0, min(int(default_early), EARLY_MAX)))
        try:
            with open(path) as f:
                saved = json.load(f)
            if self.validate(saved) is None:
                # A file from before a setting existed keeps that setting's default
                self.values.update({k: saved[k] for k in DEFAULTS if k in saved})
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.warning("Could not read %s (%s); using the defaults", path, e)

    @staticmethod
    def validate(v) -> str | None:
        if not isinstance(v, dict):
            return "Expected the settings as JSON."
        name = v.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            return "The name may have up to 32 letters, digits, spaces, dots, dashes and underscores."
        d = v.get("startDifficulty")
        if not isinstance(d, (int, float)) or isinstance(d, bool) or not START_MIN <= d <= START_MAX:
            return f"The starting difficulty must be a number from {START_MIN:g} to {START_MAX:g}."
        e = v.get("earlyCheetah", EARLY_MAX)
        if not isinstance(e, int) or isinstance(e, bool) or not 0 <= e <= EARLY_MAX:
            return f"The early cheetah start must be a whole number of seconds from 0 to {EARLY_MAX}."
        return None

    def save(self, v: dict) -> str | None:
        error = self.validate(v)
        if error:
            return error
        values = {"name": v["name"].strip(), "startDifficulty": float(v["startDifficulty"]),
                  "earlyCheetah": int(v.get("earlyCheetah", self.values["earlyCheetah"]))}
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(values, f)
        os.replace(tmp, self.path)
        self.values = values
        return None

    def coinbase_tag(self) -> bytes:
        name = self.values["name"]
        return f"/cheetah-solo/{name}/".encode() if name else b"/cheetah-solo/"

    def start_difficulty(self) -> float:
        return self.values["startDifficulty"]

    def early_cheetah(self) -> int:
        return self.values["earlyCheetah"]
