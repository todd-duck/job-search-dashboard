#!/usr/bin/env python3
"""Interview journey and rejection tracking, and the "why aren't we getting through?" analysis.

Every application keeps an ordered list of events in data/seen.json (seen[url]['events']): recruiter call, hiring manager, demo,
panel, anything else a company invents. Event types map to a few comparable buckets (Screen, Hiring manager, ...) so processes
that differ widely still line up. A rejection is its own record (seen[url]['rejection']): what they said, what you think the
real cause was, and the fix to try. analysis() turns all of it into drop-off points, patterns and fixes.

Usage:
  journey.py --migrate     seed events from the older funnel fields (safe to re-run)
  journey.py --analysis    print the analysis
"""
import argparse
import json
import os
import re
import sys
import zipfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_jobs as lj  # noqa: E402
import settings  # noqa: E402

BUCKETS = ["Applied", "Screen", "Hiring manager", "Technical", "Panel / Exec", "Offer"]
# (event type, bucket). Terminal events have no bucket: they end the process rather than advance it.
EVENT_TYPES = [
    ("Applied", "Applied"), ("Recruiter intro", "Screen"), ("Recruiter call", "Screen"), ("Hiring manager call", "Hiring manager"),
    ("Technical interview / demo", "Technical"), ("Take-home / presentation", "Technical"), ("Panel / onsite", "Panel / Exec"),
    ("Exec / leadership", "Panel / Exec"), ("References / background check", "Panel / Exec"), ("Offer", "Offer"),
    ("Rejected", None), ("Withdrew", None), ("No response", None), ("Other", None),
]
TYPE_BUCKET = dict(EVENT_TYPES)
TERMINAL = ("Rejected", "Withdrew", "No response")
INTERVIEWS = tuple(t for t, b in EVENT_TYPES if b and b not in ("Applied", "Offer"))  # types that get a debrief
RESULTS = ["Passed", "Waiting", "Failed", "Unknown"]
HOW_TOLD = ["Email", "Call", "Recruiter relayed it", "Silence (no reply)", "Other"]
CAUSES = [
    "Resume / level mismatch", "Missing skill or tool", "Pre-sales vs post-sales mismatch", "Compensation", "Location / territory / RTO",
    "Competing candidate (stronger match)", "Role frozen, filled or changed", "Interview performance", "Communication / culture fit",
    "No response (silence)", "Unknown / generic",
]
LEGACY_STAGE = {"Applied": "Applied", "Screen": "Recruiter screen", "Hiring manager": "Hiring manager", "Technical": "Panel / onsite",
                "Panel / Exec": "Panel / onsite", "Offer": "Offer"}
SILENT_DAYS = 21  # the "No response" badge
GHOST_DAYS = 30   # auto-close as Rejected: Ghosted
MIN_SAMPLE = 5
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

OPTIONS = {"types": [t for t, _ in EVENT_TYPES], "interviews": list(INTERVIEWS), "results": RESULTS, "how": HOW_TOLD,
           "causes": CAUSES, "silent_days": SILENT_DAYS}


def _squash(s, n):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _date(v, field):
    v = str(v or "").strip()
    if v and not DATE_RE.fullmatch(v):
        raise ValueError(f"{field}: use YYYY-MM-DD (or leave it blank if you don't know)")
    return v


def event_clean(f):
    """Validate one event. A blank date means 'don't know'; type is the only required field."""
    t = f.get("type")
    if t not in TYPE_BUCKET:
        raise ValueError(f"type: pick one of {', '.join(TYPE_BUCKET)}")
    res = f.get("result") or ("Unknown" if t != "Applied" else "Passed")
    if res not in RESULTS:
        raise ValueError(f"result: pick one of {', '.join(RESULTS)}")
    rating = str(f.get("rating") or "").strip()
    if rating and rating not in ("1", "2", "3", "4", "5"):
        raise ValueError("rating: 1 to 5")
    e = {"date": _date(f.get("date"), "date"), "type": t, "result": res}
    for k, n in (("label", 60), ("who", 80), ("notes", 400), ("asked", 600), ("went_well", 400), ("stumbled", 400), ("resume", 120)):
        if _squash(f.get(k), n):
            e[k] = _squash(f.get(k), n)
    if rating:
        e["rating"] = int(rating)
    if t == "Other" and not e.get("label"):
        raise ValueError("Give 'Other' a short label, for example 'architecture whiteboard'.")
    return e


def _record(seen, jid):
    v = next((v for v in seen.values() if v.get("id") == str(jid)), None)
    if v is None:
        raise ValueError(f"{jid}: no such job")
    return v


def synth_events(v):
    """Events implied by the older funnel fields, so nothing recorded before this feature is lost."""
    f = v.get("funnel") or {}
    out = []
    if f.get("applied_date"):
        out.append({"date": f["applied_date"], "type": "Applied", "result": "Passed"})
    stage = f.get("stage")
    if stage in ("Recruiter screen", "Hiring manager", "Panel / onsite", "Offer"):
        out.append({"date": f.get("recruiter_date", ""), "type": "Recruiter call", "result": "Passed" if stage != "Recruiter screen" else "Unknown"})
    if stage in ("Hiring manager", "Panel / onsite", "Offer"):
        out.append({"date": "", "type": "Hiring manager call", "result": "Unknown" if stage == "Hiring manager" else "Passed"})
    if stage in ("Panel / onsite", "Offer"):
        out.append({"date": "", "type": "Panel / onsite", "result": "Unknown" if stage == "Panel / onsite" else "Passed"})
    if stage == "Offer":
        out.append({"date": f.get("outcome_date", ""), "type": "Offer", "result": "Unknown"})
    return out


