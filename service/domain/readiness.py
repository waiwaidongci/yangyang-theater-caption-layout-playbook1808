"""Batch readiness rechecks of caption screen guides for one venue and firmware window.

A review is issued per venue and firmware window against the currently active
edition. Every screen is evaluated against one complete guide at a time: a
screen only counts as readable when one (locale, track) pool supplies every
required step. Steps can never be assembled across different sources or
languages. The chosen counting policy is ``preferred_locale_only``; the
alternative policy and its cost are documented on every report.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, decisions, index, releases

# Local, in-process evaluation only; no external call is made while rechecking.
DEADLINE_SECONDS = 5
COUNTING_POLICY = "preferred_locale_only"
MAX_SCREENS = 48
POLICY_COST = (
    "preferred_locale_only: screens whose preferred locale is incomplete are not "
    "counted as readable even when an alternative language has a complete guide; "
    "the rejected alternative, alternative_language_complete, would count those "
    "screens as usable but over-reports readable screens and hides preferred-locale gaps."
)

STATUS_READY = "ready"
STATUS_SWITCHABLE = "switchable"
STATUS_INCOMPLETE = "incomplete"
STATUS_CONFLICT = "conflict"
STATUS_UNAVAILABLE = "unavailable"


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS readiness_reviews (
        shelf TEXT NOT NULL REFERENCES live_shelf(id), batch TEXT NOT NULL,
        digest TEXT NOT NULL, report TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,batch)
    )""")


def _identifiers(raw, field, minimum, maximum):
    return decisions.keys(raw[field], releases.key, minimum, maximum)


def _window(raw):
    value = raw["window"]
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("window must be a two-endpoint firmware interval")
    left = releases.integer(value[0], 0, 199)
    return [left, releases.integer(value[1], left + 1, 200)]


def _parse_request(raw):
    releases.fields(raw, ("shelf", "batch", "actor", "channel", "venue", "control", "stage",
                          "locale", "languages", "window", "screens", "words"))
    batch = releases.key(raw["batch"])
    request = {
        "shelf": releases.key(raw["shelf"]),
        "actor": releases.key(raw["actor"]),
        "channel": releases.key(raw["channel"]),
        "venue": releases.key(raw["venue"]),
        "control": decisions.choice(raw["control"], decisions.CONTROLS),
        "stage": decisions.choice(raw["stage"], decisions.STAGES),
        "locale": releases.key(raw["locale"]).lower(),
        "languages": decisions.keys(raw["languages"], lambda item: releases.key(item).lower(), 1, 4),
        "window": _window(raw),
        "screens": _identifiers(raw, "screens", 1, MAX_SCREENS),
        "words": releases.text(raw["words"], 160),
    }
    if request["locale"] in request["languages"]:
        raise ValueError("The main locale cannot be one of its alternative languages")
    return batch, request


def _question(base, screen, firmware, locale, languages):
    return {"words": base["words"], "venue": base["venue"], "screen": screen,
            "control": base["control"], "stage": base["stage"], "locale": locale,
            "languages": languages, "firmware": firmware}


