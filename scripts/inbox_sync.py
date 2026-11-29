#!/usr/bin/env python3
"""Email replies -> funnel updates, with you confirming each one. This script never reads your mail.

Claude reads your mailbox (read-only) through the inbox-sync skill and hands over a list of proposals; this script matches them to
tracker rows, stores them in data/inbox_proposals.json, and applies one only when you press Accept in the dashboard
(or run --accept). Nothing changes your stats until then.

  inbox_sync.py --rows                 Applied/Interviewing rows to look for (id, company, role, applied date) as JSON
  inbox_sync.py --cursor [DATE]        print, or set, the date of the last mailbox check (the skill searches from there)
  inbox_sync.py --submit FILE          store proposals: [{"row","kind","date","subject","from","snippet","message_id"}]
  inbox_sync.py --list                 pending proposals
  inbox_sync.py --accept ID | --dismiss ID
kind is one of: rejection, recruiter_reply, interview_invite, offer, other.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_jobs as lj  # noqa: E402
import journey  # noqa: E402

FILE = os.path.join(lj.ROOT, "data", "inbox_proposals.json")
STATE = os.path.join(lj.ROOT, "data", "inbox_state.json")
KINDS = ("rejection", "recruiter_reply", "interview_invite", "offer", "other")
LABEL = {"rejection": "Rejection", "recruiter_reply": "A person replied", "interview_invite": "Interview / call invite",
         "offer": "Offer", "other": "Other (adds a note)"}


def _s(v, n):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def load():
    try:
        return json.load(open(FILE))
    except (OSError, ValueError):
        return []


def save(rows):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    lj.atomic_write(FILE, json.dumps(rows, indent=1))


def cursor(set_to=None):
    st = {}
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        pass
    if set_to:
        if not journey.DATE_RE.fullmatch(set_to):
            raise ValueError("use YYYY-MM-DD")
        st["last_check"] = set_to
        lj.atomic_write(STATE, json.dumps(st))
    return st.get("last_check", "")


def rows_to_check():
    """What the skill should look for: every open application, with the date it went out (search mail from then)."""
    seen = {v["id"]: v for v in lj.load_seen().values() if v.get("id")}
    out = []
    for r in lj.table_rows(lj.read_jobs()):
        if lj.statuses.group(r["Status"]) in ("Applied", "Interviewing"):
            v = seen.get(r["ID"], {})
            out.append({"id": r["ID"], "company": r["Company"], "role": r["Role"], "status": r["Status"], "applied": journey.applied_on(v)})
    return out


def submit(items):
    have = {p["message_id"] for p in load() if p.get("message_id")}
    ids = {r["id"] for r in rows_to_check()}
    rows, added, skipped = load(), 0, []
    for it in items:
        row, kind, mid = str(it.get("row", "")), it.get("kind"), _s(it.get("message_id"), 80)
        if row not in ids:
            skipped.append(f"{row}: not an Applied/Interviewing row")
        elif kind not in KINDS:
            skipped.append(f"{row}: unknown kind {kind}")
        elif mid and mid in have:
            skipped.append(f"{row}: already proposed")
        else:
            date = _s(it.get("date"), 10)
            rows.append({"pid": f"{row}-{len(rows) + 1}-{mid[-6:] or 'x'}", "row": row, "kind": kind, "date": date if journey.DATE_RE.fullmatch(date) else lj.TODAY,
                         "subject": _s(it.get("subject"), 160), "from": _s(it.get("from"), 120), "snippet": _s(it.get("snippet"), 400),
                         "message_id": mid, "state": "pending"})
            added += 1
            if mid:
                have.add(mid)
    save(rows)
    return f"Stored {added} proposal(s)." + (" Skipped: " + "; ".join(skipped) if skipped else "")


def pending():
    names = {r["ID"]: (r["Company"], r["Role"]) for r in lj.table_rows(lj.read_jobs())}
    return [{**p, "company": names.get(p["row"], ("?", ""))[0], "role": names.get(p["row"], ("", ""))[1], "label": LABEL[p["kind"]]}
            for p in load() if p["state"] == "pending"]


def resolve(pid, action):
    rows = load()
    p = next((x for x in rows if x["pid"] == pid and x["state"] == "pending"), None)
    if p is None:
        raise ValueError("no such pending proposal")
    if action == "dismiss":
        p["state"] = "dismissed"
        save(rows)
        return "Dismissed."
    jid, d, k = p["row"], p["date"], p["kind"]
    note = f"{p['subject']}: {p['snippet']}"[:380]
    if k == "rejection":
        msg = journey.record_rejection(jid, {"cause": "Unknown / generic", "how": "Email", "date": d, "stated": p["snippet"] or p["subject"]})
        msg += " Open the row's Journey section to set the real cause."
    elif k in ("recruiter_reply", "interview_invite"):
        journey.add_event(jid, {"type": "Recruiter intro" if k == "recruiter_reply" else "Recruiter call", "date": d,
                                "result": "Waiting" if k == "interview_invite" else "Passed", "notes": note})
        row = next((r for r in lj.table_rows(lj.read_jobs()) if r["ID"] == jid), {})
        if lj.statuses.group(row.get("Status", "")) == "Applied":
            lj.set_statuses([{"id": jid, "status": "Interviewing"}])
        msg = "Event added; status moved to Interviewing."
    elif k == "offer":
        msg = journey.add_event(jid, {"type": "Offer", "date": d, "result": "Passed", "notes": note})
    else:
        msg = lj.add_note(jid, f"Email {d}: {note}")
    p["state"] = "applied"
    save(rows)
    return msg


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--rows", action="store_true")
    g.add_argument("--cursor", nargs="?", const="", metavar="DATE")
    g.add_argument("--submit", metavar="FILE")
    g.add_argument("--list", action="store_true")
    g.add_argument("--accept", metavar="ID")
    g.add_argument("--dismiss", metavar="ID")
    a = ap.parse_args()
    if a.rows:
        print(json.dumps(rows_to_check(), indent=1))
    elif a.cursor is not None:
        print(cursor(a.cursor or None))
    elif a.submit:
        print(submit(json.load(open(a.submit))))
    elif a.list:
        for p in pending():
            print(f"{p['pid']} | #{p['row']} {p['company']} | {p['label']} | {p['date']} | {p['subject']}")
    else:
        print(resolve(a.accept or a.dismiss, "accept" if a.accept else "dismiss"))


if __name__ == "__main__":
    main()