def events_of(v):
    return v["events"] if "events" in v else synth_events(v)


def _sorted(events):
    """Stable sort by date; an event with no date stays where it was put, right after the one before it."""
    last, keyed = "", []
    for i, e in enumerate(events):
        last = e.get("date") or last
        keyed.append((last, i, e))
    return [e for _, _, e in sorted(keyed, key=lambda x: (x[0], x[1]))]


def furthest(events):
    """Index into BUCKETS of the furthest step reached (-1 if none)."""
    idx = [BUCKETS.index(TYPE_BUCKET[e["type"]]) for e in events if TYPE_BUCKET.get(e["type"])]
    return max(idx, default=-1)


def sync_funnel(v):
    """Keep the older funnel fields (used by the Funnel panel) in step with the events."""
    ev = events_of(v)
    f = v.setdefault("funnel", {})
    fi = furthest(ev)
    if fi >= 0:
        f["stage"] = LEGACY_STAGE[BUCKETS[fi]]
    applied = next((e["date"] for e in ev if e["type"] == "Applied" and e.get("date")), "")
    if applied and not f.get("applied_date"):
        f["applied_date"] = applied
    if any(e["type"] == "Offer" for e in ev):
        f["outcome"] = "Offer"
    elif any(e["type"] == "Withdrew" for e in ev):
        f["outcome"] = "Withdrew"
    elif v.get("rejection"):
        f["outcome"] = "Rejected"
        f["outcome_date"] = v["rejection"].get("date") or f.get("outcome_date", "")
        f.setdefault("stage", "Applied")


def add_event(jid, fields, index=None):
    """Append an event (or, with index, merge fields into an existing one: that is how a debrief gets added later)."""
    seen = lj.load_seen()
    v = _record(seen, jid)
    ev = list(events_of(v))
    if index is None:
        ev.append(event_clean(fields))
        msg = "Event added"
    else:
        if not 0 <= index < len(ev):
            raise ValueError("no such event")
        merged = {**ev[index], **{k: x for k, x in (fields or {}).items()}}
        ev[index] = {k: x for k, x in event_clean(merged).items() if x not in ("", None)}
        msg = "Event updated"
    v["events"] = _sorted(ev)
    sync_funnel(v)
    lj.save_seen(seen)
    return f"{msg} for {jid}."


def delete_event(jid, index):
    seen = lj.load_seen()
    v = _record(seen, jid)
    ev = list(events_of(v))
    if not 0 <= index < len(ev):
        raise ValueError("no such event")
    del ev[index]
    v["events"] = ev
    lj.save_seen(seen)
    return f"Event removed from {jid}."


def rejection_clean(f):
    cause = f.get("cause")
    if cause not in CAUSES:
        raise ValueError("Pick your best read of the real cause (choose 'Unknown / generic' if you can't tell).")
    how = f.get("how") or "Email"
    if how not in HOW_TOLD:
        raise ValueError(f"how told: pick one of {', '.join(HOW_TOLD)}")
    return {"date": _date(f.get("date"), "date") or lj.TODAY, "how": how, "stated": _squash(f.get("stated"), 600),
            "cause": cause, "detail": _squash(f.get("detail"), 400), "fix": _squash(f.get("fix"), 300)}


def record_rejection(jid, fields, auto=False):
    """Store the rejection, add the closing event, and set the row's status to Rejected.
    `never_contacted` (no human ever replied) defaults to "the journey never got past Applied"; pass it to override."""
    r = rejection_clean(fields)
    silence = r["how"] == "Silence (no reply)"
    short = _squash(r["stated"] or ("no answer" if silence else r["cause"]), 90).rstrip(".")
    seen = lj.load_seen()
    step_before = BUCKETS[max(furthest(events_of(_record(seen, jid))), 0)]
    res = lj.set_statuses([{"id": str(jid), "status": f"Rejected: {short}"}])
    if res.get("errors"):
        raise ValueError("; ".join(res["errors"]))
    seen = lj.load_seen()  # set_statuses/tidy write seen.json, so read it again before changing it
    v = _record(seen, jid)
    ev = list(events_of(v))
    ev.append(event_clean({"date": r["date"], "type": "No response" if silence else "Rejected", "result": "Failed",
                           "notes": r["stated"] or r["cause"]}))
    v["events"] = _sorted(ev)
    nc = fields.get("never_contacted")
    v["rejection"] = {**r, "step": step_before, "never_contacted": (step_before == "Applied") if nc is None else bool(nc),
                      **({"auto": True} if auto else {})}
    sync_funnel(v)
    lj.save_seen(seen)
    return f"Rejection recorded for {jid} (ended after: {step_before})."


def update_rejection(jid, fields):
    """Correct the cause, detail or fix of a rejection already on file (for example after the recruiter explains)."""
    seen = lj.load_seen()
    v = _record(seen, jid)
    if not v.get("rejection"):
        raise ValueError("No rejection recorded for this job yet.")
    old = v["rejection"]
    r = rejection_clean({**old, **fields})
    v["rejection"] = {**old, **r}
    if fields.get("never_contacted") is not None:
        v["rejection"]["never_contacted"] = bool(fields["never_contacted"])
    v["rejection"].pop("backfilled", None)
    lj.save_seen(seen)
    return f"Rejection details updated for {jid}."


