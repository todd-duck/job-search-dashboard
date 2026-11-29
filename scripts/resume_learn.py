#!/usr/bin/env python3
"""Learn from the edits the candidate makes to generated resumes.

  resume_learn.py --snapshot ID [FOLDER]   keep a copy of the resume exactly as it was generated (done automatically after a prepare run)
  resume_learn.py --scan [--force] [--no-model]  diff every snapshot against the file as it is now, classify the changes, propose rules
  resume_learn.py --report                 what has been learned so far, and how edited resumes did

How it works
  1. After a prepare run the generated .docx is copied to data/resume-snapshots/<ID>.docx (never overwritten: it is the "before").
  2. A scan compares paragraph text of the snapshot with the resume in the application folder. No difference = no edit.
  3. One cheap model call sorts each change: job_specific (keywords/emphasis for that posting: logged, ignored), style (a reusable
     preference), or fact (a number/date/title/tool changed: the candidate must confirm).
  4. A style preference is only proposed once it shows up in 2+ different resumes (REPEAT). A fact change is proposed straight away.
  5. Proposals land in jobs.md > Pending suggestions. Accept writes data/resume-rules.md, which every future prepare run is told to follow.
Nothing is changed automatically, and the master resume is never touched.
"""
import argparse
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import sys
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_jobs as lj  # noqa: E402

DATA = os.path.join(lj.ROOT, "data")
STORE = os.path.join(DATA, "resume_edits.json")
SNAPS = os.path.join(DATA, "resume-snapshots")
RULES = os.path.join(DATA, "resume-rules.md")
STATE = os.path.join(DATA, "state.json")
REPEAT = 2          # distinct resumes a style preference must appear in before it is proposed
SETTLE_SECONDS = 600  # a file edited in the last 10 minutes may still be mid-edit
MAX_CHANGES = 40
MAX_TEXT = 600


# ---------------------------------------------------------------- docx text
def docx_paragraphs(path):
    """Paragraph text of a .docx, whitespace-collapsed, empties dropped. [] when it can't be read."""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return []
    out = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        p = re.sub(r"<w:tab\s*/>|<w:br\s*/>", " ", p)
        t = "".join(re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", p, re.S))
        t = re.sub(r"\s+", " ", html.unescape(t)).strip()
        if t:
            out.append(t)
    return out


def resume_docx(folder):
    """The resume .docx in an application folder (newest one with 'resume' in its name that is not a cover letter)."""
    if not folder or not os.path.isdir(folder):
        return None
    c = [os.path.join(folder, f) for f in os.listdir(folder)
         if f.lower().endswith(".docx") and "resume" in f.lower() and not re.search(r"cover.?letter", f, re.I) and not f.startswith("~$")]
    return max(c, key=os.path.getmtime) if c else None


def diff_paragraphs(before, after):
    """[{'op','before','after'}] for every changed run of paragraphs."""
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        b, a = " / ".join(before[i1:i2]), " / ".join(after[j1:j2])
        if tag == "replace" and len(before[i1:i2]) == len(after[j1:j2]):  # pair paragraphs one-to-one so each edit stands alone
            for x, y in zip(before[i1:i2], after[j1:j2]):
                out.append({"op": "replace", "before": x[:MAX_TEXT], "after": y[:MAX_TEXT]})
        else:
            out.append({"op": tag, "before": b[:MAX_TEXT], "after": a[:MAX_TEXT]})
    return out[:MAX_CHANGES]


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- store
def load_store():
    try:
        return json.load(open(STORE))
    except (OSError, ValueError):
        return {}


def save_store(s):
    lj.atomic_write(STORE, json.dumps(s, indent=1, sort_keys=True))


def _state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- snapshot
def snapshot(jid, folder=None):
    """Keep the generated resume as the 'before'. Returns True when a new snapshot was taken."""
    jid = str(jid)
    store = load_store()
    if jid in store and os.path.exists(os.path.join(SNAPS, f"{jid}.docx")):
        return False
    if not folder:
        folder = next((v.get("prepared") for v in lj.load_seen().values() if v.get("id") == jid), None)
    src = resume_docx(folder)
    if not src:
        return False
    os.makedirs(SNAPS, exist_ok=True)
    shutil.copy2(src, os.path.join(SNAPS, f"{jid}.docx"))
    store[jid] = {"folder": folder, "file": os.path.basename(src), "snap_sha": _sha(src), "taken": time.strftime("%Y-%m-%d %H:%M"),
                  "seen_sha": None, "edited": False, "changes": []}
    save_store(store)
    return True


# ---------------------------------------------------------------- classify
SCHEMA = {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
    "type": "object", "required": ["i", "kind"],
    "properties": {"i": {"type": "integer"}, "kind": {"enum": ["job_specific", "style", "fact"]},
                   "key": {"type": "string"}, "rule": {"type": "string"}, "note": {"type": "string"}}}}}}

