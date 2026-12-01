# -*- coding: utf-8 -*-
"""Offline harness for the main.py Telegram handlers, end to end up to the model call.

Drives the real handlers (age -> walk-down -> ticks -> Submit -> skip observations)
with a fake bot, a fake Redis and a stubbed model, and captures the VERIFIED FACTS
block the model would receive. No network, no API calls:

    python tests/test_report_flow.py                     # assert expected counts
    python tests/test_report_flow.py --snapshot out.json # also dump per-case facts

Sweep: every age 0-60 months x every walk-down depth from the chronological band
down to Birth to 3 months x five tick patterns on the band the clinician stops at.
"""

import ast
import json
import os
import re
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

# Set before importing main so load_dotenv() cannot supply real values.
os.environ.update({
    "BOT_TOKEN": "123456:OFFLINE",
    "TO_EMAIL": "[]",
    "OPENAI_API_KEY": "offline-harness",
    "WEBHOOK_SECRET": "offline-harness",
    "REDIS_URL": "redis://127.0.0.1:1/0",
})

import main  # noqa: E402
import screening_logic as sl  # noqa: E402
from milestone_domains import MILESTONE_DOMAINS  # noqa: E402

CHAT_ID = 4242
PATTERNS = ["none", "one", "half", "all_but_one", "all"]


class FakeRedis(object):
    def __init__(self):
        self.store = {}

    def set(self, key, value, **_):
        self.store[str(key)] = str(value).encode("utf-8")

    def get(self, key):
        return self.store.get(str(key))


class FakeBot(object):
    """Only the bot methods the screening flow calls."""

    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, **_):
        self.sent.append(text)
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=len(self.sent))

    def edit_message_reply_markup(self, *_, **__):
        pass

    def register_next_step_handler(self, *_, **__):
        pass


captured = {}


def fake_model(message, age, observations, facts=None):
    captured["facts"] = facts
    return "OFFLINE REPORT"


main.r = FakeRedis()
main.bot = FakeBot()
main.get_age_from_gpt = lambda text: int(text)
main.generate_recommendations_new = fake_model


def msg(text=""):
    return SimpleNamespace(chat=SimpleNamespace(id=CHAT_ID), text=text, message_id=1)


def call(data):
    return SimpleNamespace(data=data, message=msg())


def user_data():
    return ast.literal_eval(main.r.get(CHAT_ID).decode("utf-8"))


def tick_indices(pattern, size):
    return {
        "none": [],
        "one": [0],
        "half": list(range(size // 2)),
        "all_but_one": list(range(size - 1)),
        "all": list(range(size)),
    }[pattern]


def run_flow(age, depth, pattern):
    """Run one screening through the real handlers; return (facts, result)."""
    captured.clear()
    main.get_child_name(msg("Test Child"))
    main.get_child_age(msg(str(age)))
    for _ in range(depth):
        main.show_previous_milestones(call("previous_milestones"))

    band = user_data()["age_group"]
    for idx in tick_indices(pattern, len(main.checklist_options[band])):
        main.toggle_checklist(call("toggle_%d" % idx))

    # A fully ticked band makes the bot advance one band; the clinician then
    # presses Submit again. Bounded by the number of bands.
    for _ in range(len(sl.BANDS) + 1):
        main.submit_checklist(call("submit_checklist"))
        if "formatted_checklist" in user_data():
            break
    else:
        raise AssertionError("Submit never reached the observations step")

    main.skip_observations(call("skip_observations"))
    facts = captured.get("facts")
    if facts is None:
        raise AssertionError("model was not called for age %d depth %d %s" % (age, depth, pattern))

    data = user_data()
    result = sl.analyze(data["age"], {int(k): v for k, v in data["checklists"].items()},
                        main.checklist_options, MILESTONE_DOMAINS)
    return facts, result


MET_NONE = re.compile(r"^MILESTONES_MET \(.*\):\n  NONE$", re.M)


def achieved_state(facts):
    """How the 'Milestones Achieved' section is fed to the model."""
    if "MILESTONES_ACHIEVED: NONE" in facts:
        return "omitted"
    if MET_NONE.search(facts) and "MILESTONES_PRESUMED_MET" not in facts:
        return "empty"
    return "filled"


def sweep():
    rows = []
    for age in range(0, sl.MAX_AGE_MONTHS + 1):
        chrono_index = sl.BANDS.index(sl.band_for_age(age))
        for depth in range(chrono_index + 1):
            for pattern in PATTERNS:
                facts, res = run_flow(age, depth, pattern)
                rows.append({
                    "age": age, "depth": depth, "pattern": pattern,
                    "state": achieved_state(facts),
                    "dev_band": res.dev_band_label,
                    "delay": res.delay_text,
                    "unmet": [m[2] for m in res.unmet],
                    "disclosure": res.disclosure_needed,
                    "administered": res.administered_keys,
                    "met_count": len(res.met),
                    "presumed_met": [m[2] for m in getattr(res, "presumed_met", [])],
                    "facts": facts,
                })
    return rows


def main_cli():
    rows = sweep()
    counts = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    none_rows = [r for r in rows if r["pattern"] == "none"]
    none_counts = {}
    for row in none_rows:
        none_counts[row["state"]] = none_counts.get(row["state"], 0) + 1

    print("cases: %d" % len(rows))
    print("achieved section, all cases:        %s" % dict(sorted(counts.items())))
    print("achieved section, nothing ticked:   %s" % dict(sorted(none_counts.items())))

    if "--snapshot" in sys.argv:
        path = sys.argv[sys.argv.index("--snapshot") + 1]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1, ensure_ascii=False)
        print("snapshot: %s" % path)

    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append("%s: expected %r, got %r" % (name, want, got))

    expect("total cases", len(rows), 1925)
    expect("no empty Milestones Achieved", counts.get("empty", 0), 0)
    expect("nothing ticked -> filled", none_counts.get("filled", 0), 324)
    expect("nothing ticked -> omitted", none_counts.get("omitted", 0), 61)

    for row in rows:
        tag = "age %d depth %d %s" % (row["age"], row["depth"], row["pattern"])
        # Omitted only when there is truly nothing to list.
        if row["state"] == "omitted":
            expect(tag + " omitted only below Birth to 3 months",
                   (row["dev_band"], row["met_count"], row["presumed_met"]),
                   ("Below Birth to 3 months", 0, []))
        # Presumed milestones only when the developmental band itself was presumed,
        # and then exactly that band's milestones.
        if row["disclosure"]:
            band = [b for b in sl.BANDS if b.label == row["dev_band"]][0]
            expect(tag + " presumed = dev band", row["presumed_met"],
                   main.checklist_options[band.key])
        else:
            expect(tag + " no presumed without disclosure", row["presumed_met"], [])
        # A presumed band is never also shown as administered.
        if row["presumed_met"]:
            expect(tag + " presumed band not administered",
                   any(b.label == row["dev_band"] and b.key in row["administered"]
                       for b in sl.BANDS), False)

    if failures:
        print("FAILED: %d" % len(failures))
        for f in failures[:40]:
            print("  - %s" % f)
        sys.exit(1)
    print("all report-flow checks pass")


if __name__ == "__main__":
    main_cli()