def auto_ghost(days=GHOST_DAYS, dry_run=False):
    """Close Applied rows nobody has answered in `days` days as Rejected: Ghosted (cause 'No response (silence)', never contacted).
    Only rows whose journey never got past Applied; a row with any logged conversation is left alone. Reversible from the dashboard."""
    seen = lj.load_seen()
    due = []
    for v in seen.values():
        if not v.get("id"):
            continue
        d = silent_days(v, lj_group(v.get("status", "")), days)
        if d is not None:
            due.append((v["id"], v.get("company", ""), v.get("title", ""), d))
    if dry_run:
        return due
    for jid, _, _, d in due:
        record_rejection(jid, {"cause": "No response (silence)", "how": "Silence (no reply)", "stated": "Ghosted",
                               "detail": f"Auto-closed: no reply {d} days after applying.", "never_contacted": True}, auto=True)
    return due


def resume_of(v):
    """Which resume went out: set on the Applied event, else the tailored docx in the prepared application folder."""
    for e in events_of(v):
        if e["type"] == "Applied" and e.get("resume"):
            return e["resume"]
    folder = v.get("prepared")
    if folder and os.path.isdir(folder):
        docs = sorted((f for f in os.listdir(folder) if re.search(r"resume.*\.docx$", f, re.I) and not re.search(r"cover", f, re.I)), key=lambda f: -os.path.getmtime(os.path.join(folder, f)))
        if docs:
            return docs[0][:-5]
    return ""


def last_activity(v):
    dates = [e["date"] for e in events_of(v) if e.get("date")] or [(v.get("funnel") or {}).get("applied_date", "")]
    return max([d for d in dates if d], default="")


def silent_days(v, group, days=SILENT_DAYS):
    """Days of silence on an Applied row that never got past the application (None if it isn't in that state or under `days`)."""
    if group != "Applied" or furthest(events_of(v)) > 0 or v.get("rejection"):
        return None
    last = last_activity(v)
    if not last:
        return None
    d = (date.today() - date.fromisoformat(last)).days
    return d if d >= days else None


def nc_of(rej):
    """Never contacted: the saved flag, else (older records) whether the journey never got past Applied."""
    return bool(rej["never_contacted"]) if "never_contacted" in rej else rej.get("step", "Applied") == "Applied"


def row_info(v, group):
    """What the dashboard needs per row."""
    rej = v.get("rejection")
    return {"events": events_of(v), "events_synth": "events" not in v, "rejection": {**rej, "never_contacted": nc_of(rej)} if rej else None,
            "resume": resume_of(v), "silent": silent_days(v, group), "match": match_of(v), "applied_on": applied_on(v),
            "method": apply_method(v, ""), "channel": channel(v)}


# ---------------------------------------------------------------- Phase 2: why aren't we getting through?
# Requirement vocabulary: (label, regex). Matched in each posting's text and in the master resume to find what recurs and what's missing.
VOCAB = [
    ("Spanish / other language", r"\b(spanish|french|german|japanese|portuguese|mandarin|bilingual)\b"),
    ("Service mesh / Istio / Envoy", r"\b(istio|envoy|service mesh|linkerd|cilium)\b"),
    ("API gateway", r"\bapi gateways?\b"),
    ("Artifactory / artifact repos", r"\b(artifactory|nexus|artifact repositor)"),
    ("Git / GitHub / GitLab", r"\b(git|github|gitlab)\b"),
    ("Docker", r"\bdocker\b"),
    ("Terraform / IaC", r"\b(terraform|opentofu|pulumi|infrastructure as code|iac)\b"),
    ("Python / Go / scripting", r"\b(python|golang|bash scripting|scripting)\b"),
    ("On-call / SRE operations", r"\b(on-call|on call|incident response|site reliability|sre)\b"),
    ("Security / compliance", r"\b(security|compliance|soc 2|fedramp|zero trust)\b"),
    ("Observability tooling", r"\b(observability|prometheus|grafana|datadog|opentelemetry)\b"),
    ("Data / ML tooling", r"\b(spark|kafka|snowflake|databricks|mlops|machine learning)\b"),
    ("Post-sales / customer success", r"\b(post-sales|post sales|customer success|adoption|renewal)\b"),
    ("MEDDPICC / sales methodology", r"\b(meddpicc|meddicc|challenger|sandler)\b"),
    ("RFP / RFI responses", r"\b(rfps?|rfis?)\b"),
    ("Hands-on production ownership", r"\b(hands-on|production environments?|operate|operating)\b"),
    ("Years of experience (10+)", r"\b(?:1[0-9]|2[0-9]|3[0-9]|ten|twelve|fifteen|twenty)\+?\s*(?:or more\s+)?years\b"),
    ("Industry vertical depth", r"\b(financial services|healthcare|public sector|federal|telecom|retail)\b"),
]
_resume_cache = {}


def resume_text():
    """Text of the master resume (empty if it can't be read)."""
    try:
        path = settings.resume_master()
        mt = os.path.getmtime(path)
        if _resume_cache.get("k") != (path, mt):
            x = zipfile.ZipFile(path).read("word/document.xml").decode("utf8", "ignore")
            _resume_cache.update(k=(path, mt), t=re.sub(r"<[^>]+>", " ", re.sub(r"</w:p>", "\n", x)).lower())
        return _resume_cache["t"]
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return ""