SYSTEM = ("You review the edits a job seeker made to an AI-generated, tailored resume, to learn what the generator should do differently. "
          "Classify every numbered change as exactly one kind.\n"
          "- job_specific: keywords, emphasis, ordering or trimming done to fit this one posting (including adding or dropping a skill line for this role).\n"
          "- style: a reusable preference that would apply to any posting: wording habits, banned words or phrases, formatting, length, punctuation, "
          "how the summary or bullets should read. Give `rule` as ONE imperative sentence a resume writer can follow (for example 'Write Python, never Python/Go.') "
          "and `key` as a 2-4 word lowercase-hyphen slug. Reuse an existing key from the list you are given when the preference is the same.\n"
          "- fact: a number, date, title, employer, tool or claim was corrected or changed. Put 'was X, now Y' in `note`.\n"
          "A pure typo fix is job_specific. When unsure between style and job_specific choose job_specific. Be conservative: a wrong rule is worse than a missed one.")


def classify(changes, label, existing_keys):
    import run_cycle as rc
    lines = "\n".join(f"{i}. [{c['op']}] BEFORE: {c['before'] or '(nothing)'}\n   AFTER: {c['after'] or '(removed)'}" for i, c in enumerate(changes))
    prompt = f"Posting: {label}\nExisting style keys: {', '.join(existing_keys) or '(none)'}\n\nChanges:\n{lines}"
    res, ok = rc.claude(prompt, SYSTEM, "sonnet", 0.5, schema=SCHEMA, label="resume_learn")
    if not ok or not isinstance(res, dict):
        return None
    by_i = {x.get("i"): x for x in res.get("items", []) if isinstance(x, dict)}
    out = []
    for i, c in enumerate(changes):
        x = by_i.get(i) or {}
        kind = x.get("kind") if x.get("kind") in ("job_specific", "style", "fact") else "job_specific"
        out.append({**c, "kind": kind, "key": re.sub(r"[^a-z0-9-]+", "-", str(x.get("key", "")).lower()).strip("-")[:40] if kind == "style" else "",
                    "rule": str(x.get("rule", "")).strip()[:300] if kind == "style" else "", "note": str(x.get("note", "")).strip()[:300] if kind == "fact" else ""})
    return out


# ---------------------------------------------------------------- scan
def scan(jids=None, force=False, use_model=True, log=print):
    """Diff snapshots against the current resumes; classify new edits; propose rules. Returns a summary dict."""
    store = load_store()
    rows = {v.get("id"): v for v in lj.load_seen().values() if v.get("id")}
    keys = sorted({c["key"] for e in store.values() for c in e.get("changes", []) if c.get("key")})
    res = {"checked": 0, "edited": 0, "classified": 0, "unreadable": 0, "proposed": 0}
    for jid, e in sorted(store.items()):
        if jids and jid not in jids:
            continue
        snap = os.path.join(SNAPS, f"{jid}.docx")
        folder = (rows.get(jid) or {}).get("prepared") or e.get("folder")
        cur = resume_docx(folder)
        if not os.path.exists(snap):
            continue
        if not cur:
            res["unreadable"] += 1  # folder not reachable from here (e.g. the unattended run lacks access to the applications folder): try again later
            continue
        res["checked"] += 1
        sha = _sha(cur)
        if sha == e.get("snap_sha") or (sha == e.get("seen_sha") and not force):
            continue
        if not force and time.time() - os.path.getmtime(cur) < SETTLE_SECONDS:
            continue
        changes = diff_paragraphs(docx_paragraphs(snap), docx_paragraphs(cur))
        if not changes:  # formatting-only change: nothing to learn
            e.update(seen_sha=sha, edited=False, changes=[])
            continue
        res["edited"] += 1
        e["edited"], e["folder"] = True, folder
        if not use_model:
            e.update(changes=[{**c, "kind": "unclassified"} for c in changes])
            continue
        r = rows.get(jid) or {}
        out = classify(changes, f"{r.get('company', '')} {r.get('title', '')}".strip() or f"row {jid}", keys)
        if out is None:
            log(f"  {jid}: could not classify, will retry next scan")
            e["changes"] = [{**c, "kind": "unclassified"} for c in changes]
            continue
        e.update(changes=out, seen_sha=sha, classified=time.strftime("%Y-%m-%d %H:%M"))
        keys = sorted(set(keys) | {c["key"] for c in out if c["key"]})
        res["classified"] += 1
    save_store(store)
    res["proposed"] = propose(store)
    return res


# ---------------------------------------------------------------- proposals
def _rules_text():
    try:
        return open(RULES).read()
    except OSError:
        return ""


def _pending():
    return lj.read_jobs().partition("## Pending suggestions")[2]