def _screen_report(db, base, reader, screen):
    preferred = _question(base, screen, base["window"][0], base["locale"], [])
    preferred_answer = index.answer(db, {"shelf": base["shelf"], "actor": reader.actor,
                                         "channel": base["channel"], "query": preferred})
    decision = preferred_answer["decision"]
    common = {"screen": screen, "edition": preferred_answer["edition"]}
    missing = list(decision.get("missing", []))
    conflicts = list(decision.get("conflicts", []))
    if decision["state"] == "self_service_path" and decision["issuable"]:
        return common | {"status": STATUS_READY, "locale": decision["locale"], "track": decision["track"],
                         "missing": [], "conflicts": [], "switchable": False, "switch_locale": None}
    # A preferred-locale guide must be completed within one (locale, track) pool;
    # steps can never be assembled across sources or languages. Alternative
    # languages are evaluated only as whole, separately counted guides.
    for alternative in base["languages"]:
        alternate = _question(base, screen, base["window"][0], alternative, [])
        alternate_answer = index.answer(db, {"shelf": base["shelf"], "actor": reader.actor,
                                             "channel": base["channel"], "query": alternate})
        alternate_decision = alternate_answer["decision"]
        if alternate_decision["state"] == "self_service_path" and alternate_decision["issuable"]:
            return common | {"status": STATUS_SWITCHABLE, "locale": base["locale"], "track": None,
                             "missing": missing, "conflicts": conflicts,
                             "switchable": True, "switch_locale": alternate_decision["locale"]}
    if conflicts:
        status = STATUS_CONFLICT
    elif missing:
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_UNAVAILABLE
        missing = list(decisions.PARTS[base["stage"]])
    return common | {"status": status, "locale": base["locale"], "track": None,
                     "missing": missing, "conflicts": conflicts,
                     "switchable": False, "switch_locale": None}


def _gap_steps(base, screens):
    order = {step: offset for offset, step in enumerate(decisions.PARTS[base["stage"]])}
    missing, conflicted = {}, {}
    for row in screens:
        for step in row["missing"]:
            missing.setdefault(step, []).append(row["screen"])
        for step in row["conflicts"]:
            conflicted.setdefault(step, []).append(row["screen"])
    summary = lambda groups: [
        {"step": step, "screen_count": len(names), "screens": sorted(names)}
        for step, names in sorted(groups.items(), key=lambda item: order[item[0]])
    ]
    return summary(missing), summary(conflicted)


def _build_report(db, base, reader, shelf):
    screens = [_screen_report(db, base, reader, screen) for screen in base["screens"]]
    gap_steps, conflict_steps = _gap_steps(base, screens)
    total = len(screens)
    readable = sum(row["status"] == STATUS_READY for row in screens)
    switchable = sum(row["switchable"] for row in screens)
    return {
        "batch": None,  # filled in by the caller together with replay metadata
        "shelf": base["shelf"],
        "venue": base["venue"],
        "control": base["control"],
        "stage": base["stage"],
        "window": base["window"],
        "edition": shelf["active"],
        "generation": shelf["generation"],
        "profile_epoch": reader.epoch,
        "clock": shelf["clock"],
        "deadline_seconds": DEADLINE_SECONDS,
        "policy": {
            "counting": COUNTING_POLICY,
            "alternative": "alternative_language_complete",
            "cost_note": POLICY_COST,
        },
        "screen_total": total,
        "readable_screens": readable,
        "switchable_screens": switchable,
        "readable_ratio": round(readable / total, 4),
        "readable_percent": round(readable * 100 / total, 2),
        "gap_steps": gap_steps,
        "conflict_steps": conflict_steps,
        "screens": screens,
    }


def run(db, raw):
    batch, base = _parse_request(raw)
    shelf = releases.head(db, base["shelf"])
    reader = audiences.require(db, shelf, base["actor"], base["channel"])
    digest = payload_hash(raw)
    previous = db.execute("SELECT * FROM readiness_reviews WHERE shelf=? AND batch=?",
                          (base["shelf"], batch)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "review_batch_conflict",
                               "The review batch already exists with different input")
        return json.loads(previous["report"]) | {"replayed": True}
    report = _build_report(db, base, reader, shelf)
    report["batch"] = batch
    db.execute("INSERT INTO readiness_reviews VALUES(?,?,?,?,CURRENT_TIMESTAMP)",
               (base["shelf"], batch, digest, encode(report)))
    return report | {"replayed": False}


def read_report(db, raw):
    releases.fields(raw, ("shelf", "batch"))
    shelf = releases.head(db, raw["shelf"])
    row = db.execute("SELECT report FROM readiness_reviews WHERE shelf=? AND batch=?",
                     (shelf["id"], releases.key(raw["batch"]))).fetchone()
    if row is None:
        raise ServiceError(404, "review_unknown", "The readiness review batch has not run")
    return json.loads(row["report"])