# Resume match: how much of what a posting asks for (from the vocabulary below) the resume shows. Our own keyword proxy, not what the
# company or an ATS computed: it lets "stronger match" rejections be tested against something measurable.
MATCH_TERMS = [("Kubernetes", r"kubernetes|k8s"), ("Helm", r"\bhelm\b"), ("Prometheus", r"prometheus"), ("Grafana", r"grafana"),
               ("OpenTelemetry", r"opentelemetry|otel"), ("Datadog", r"datadog"), ("Terraform/OpenTofu", r"terraform|opentofu"), ("Ansible", r"ansible"),
               ("AWS/EKS", r"\baws\b|\beks\b"), ("Azure/AKS", r"azure|\baks\b"), ("GCP/GKE", r"\bgcp\b|google cloud|\bgke\b"), ("OpenShift", r"openshift"),
               ("Containers/Docker", r"docker|container"), ("GitOps/Argo", r"gitops|argo ?cd|\bflux\b"), ("CI/CD", r"ci/cd|ci-cd|pipelines?"),
               ("FinOps/cost", r"finops|cost optimi[sz]ation|cloud cost"), ("Observability", r"observability|monitoring"),
               ("AIOps/incident mgmt", r"aiops|ai sre|incident (?:response|management)"), ("MLOps/inference", r"mlops|llmops|model serving|inference"),
               ("GPU", r"\bgpus?\b"), ("LLM/GenAI", r"\bllms?\b|generative ai|genai"), ("Python", r"\bpython\b"), ("Go", r"\bgo(?:lang)?\b"), ("SQL", r"\bsql\b"),
               ("Linux", r"linux"), ("Service mesh", r"service mesh|istio|envoy"), ("Kafka", r"\bkafka\b"), ("VMware", r"vmware|vsphere|tanzu"),
               ("Virtualization", r"virtuali[sz]ation|kubevirt"), ("Security/compliance", r"security|compliance"), ("APIs", r"\bapis?\b"),
               ("PoC/validation", r"proof of concept|\bpoc\b|technical validation"), ("RFP/RFI", r"\brfps?\b|\brfis?\b"), ("MEDDPICC", r"meddpicc|meddicc"),
               ("Demos", r"demos?\b"), ("SaaS", r"saas"), ("Cloud migration", r"cloud migration|modernization"), ("DR/backup", r"disaster recovery|backup"),
               ("Edge/IoT", r"edge computing|\biot\b"), ("Executive presence", r"c-?level|executive"), ("Partners/channel", r"partners?|channel|\bgsi\b"),
               ("Post-sales/adoption", r"customer success|post-sales|adoption"), ("On-call/SRE", r"on-call|\bsre\b|site reliability"),
               ("Data platforms", r"data platform|spark|snowflake|databricks"), ("CNCF", r"\bcncf\b")]
_match_cache = {}