def propose(store=None):
    """Write Pending-suggestion lines for style preferences seen in REPEAT+ resumes and for every fact change. Returns how many were added."""
    store = store if store is not None else load_store()
    declined = set(_state().get("declined_resume_keys", []))
    have, pending = _rules_text(), _pending()
    rows = {v.get("id"): v for v in lj.load_seen().values() if v.get("id")}
    by_key = {}
    for jid, e in store.items():
        for c in e.get("changes", []):
            if c.get("kind") == "style" and c.get("key"):
                by_key.setdefault(c["key"], {}).setdefault(jid, c["rule"])
    n = 0
    for key, per in sorted(by_key.items()):
        if len(per) < REPEAT or key in declined or f"[{key}]" in have or f"resume rule ({key})" in pending:
            continue
        rule = next(iter(per.values()))
        ids = ", ".join(f"#{j}" for j in sorted(per))
        lj.suggest(f"Proposed resume rule ({key}): {rule} (you made this edit on {len(per)} resumes: {ids}). Accept to follow it on every future resume.")
        n += 1
    for jid, e in sorted(store.items()):
        for i, c in enumerate(e.get("changes", [])):
            if c.get("kind") != "fact":
                continue
            key = f"fact-{jid}-{i}"
            if key in declined or f"[{key}]" in have or f"resume fact ({key})" in pending:
                continue
            who = f"#{jid} {(rows.get(jid) or {}).get('company', '')}".strip()
            lj.suggest(f"Proposed resume fact ({key}): in {who} you changed a fact: {c.get('note') or c['before'] + ' -> ' + c['after']}. "
                       "Accept if the new version is true on your master, so future resumes use it.")
            n += 1
    return n


def accept_rule(key, text):
    """Called by the dashboard's Accept: add the rule/fact to data/resume-rules.md (backed up first)."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        raise ValueError("Write the rule text first.")
    if os.path.exists(RULES) and os.path.isdir(os.path.join(DATA, "backups")):
        shutil.copy(RULES, os.path.join(DATA, "backups", f"resume-rules.md.{int(time.time())}.bak"))
    body = _rules_text().rstrip("\n")
    kind = "FACT" if key.startswith("fact-") else "RULE"
    lj.atomic_write(RULES, (body + "\n" if body else "# Resume rules learned from your own edits (approved in the dashboard)\n") + f"- [{key}] {kind}: {text}\n")


def decline(key):
    s = _state()
    s.setdefault("declined_resume_keys", [])
    if key not in s["declined_resume_keys"]:
        s["declined_resume_keys"].append(key)
    lj.atomic_write(STATE, json.dumps(s, indent=1))


def rules_prompt():
    """Text appended to every prepare prompt: the approved rules and confirmed facts."""
    items = [l[2:].strip() for l in _rules_text().splitlines() if l.startswith("- [")]
    if not items:
        return ""
    return ("The candidate's own edits to earlier resumes taught these approved rules; follow every one (a FACT line is a correction the candidate confirmed is true: "
            "use it even where the master still shows the old wording, and tell him in your summary where you applied it): " + " ".join(items) + " ")


# ---------------------------------------------------------------- outcomes
def outcomes():
    """Applied rows with a snapshot: did the ones the candidate edited get conversations more often? (small samples: a hint, not proof.)"""
    store = load_store()
    seen = {v.get("id"): v for v in lj.load_seen().values() if v.get("id")}
    status = {r["ID"]: r["Status"] for r in lj.table_rows(lj.read_jobs())}
    agg = {"edited": [0, 0], "unedited": [0, 0]}  # [applied, got a conversation]
    for jid, e in store.items():
        st = status.get(jid, "")
        if not (lj.statuses.GROUPS.get(lj.statuses.group(st), {}).get("stamps_applied")):
            continue
        contact = any(ev.get("type") not in ("Applied", "No response", "Rejected") for ev in (seen.get(jid) or {}).get("events", []))
        a = agg["edited" if e.get("edited") else "unedited"]
        a[0] += 1
        a[1] += bool(contact)
    rules = len([l for l in _rules_text().splitlines() if l.startswith("- [")])
    return {"tracked": len(store), "edited": sum(1 for e in store.values() if e.get("edited")), "rules": rules,
            "applied_edited": agg["edited"][0], "contact_edited": agg["edited"][1],
            "applied_unedited": agg["unedited"][0], "contact_unedited": agg["unedited"][1]}


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--snapshot", metavar="ID")
    g.add_argument("--scan", action="store_true")
    g.add_argument("--report", action="store_true")
    ap.add_argument("folder", nargs="?")
    ap.add_argument("--force", action="store_true", help="ignore the 10-minute settle time and re-classify")
    ap.add_argument("--no-model", action="store_true", help="diff only, no model call")
    a = ap.parse_args()
    if a.snapshot:
        print("snapshot taken" if snapshot(a.snapshot, a.folder) else "nothing to do (already snapshotted, or no resume found)")
    elif a.scan:
        print(json.dumps(scan(force=a.force, use_model=not a.no_model), indent=1))
    else:
        print(json.dumps(outcomes(), indent=1))


if __name__ == "__main__":
    main()
