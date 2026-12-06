"""Pre-switch sample walks that prove candidate revisions diverge on old receipts."""
import json

from . import assignment, registry
from .registry import encode, key, text

MAX_CANDIDATES = 8


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_walk_campaign(
            journey TEXT NOT NULL, experiment TEXT NOT NULL,
            candidates TEXT NOT NULL,
            PRIMARY KEY(journey, experiment)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_walk_ticket(
            seq INTEGER PRIMARY KEY,
            ticket TEXT NOT NULL UNIQUE,
            journey TEXT NOT NULL, experiment TEXT NOT NULL,
            event TEXT NOT NULL REFERENCES rail_decisions(event),
            versions TEXT NOT NULL, plans TEXT NOT NULL, pairs TEXT NOT NULL,
            paths TEXT,
            UNIQUE(journey, experiment, event)
        )
    """)


def candidate_list(db, journey_id, experiment, value):
    if not isinstance(value, list) or not 2 <= len(value) <= MAX_CANDIDATES:
        raise ValueError("Provide two to eight candidate revisions")
    if any(type(item) is not int for item in value):
        raise ValueError("Candidate revisions must be integers")
    candidates = sorted(value)
    if len(set(candidates)) != len(candidates):
        raise ValueError("Candidate revisions cannot repeat")
    revisions = [registry.get_revision(db, journey_id, experiment, item) for item in candidates]
    if len({item["layer"] for item in revisions}) != 1:
        raise ValueError("Candidate revisions must stay in one layer")
    return candidates


def campaign_row(db, journey_id, experiment):
    row = db.execute(
        "SELECT candidates FROM rail_walk_campaign WHERE journey=? AND experiment=?",
        (journey_id, experiment)).fetchone()
    if row is None:
        raise ValueError("Configure candidate revisions before sampling walks")
    return json.loads(row["candidates"])


def scope_receipts(db, journey_id, revisions):
    layer = revisions[0]["layer"]
    markets = sorted({market for item in revisions for market in item["markets"]})
    marks = ",".join("?" for _ in markets)
    rows = db.execute(f"""
        SELECT event, seq, snapshot FROM rail_decisions
        WHERE journey=? AND layer=? AND market IN ({marks}) ORDER BY seq
    """, (journey_id, layer, *markets))
    return [{"event": row["event"], "sequence": row["seq"],
             "decision": json.loads(row["snapshot"])} for row in rows]


def planned_plans(seed, journey_id, experiment, default, revisions, decision):
    plans = {}
    for item in revisions:
        in_slot = item["slot_start"] <= decision["layer_bucket"] < item["slot_end"]
        if decision["market"] not in item["markets"] or not in_slot:
            plans[item["revision"]] = default
            continue
        arm = assignment.number(seed, "arm-v1", journey_id, decision["rider_hash"],
                                decision["market"], experiment)
        plans[item["revision"]] = assignment.arm_choice(item["alternatives"], arm)
    return plans


def pairs_of(plans):
    revisions = sorted(plans)
    return {(a, b) for index, a in enumerate(revisions) for b in revisions[index + 1:]
            if plans[a] != plans[b]}


def pair_list(pairs):
    return [list(pair) for pair in sorted(pairs)]


def parse_ticket(row):
    return {
        "ticket": row["ticket"], "event": row["event"],
        "versions": json.loads(row["versions"]),
        "plans": json.loads(row["plans"]),
        "pairs": [tuple(pair) for pair in json.loads(row["pairs"])],
        "paths": json.loads(row["paths"]) if row["paths"] is not None else None,
    }


def context(db, journey_id, experiment):
    candidates = campaign_row(db, journey_id, experiment)
    revisions = [registry.get_revision(db, journey_id, experiment, item) for item in candidates]
    base = registry.journey(db, journey_id)
    receipts = scope_receipts(db, journey_id, revisions)
    plans = {}
    if receipts:
        seed_row = db.execute("SELECT salt FROM rail_assignment_seed WHERE journey=?",
                              (journey_id,)).fetchone()
        seed = seed_row["salt"].encode("utf-8")
        for receipt in receipts:
            plans[receipt["event"]] = planned_plans(
                seed, journey_id, experiment, base["default_plan"], revisions, receipt["decision"])
    tickets = [parse_ticket(row) for row in db.execute(
        "SELECT * FROM rail_walk_ticket WHERE journey=? AND experiment=? ORDER BY seq",
        (journey_id, experiment))]
    return {"candidates": candidates, "receipts": receipts, "plans": plans, "tickets": tickets}


def status(db, journey_id, experiment):
    ctx = context(db, journey_id, experiment)
    candidates = set(ctx["candidates"])
    required = set()
    for receipt in ctx["receipts"]:
        required |= pairs_of(ctx["plans"][receipt["event"]])
    verified, in_flight = set(), set()
    returned = 0
    for ticket in ctx["tickets"]:
        current = {pair for pair in ticket["pairs"] if set(pair) <= candidates}
        if ticket["paths"] is None:
            in_flight |= current
        else:
            returned += 1
            for a, b in current:
                if ticket["paths"][str(a)] != ticket["paths"][str(b)]:
                    verified.add((a, b))
    open_pairs = required - verified - in_flight
    used = {ticket["event"] for ticket in ctx["tickets"]}
    coverable = set()
    for receipt in ctx["receipts"]:
        if receipt["event"] not in used:
            coverable |= pairs_of(ctx["plans"][receipt["event"]])
    return {
        "journey": journey_id, "experiment": experiment,
        "candidates": ctx["candidates"],
        "receipt_count": len(ctx["receipts"]),
        "required_pairs": pair_list(required),
        "verified_pairs": pair_list(verified & required),
        "in_flight_pairs": pair_list(in_flight & required - verified),
        "open_pairs": pair_list(open_pairs),
        "uncoverable_pairs": pair_list(open_pairs - coverable),
        "tickets_issued": len(ctx["tickets"]) - returned,
        "tickets_returned": returned,
        "complete": required <= verified,
    }


def save_campaign(db, data):
    journey_id = key(data.get("journey"), "journey")
    registry.journey(db, journey_id)
    experiment = key(data.get("experiment"), "experiment")
    candidates = candidate_list(db, journey_id, experiment, data.get("candidates"))
    db.execute("""
        INSERT INTO rail_walk_campaign VALUES(?,?,?) ON CONFLICT(journey,experiment)
        DO UPDATE SET candidates=excluded.candidates
    """, (journey_id, experiment, encode(candidates)))
    return status(db, journey_id, experiment)


def show_status(db, data):
    journey_id = key(data.get("journey"), "journey")
    experiment = key(data.get("experiment"), "experiment")
    return status(db, journey_id, experiment)


def minimum_cover(items, target):
    """Exact smallest set of receipts whose distinguished pairs union to target."""
    pairs = sorted({pair for _, covered in items for pair in covered})
    bit = {pair: 1 << index for index, pair in enumerate(pairs)}
    entries, seen = [], set()
    for receipt, covered in sorted(items, key=lambda entry: (-len(entry[1]), entry[0]["sequence"])):
        mask = 0
        for pair in covered:
            mask |= bit[pair]
        if mask and mask not in seen:
            seen.add(mask)
            entries.append((receipt, mask))
    full = (1 << len(pairs)) - 1
    suffix = [0] * (len(entries) + 1)
    for index in range(len(entries) - 1, -1, -1):
        suffix[index] = suffix[index + 1] | entries[index][1]
    best = None

    def search(index, covered, chosen):
        nonlocal best
        if covered == full:
            if best is None or len(chosen) < len(best):
                best = chosen
            return
        if index == len(entries) or covered | suffix[index] != full:
            return
        if best is not None:
            remaining = (full & ~covered).bit_count()
            widest = max((entries[i][1] & ~covered).bit_count() for i in range(index, len(entries)))
            if not widest or len(chosen) + -(-remaining // widest) >= len(best):
                return
        search(index + 1, covered | entries[index][1], chosen + [entries[index][0]])
        search(index + 1, covered, chosen)

    search(0, 0, [])
    return best


def create_ticket(db, journey_id, experiment, ctx, receipt):
    plans = ctx["plans"][receipt["event"]]
    pairs = pairs_of(plans)
    row = db.execute("SELECT COALESCE(MAX(seq),0)+1 AS next_seq FROM rail_walk_ticket").fetchone()
    code = f"walk-{row['next_seq']:06d}"
    db.execute("""
        INSERT INTO rail_walk_ticket(seq,ticket,journey,experiment,event,versions,plans,pairs)
        VALUES(?,?,?,?,?,?,?,?)
    """, (row["next_seq"], code, journey_id, experiment, receipt["event"],
          encode(ctx["candidates"]), encode(plans), encode(pair_list(pairs))))
    return {
        "ticket": code, "event": receipt["event"], "sequence": receipt["sequence"],
        "versions": ctx["candidates"], "plans": plans, "pairs": pair_list(pairs),
        "state": "issued",
    }


def issue(db, data):
    journey_id = key(data.get("journey"), "journey")
    experiment = key(data.get("experiment"), "experiment")
    current = status(db, journey_id, experiment)
    open_pairs = {tuple(pair) for pair in current["open_pairs"]}
    created = []
    if open_pairs:
        ctx = context(db, journey_id, experiment)
        used = {ticket["event"] for ticket in ctx["tickets"]}
        items = []
        for receipt in ctx["receipts"]:
            if receipt["event"] in used:
                continue
            covered = pairs_of(ctx["plans"][receipt["event"]]) & open_pairs
            if covered:
                items.append((receipt, covered))
        for receipt in minimum_cover(items, open_pairs) or []:
            created.append(create_ticket(db, journey_id, experiment, ctx, receipt))
    final = status(db, journey_id, experiment)
    return {**final, "created": created, "created_count": len(created),
            "waiting": not created and bool(final["in_flight_pairs"])}


def outcomes(ticket, candidates, paths):
    verified, same = [], []
    for a, b in ticket["pairs"]:
        if a in candidates and b in candidates:
            (verified if paths[str(a)] != paths[str(b)] else same).append((a, b))
    return verified, same


def record(db, data):
    code = text(data.get("ticket"), "ticket", 40)
    row = db.execute("SELECT * FROM rail_walk_ticket WHERE ticket=?", (code,)).fetchone()
    if row is None:
        raise ValueError("Unknown test-walk ticket")
    ticket = parse_ticket(row)
    raw = data.get("paths")
    if not isinstance(raw, dict):
        raise ValueError("Record the actual walked path of each issued version")
    if set(raw) != {str(version) for version in ticket["versions"]}:
        raise ValueError("Walked paths must cover exactly the issued versions")
    paths = {name: key(plan, "walked path") for name, plan in raw.items()}
    if ticket["paths"] is not None:
        if ticket["paths"] != paths:
            raise ValueError("A returned test-walk ticket keeps its original walked paths")
    else:
        db.execute("UPDATE rail_walk_ticket SET paths=? WHERE seq=?", (encode(paths), row["seq"]))
    candidates = set(campaign_row(db, row["journey"], row["experiment"]))
    verified, same = outcomes(ticket, candidates, paths)
    final = status(db, row["journey"], row["experiment"])
    return {
        "ticket": code, "state": "returned", "paths": paths,
        "verified_pairs": pair_list(verified),
        "same_path_pairs": pair_list(same),
        "open_pairs": final["open_pairs"],
        "complete": final["complete"],
    }


def show_ticket(db, data):
    code = text(data.get("ticket"), "ticket", 40)
    row = db.execute("SELECT * FROM rail_walk_ticket WHERE ticket=?", (code,)).fetchone()
    if row is None:
        raise ValueError("Unknown test-walk ticket")
    ticket = parse_ticket(row)
    detail = {
        "ticket": ticket["ticket"], "journey": row["journey"], "experiment": row["experiment"],
        "event": ticket["event"], "versions": ticket["versions"],
        "plans": ticket["plans"], "pairs": pair_list(ticket["pairs"]),
        "state": "issued" if ticket["paths"] is None else "returned",
        "paths": ticket["paths"],
    }
    if ticket["paths"] is not None:
        candidates = set(campaign_row(db, row["journey"], row["experiment"]))
        verified, same = outcomes(ticket, candidates, ticket["paths"])
        detail["verified_pairs"] = pair_list(verified)
        detail["same_path_pairs"] = pair_list(same)
    return detail