def _docx_text(path):
    """Plain lowercase text of a .docx (paragraph-aware, so <w:tabs> is not mistaken for text)."""
    try:
        x = zipfile.ZipFile(path).read("word/document.xml").decode("utf8", "ignore")
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    paras = [" ".join(re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", p, re.S)) for p in re.findall(r"<w:p[ >].*?</w:p>", x, re.S)]
    return "\n".join(paras).lower()


def _resume_for(v):
    """(text, label) of the resume this application used (its prepared copy), else the master."""
    folder = v.get("prepared")
    if folder and os.path.isdir(folder):
        docs = sorted((f for f in os.listdir(folder) if re.search(r"resume.*\.docx$", f, re.I) and not re.search(r"cover", f, re.I)),
                      key=lambda f: -os.path.getmtime(os.path.join(folder, f)))
        if docs:
            return _docx_text(os.path.join(folder, docs[0])), "tailored"
    return resume_text(), "master"


def match_of(v):
    """{"pct", "missing", "resume"} for one tracked row, or None when the posting text isn't saved. Cached by file times."""
    jid = v.get("id")
    jp = os.path.join(lj.JD_DIR, f"{jid}.md")
    try:
        jm = os.path.getmtime(jp)
    except OSError:
        return None
    folder = v.get("prepared") or ""
    try:
        rm = max([os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder)]) if folder and os.path.isdir(folder) else 0
    except OSError:
        rm = 0
    try:
        mm = os.path.getmtime(os.path.expanduser(json.load(open(os.path.join(lj.ROOT, "config.json")))["automation"]["resume_master"]))
    except (OSError, KeyError, ValueError):
        mm = 0
    key = (jid, jm, rm, mm)  # a new master resume re-scores every row
    if _match_cache.get(jid, (None,))[0] == key:
        return _match_cache[jid][1]
    jd = jd_text(jid)
    res_text, label = _resume_for(v)
    need = [(n, rx) for n, rx in MATCH_TERMS if re.search(rx, jd)]
    out = None
    if res_text and len(need) >= 3:
        miss = [n for n, rx in need if not re.search(rx, res_text)]
        master = resume_text()  # fit before tailoring: tailored copies are written to the posting, so they score high by design
        mmiss = [n for n, rx in need if not re.search(rx, master)] if master else miss
        out = {"pct": round(100 * (len(need) - len(mmiss)) / len(need)), "missing": mmiss[:8], "sent_pct": round(100 * (len(need) - len(miss)) / len(need)),
               "resume": label, "sent_missing": miss[:8]}
    _match_cache[jid] = (key, out)
    return out


def applied_on(v):
    """Date the application went out: the saved date, else the first Applied event, else the first time the status became Applied."""
    f = v.get("funnel") or {}
    if f.get("applied_date"):
        return f["applied_date"]
    ev = next((e["date"] for e in events_of(v) if e["type"] == "Applied" and e.get("date")), "")
    if ev:
        return ev
    for d, st in v.get("history") or []:
        if lj.statuses.group(st) == "Applied" and DATE_RE.fullmatch(str(d)):
            return d
    return ""


def apply_method(v, url=""):
    """How the application was submitted, from the Easy Apply checkbox and where the posting was found."""
    f = v.get("funnel") or {}
    found_li = "linkedin" in (url or "").lower() or "linkedin" in str(v.get("source_label", "")).lower()
    if f.get("easy_apply") is True:
        return "LinkedIn Easy Apply"
    if found_li:
        return "LinkedIn, applied on company site" if f.get("easy_apply") is False else "LinkedIn (method not recorded)"
    return "Company site / other"


def channel(v):
    """Referred by a recruiter, cold with outreach to a person at the company, or plain cold."""
    f = v.get("funnel") or {}
    return "Referred by recruiter" if f.get("referred") else "Cold + outreach" if f.get("outreach") else "Cold"


def jd_text(jid):
    try:
        return open(os.path.join(lj.JD_DIR, f"{jid}.md")).read().lower()
    except OSError:
        return ""


def _terms(text):
    return {label for label, rx in VOCAB if re.search(rx, text, re.I)}


def facts(rows, seen):
    """One dict per application that got out the door (or was handed to you by a recruiter)."""
    by_id = {v["id"]: v for v in seen.values() if v.get("id")}
    out = []
    for r in rows:
        v = by_id.get(r["id"])
        if not v:
            continue
        ev = events_of(v)
        grp = r["status_group"]
        if not (v.get("rejection") or grp in ("Applied", "Interviewing", "Rejected")):
            continue  # Pass / Covered / Closed rows with no rejection record never reached a company decision
        fi = furthest(ev)
        if grp == "Interviewing":
            fi = max(fi, 1)  # an Interviewing row has had at least a conversation, even if no event is logged yet
        rej = v.get("rejection")
        offer = any(e["type"] == "Offer" for e in ev)
        sd = silent_days(v, grp)
        outcome = ("Offer" if offer else "Rejected" if rej and rej["cause"] != "No response (silence)" else "Silent" if (rej or sd) and fi <= 0
                   else "In process" if grp == "Interviewing" or fi > 0 else "Waiting")
        mt = match_of(v)
        ap = applied_on(v)
        out.append({"id": r["id"], "company": r["company"], "role": r["role"], "tier": r.get("tier") or "Unscored", "angle": r.get("angle") or "Not recorded",
                    "level": (v.get("funnel") or {}).get("level_fit") or "Not recorded", "source": (r.get("funnel") or {}).get("source") or "Not recorded",
                    "method": apply_method(v, r.get("url", "")), "channel": channel(v),
                    "family": (v.get("funnel") or {}).get("resume_family") or "Not recorded",
                    "match": mt["pct"] if mt else None, "match_band": ("No posting text saved" if not mt else "85%+" if mt["pct"] >= 85 else "70-84%" if mt["pct"] >= 70 else "Under 70%"),
                    "applied_on": ap, "age_days": (date.today() - date.fromisoformat(ap)).days if DATE_RE.fullmatch(ap or "") else None,
                    "resume": resume_of(v) or "Not recorded", "reached": max(fi, 0), "outcome": outcome, "cause": (rej or {}).get("cause", ""),
                    "stated": (rej or {}).get("stated", ""), "detail": (rej or {}).get("detail", ""), "fix": (rej or {}).get("fix", ""),
                    "gaps": r.get("gaps", ""), "silent_days": sd, "events": len(ev),
                    "has_rejection": bool(rej), "ghosted": bool(rej) and rej.get("cause") == "No response (silence)",
                    "never_contacted": bool(rej) and nc_of(rej)})
    return out


def analysis(rows, seen):
    fs = facts(rows, seen)
    n = len(fs)
    resume = resume_text()
    pct = lambda a, b: round(100 * a / b) if b else 0
    reached = [{"name": b, "n": sum(f["reached"] >= i for f in fs)} for i, b in enumerate(BUCKETS)]
    endings = {}
    for f in fs:
        if f["outcome"] in ("Rejected", "Silent"):
            endings.setdefault(BUCKETS[f["reached"]], {"Rejected": 0, "Silent": 0})[f["outcome"]] += 1

    def seg(key, label):
        groups = {}
        for f in fs:
            if f[key]:
                groups.setdefault(f[key], []).append(f)
        if key == "resume":  # each tailored copy is used once, which says nothing: pool them
            one = [k for k, v in groups.items() if len(v) == 1 and k != "Not recorded"]
            if len(one) > 3:
                groups["Tailored per role (each used once)"] = [x for k in one for x in groups.pop(k)]
        rows_ = [{"name": k, "n": len(v), "screen": sum(x["reached"] >= 1 for x in v), "hm": sum(x["reached"] >= 2 for x in v), "small": len(v) < MIN_SAMPLE}
                 for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
        return {"title": label, "rows": rows_} if len(rows_) > 1 else None

    segments = [s for s in (seg("tier", "By tier"), seg("angle", "By angle"), seg("level", "By level fit"), seg("source", "By source"),
                            seg("method", "By how you applied"), seg("channel", "Cold vs referred"), seg("match_band", "By master-resume match to the posting (keyword proxy)"),
                            seg("family", "By resume family"), seg("resume", "By resume version")) if s]
    causes = {}
    for f in fs:
        if f["cause"]:
            causes[f["cause"]] = causes.get(f["cause"], 0) + 1
    # what postings ask for vs what the master resume shows, split by whether the application moved
    tally = {}
    for f in fs:
        jd = _terms(jd_text(f["id"]))
        have = _terms(resume) if resume else set()
        moved = f["reached"] >= 1
        gap_terms = _terms(f["gaps"])
        for t in jd:
            d = tally.setdefault(t, {"term": t, "rows": 0, "moved": 0, "missing_on_resume": t not in have if resume else None, "in_gaps": 0})
            d["rows"] += 1
            d["moved"] += moved
        for t in gap_terms:
            tally.setdefault(t, {"term": t, "rows": 0, "moved": 0, "missing_on_resume": t not in _terms(resume) if resume else None, "in_gaps": 0})["in_gaps"] += 1
    gaps = sorted((d for d in tally.values() if d["rows"] >= 3 or d["in_gaps"] >= 2), key=lambda d: (-(d["missing_on_resume"] is True), -d["rows"]))[:12]
    for d in gaps:
        d["moved_pct"] = pct(d["moved"], d["rows"])
    out = {"n": n, "reached": reached, "endings": endings, "segments": segments, "causes": [{"name": k, "n": v} for k, v in sorted(causes.items(), key=lambda kv: -kv[1])],
           "gaps": gaps, "outcomes": {k: sum(f["outcome"] == k for f in fs) for k in ("Waiting", "In process", "Rejected", "Silent", "Offer")},
           "rejections": [{k: f[k] for k in ("id", "company", "role", "cause", "stated", "detail", "fix")} | {"step": BUCKETS[f["reached"]]}
                          for f in fs if f["outcome"] == "Rejected"]}
    rj = [f for f in fs if f["has_rejection"]]
    out["data_quality"] = {
        "applications": n, "with_application_date": sum(bool(f["applied_on"]) for f in fs),
        "apply_method_recorded": sum(not f["method"].endswith("not recorded)") for f in fs), "marked_referred": sum(f["channel"] == "Referred by recruiter" for f in fs),
        "with_outreach": sum(f["channel"] == "Cold + outreach" for f in fs), "with_resume_family": sum(f["family"] != "Not recorded" for f in fs),
        "with_resume_match": sum(f["match"] is not None for f in fs), "tier_unscored": sum(f["tier"] == "Unscored" for f in fs),
        "assumption": "Every application is treated as cold unless marked 'Referred by recruiter' or an outreach is recorded. Resume match is a keyword proxy computed locally, not a company or ATS score.",
        "waiting_over_30_days": sum(f["outcome"] == "Waiting" and (f["age_days"] or 0) >= GHOST_DAYS for f in fs)}
    out["no_contact"] = {"rejected": len(rj), "never_contacted": sum(f["never_contacted"] for f in rj),
                         "ghosted": sum(f["ghosted"] for f in rj),
                         "rejected_no_contact": sum(f["never_contacted"] and not f["ghosted"] for f in rj)}
    out["insights"] = insights(fs, out, pct)
    return out


def insights(fs, a, pct):
    """Plain-language findings with a concrete next step each. Rules, not a model: cheap and repeatable."""
    ins = []
    n = a["n"]
    if n < MIN_SAMPLE:
        return [{"title": "Not enough data yet", "detail": f"{n} application{'s' if n != 1 else ''} have a journey recorded.",
                 "action": "Log events and rejections as they happen; patterns appear at 5+."}]
    screen = a["reached"][1]["n"]
    out_n = a["outcomes"]
    sent = sum(1 for f in fs if f["events"] or f["outcome"] != "Waiting")
    if pct(screen, n) < 25:
        ins.append({"title": f"Only {pct(screen, n)}% of applications reach a first conversation ({screen} of {n})",
                    "detail": "Most end at the resume screen, before anyone talks to you. That points to how the resume reads against the posting, not to interviewing.",
                    "action": "Tailor the top third of the resume to each posting's first five requirements, and compare resume versions in the table below once more are recorded."})
    sil = out_n["Silent"]
    if sil >= 3 and pct(sil, n) >= 25:
        ins.append({"title": f"{sil} applications ({pct(sil, n)}%) got no reply at all",
                    "detail": "Silence is not a rejection reason; it usually means the resume never reached a person.",
                    "action": "Apply within 3 days of posting and use 'Find intros' for a referral or hiring manager before applying cold."})
    missing = [g for g in a["gaps"] if g["missing_on_resume"] and g["rows"] >= 3]
    if missing:
        g = missing[0]
        ins.append({"title": f"'{g['term']}' shows up in {g['rows']} postings you applied to and isn't on the resume",
                    "detail": f"{g['moved_pct']}% of those applications reached a conversation. Others missing: " + (", ".join(x["term"] for x in missing[1:4]) or "none"),
                    "action": "If you have real experience, add it with a number. If you don't, decide whether to build it (a small project) or stop applying where it is required."})
    stronger = [r for r in a["rejections"] if r["cause"] == "Competing candidate (stronger match)"]
    late = [r for r in a["rejections"] if r["step"] in ("Hiring manager", "Technical", "Panel / Exec")]
    if late:
        names = ", ".join(f"{r['company']}" for r in late[:4])
        ins.append({"title": f"{len(late)} rejection{'s' if len(late) != 1 else ''} came after a real conversation ({names})",
                    "detail": "These are the most valuable data points: you passed the resume screen, so the gap is in how the fit was judged, not in getting noticed."
                              + (f" {len(stronger)} were told 'a stronger match', which is a polite non-answer." if stronger else ""),
                    "action": "Ask the recruiter one specific question: 'Which requirement was the gap?' Record the answer in the rejection's detail field, and write a debrief for every call."})
    for key, label in (("level", "level fit"), ("source", "source")):
        s = next((x for x in a["segments"] if x["title"] == f"By {label}"), None)
        if s:
            ok = [r for r in s["rows"] if not r["small"]]
            if len(ok) >= 2:
                best = max(ok, key=lambda r: r["screen"] / r["n"])
                worst = min(ok, key=lambda r: r["screen"] / r["n"])
                if best["screen"] / best["n"] - worst["screen"] / worst["n"] >= 0.2:
                    ins.append({"title": f"{label.capitalize()} matters: {best['name']} converts {pct(best['screen'], best['n'])}% vs {worst['name']} {pct(worst['screen'], worst['n'])}%",
                                "detail": f"{best['n']} vs {worst['n']} applications.", "action": f"Weight your effort toward '{best['name']}'."})
    if not ins:
        ins.append({"title": "No clear pattern yet", "detail": f"{n} applications tracked; nothing stands out.", "action": "Keep logging events and rejection reasons."})
    return ins


def _guess_cause(text):
    t = text.lower()
    if re.search(r"no answer|no response|ghost|never heard", t):
        return "No response (silence)"
    if re.search(r"rto|return to office|relocat|on-?site|territory|location", t):
        return "Location / territory / RTO"
    if re.search(r"another candidate|other candidates|others? (that )?match|better match|stronger match|closely align|more closely", t):
        return "Competing candidate (stronger match)"
    if re.search(r"frozen|filled|cancel|no longer (hiring|available)|position (has been )?closed", t):
        return "Role frozen, filled or changed"
    if re.search(r"salary|compensation|comp\b|budget", t):
        return "Compensation"
    return "Unknown / generic"


def _backfill_one(v):
    """Build a rejection record from a row's 'Rejected: <reason>' status text. True if one was built."""
    if not v.get("id") or v.get("rejection"):
        return False
    h = v.get("history") or []
    if not h or lj_group(h[-1][1]) != "Rejected":
        return False
    text = h[-1][1].split(":", 1)[1].strip() if ":" in h[-1][1] else ""
    cause = _guess_cause(text)
    silence = cause == "No response (silence)"
    ev = list(events_of(v))
    step = BUCKETS[max(furthest(ev), 0)]
    ev.append({"date": h[-1][0], "type": "No response" if silence else "Rejected", "result": "Failed", **({"notes": text[:400]} if text else {})})
    v["events"] = _sorted(ev)
    v["rejection"] = {"date": h[-1][0], "how": "Silence (no reply)" if silence else "Email", "stated": text[:600], "cause": cause, "detail": "", "fix": "",
                      "step": step, "never_contacted": step == "Applied", "backfilled": True}
    sync_funnel(v)
    return True


def ensure_rejections(ids):
    """Rows just moved to Rejected from the status pulldown get a rejection record (flag defaults from the journey)."""
    seen = lj.load_seen()
    n = sum(_backfill_one(v) for v in seen.values() if v.get("id") in set(map(str, ids)))
    lj.save_seen(seen)
    return n


def set_never_contacted(jid, on):
    """The checkbox on a Rejected row: no human ever replied or spoke with you."""
    seen = lj.load_seen()
    v = _record(seen, jid)
    if lj_group(v.get("status", "") if not v.get("history") else v["history"][-1][1]) != "Rejected" and not v.get("rejection"):
        raise ValueError("Only rejected rows have this flag.")
    _backfill_one(v)
    if not v.get("rejection"):
        raise ValueError("No rejection recorded for this job yet.")
    v["rejection"]["never_contacted"] = bool(on)
    lj.save_seen(seen)
    return f"{jid}: {'never contacted' if on else 'a human did reply or speak with you'}."


def backfill_rejections():
    """Rows already marked 'Rejected: <reason>' before this feature get a rejection record built from that text, flagged
    'backfilled' so you can correct the cause. Re-running skips rows that already have one."""
    seen = lj.load_seen()
    n = sum(_backfill_one(v) for v in seen.values())
    lj.save_seen(seen)
    return f"Built rejection records for {n} rows already marked Rejected (cause guessed from the reason text; correct any that are wrong)."


def lj_group(status):
    return lj.statuses.group(status)


def migrate():
    """Seed events (and the sent-resume name) from the older funnel fields. Re-running changes nothing."""
    seen = lj.load_seen()
    n = 0
    for v in seen.values():
        if v.get("id") and "events" not in v and (v.get("funnel") or {}).get("stage"):
            v["events"] = _sorted(synth_events(v))
            n += 1
    lj.save_seen(seen)
    return f"Seeded events for {n} applications."


def backfill_apply_details(dry_run=False):
    """Fill what can be known from existing records: the application date (from the status history) and Easy Apply (from the source label)."""
    seen = lj.load_seen()
    dates = easy = 0
    for v in seen.values():
        if not v.get("id"):
            continue
        f = v.get("funnel") or {}
        if lj.statuses.group(v.get("status", "")) in ("Applied", "Interviewing", "Rejected") or v.get("rejection"):
            d = applied_on(v)
            if d and not f.get("applied_date"):
                v.setdefault("funnel", {})["applied_date"] = d
                dates += 1
        if "easy_apply" not in f and "easy apply" in str(v.get("source_label", "")).lower():
            v.setdefault("funnel", {})["easy_apply"] = True
            easy += 1
    if not dry_run and (dates or easy):
        lj.save_seen(seen)
    return f"{'Would fill' if dry_run else 'Filled'} {dates} application dates and {easy} Easy Apply flags."


def record_application(url, company="", role="", resume="", easy_apply=True, referred=None, when=None):
    """Called by the LinkedIn Easy Apply skill after each submit, so the funnel is filled in at the moment of applying.
    Finds the tracker row by LinkedIn job id (or company+role), marks it Applied, and records date, source, Easy Apply and the resume sent.
    No matching row: the application is parked in data/unmatched_applications.json so nothing is lost."""
    today = (when or date.today().isoformat())
    seen = lj.load_seen()
    m = re.search(r"/jobs/view/(\d{8,})|currentJobId=(\d{8,})", url or "")
    li_id = (m.group(1) or m.group(2)) if m else ""
    v = next((x for k, x in seen.items() if li_id and x.get("id") and li_id in k), None)
    if v is None and company and role:
        import fetch_jobs as fj  # local import: heavy, and only needed for the company+role fallback
        key = fj.norm_key(company, role)
        v = next((x for x in seen.values() if x.get("id") and x.get("key") == key), None)
    if v is None:
        p = os.path.join(lj.ROOT, "data", "unmatched_applications.json")
        try:
            rows = json.load(open(p))
        except (OSError, ValueError):
            rows = []
        rows.append({"date": today, "url": url, "company": company, "role": role, "resume": resume, "easy_apply": easy_apply})
        os.makedirs(os.path.dirname(p), exist_ok=True)
        lj.atomic_write(p, json.dumps(rows, indent=1))
        return f"No tracker row matches {company} - {role}; parked in data/unmatched_applications.json."
    jid, msgs = v["id"], []
    row = next((r for r in lj.table_rows(lj.read_jobs()) if r["ID"] == jid), None)
    if lj.statuses.group((row or {}).get("Status") or v.get("status", "")) not in ("Applied", "Interviewing", "Rejected"):
        r = lj.set_statuses([{"id": jid, "status": "Applied"}])
        msgs += r["errors"] or ["marked Applied"]
        seen = lj.load_seen()  # set_statuses saved its own copy
    fields = {"source": "LinkedIn", "easy_apply": bool(easy_apply)}
    if referred is not None:
        fields["referred"] = bool(referred)
    if not (next((x for x in seen.values() if x.get("id") == jid), {}).get("funnel") or {}).get("applied_date"):
        fields["applied_date"] = today
    lj.set_funnel(jid, fields)
    v = next(x for x in lj.load_seen().values() if x.get("id") == jid)
    ev = events_of(v)
    idx = next((i for i, e in enumerate(ev) if e["type"] == "Applied"), None)
    if resume and not (idx is not None and ev[idx].get("resume")):
        if idx is None:
            add_event(jid, {"type": "Applied", "date": today, "resume": resume})
        else:
            add_event(jid, {"resume": resume}, index=idx)  # the funnel already seeded an Applied event: attach the resume to it
    return f"Recorded application for {jid} ({v.get('company')}): " + "; ".join(msgs + [f"Easy Apply={bool(easy_apply)}", f"resume={resume or 'not given'}"])


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--migrate", action="store_true")
    g.add_argument("--analysis", action="store_true")
    g.add_argument("--backfill", action="store_true", help="build rejection records for rows already marked Rejected")
    g.add_argument("--backfill-apply", action="store_true", help="fill application dates and Easy Apply flags from existing records")
    g.add_argument("--ghost", action="store_true", help=f"close Applied rows with no reply in {GHOST_DAYS} days as Rejected: Ghosted")
    g.add_argument("--record-application", metavar="URL", help="record a submitted application (used by the LinkedIn Easy Apply skill)")
    ap.add_argument("--dry-run", action="store_true", help="with --ghost: only list what would close")
    ap.add_argument("--company", default="")
    ap.add_argument("--role", default="")
    ap.add_argument("--resume", default="")
    ap.add_argument("--not-easy-apply", action="store_true", help="with --record-application: the form was on the company site")
    ap.add_argument("--referred", action="store_true", help="with --record-application: a recruiter referred you")
    a = ap.parse_args()
    if a.record_application:
        print(record_application(a.record_application, a.company, a.role, a.resume, not a.not_easy_apply, True if a.referred else None))
        return
    if a.ghost:
        rows = auto_ghost(dry_run=a.dry_run)
        print(("Would close" if a.dry_run else "Closed") + f" {len(rows)} as Ghosted" + "".join(f"\n  #{i} {c} - {t} ({d}d)" for i, c, t, d in rows))
    elif a.backfill_apply:
        print(backfill_apply_details(dry_run=a.dry_run))
    elif a.migrate:
        print(migrate())
    elif a.backfill:
        print(backfill_rejections())
    else:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import dashboard
        print(json.dumps(dashboard.load_jobs()["why_not"], indent=1))


if __name__ == "__main__":
    main()
