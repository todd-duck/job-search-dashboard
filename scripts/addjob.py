#!/usr/bin/env python3
"""Add a job by hand: the dashboard's "Add job" form, or the command line.

  addjob.py --company X --title Y --jd-file FILE [--url U] [--location L] [--salary S] [--letter yes|no|auto]

Scores the pasted posting with the same rules as the daily run (prefilter, tier, one model judgment), logs it as a new row,
sets the status to Apply and sets the cover-letter choice. It never drops the row: you chose it, so a failed rule shows up
as a flag in the row's gaps instead. The dashboard then queues the normal "Prepare application" run; nothing is ever submitted.
"""
import argparse
import json
import os
import re
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_jobs as fj  # noqa: E402
import log_jobs as lj  # noqa: E402
import identity  # noqa: E402
import settings  # noqa: E402
import run_cycle as rc  # noqa: E402

MIN_JD, MAX_JD = 200, 60000
SOURCE = "manual-add"


def _clean(s, n):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(s or "")).strip()[:n]


def read_posting(url):
    """Read a posting from its link: Ashby, Greenhouse and Lever have public APIs; anything else is tried as a page with
    JSON-LD JobPosting data. Returns {company, title, location, salary, jd} or None when the link can't be read."""
    m = re.match(r"https?://([^/]+)/([^/?#]+)(?:/jobs)?/([0-9a-zA-Z-]+)", url)
    try:
        if m and m.group(1).endswith("ashbyhq.com"):
            slug, jid = m.group(2), m.group(3)
            for j in fj.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true").get("jobs", []):
                if jid in j.get("jobUrl", ""):
                    locs = [j.get("location", "")] + [a.get("location", "") for a in j.get("secondaryLocations") or []]
                    return {"company": slug.replace("-", " ").title(), "title": j["title"], "location": " / ".join(filter(None, locs)),
                            "salary": (j.get("compensation") or {}).get("compensationTierSummary") or "",
                            "jd": fj.text(j.get("descriptionPlain") or j.get("descriptionHtml", ""))}
            return None
        if m and "greenhouse.io" in m.group(1):
            slug, jid = m.group(2), m.group(3)
            j = fj.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}")
            return {"company": slug.replace("-", " ").title(), "title": j["title"], "location": (j.get("location") or {}).get("name", ""),
                    "salary": "", "jd": fj.text(j.get("content", ""))}
        if m and m.group(1).endswith("lever.co"):
            slug, jid = m.group(2), m.group(3)
            j = fj.get_json(f"https://api.lever.co/v0/postings/{slug}/{jid}")
            return {"company": slug.replace("-", " ").title(), "title": j["text"], "location": (j.get("categories") or {}).get("location", ""),
                    "salary": "", "jd": (j.get("descriptionPlain") or "") + "\n" + (j.get("additionalPlain") or "")}
        page = fj.get(url).decode("utf-8", "replace")
        for blk in re.findall(r'<script[^>]+ld\+json[^>]*>(.*?)</script>', page, re.S):
            try:
                d = json.loads(blk)
            except ValueError:
                continue
            for x in (d if isinstance(d, list) else d.get("@graph", [d])):
                if isinstance(x, dict) and x.get("@type") == "JobPosting":
                    loc = x.get("jobLocation") or {}
                    loc = (loc[0] if isinstance(loc, list) and loc else loc) or {}
                    addr = loc.get("address", {}) if isinstance(loc, dict) else {}
                    return {"company": (x.get("hiringOrganization") or {}).get("name", ""), "title": x.get("title", ""),
                            "location": ", ".join(filter(None, [addr.get("addressLocality"), addr.get("addressRegion")])) if isinstance(addr, dict) else "",
                            "salary": "", "jd": fj.text(x.get("description", ""))}
    except Exception:  # noqa: BLE001  any network or parse failure just means "paste it instead"
        return None
    return None


def add_by_hand(company, title, jd, url="", location="", salary="", letter=None, judge=True):
    """Returns {"id", "score", "tier", "angle", "warnings"}. letter: True/False, or None = A-tier only (the existing default)."""
    company, title, location, salary = _clean(company, 80), _clean(title, 120), _clean(location, 120), _clean(salary, 80)
    jd, url = _clean(jd, MAX_JD), _clean(url, 600)
    if url and not re.match(r"https?://", url):
        raise ValueError("The link must start with http:// or https:// (or leave it blank).")
    if not url and len(jd) < MIN_JD:
        raise ValueError(f"Give a link to the posting, or paste the whole job description (at least {MIN_JD} characters).")
    if len(jd) < MIN_JD:  # link only: read the posting from it
        post = read_posting(url)
        if not post or len(_clean(post["jd"], MAX_JD)) < MIN_JD:
            raise ValueError("I couldn't read the job description from that link (it may need a login or load with JavaScript). "
                             f"Paste the job description into the box instead (at least {MIN_JD} characters).")
        jd = _clean(post["jd"], MAX_JD)
        company, title = company or _clean(post["company"], 80), title or _clean(post["title"], 120)
        location, salary = location or _clean(post["location"], 120), salary or _clean(post["salary"], 80)
    if not company or not title:
        raise ValueError("Company and role are both required (they could not be read from the link).")
    cfg = settings.load()
    seen = lj.load_seen()
    key = fj.norm_key(company, title)
    url = url or f"manual://{lj.company_slug(company)}-{lj._slugify(title)}-{lj.TODAY}"
    stale = []
    for u, v in seen.items():
        if u == url or (v.get("key") == key and identity.same_place(v.get("location"), location)):
            if not v.get("id"):  # filtered out by an earlier run and never given a row: choosing it by hand overrides that
                stale.append(u)
                continue
            raise ValueError(f"Already tracked as #{v.get('id')} ({v.get('status')}). Change its status to Apply instead.")
    warnings = []
    for u, v in seen.items():  # same company and title, but a different place: a separate opening, so say how it differs
        if v.get("key") == key and v.get("id") and u != url:
            warnings.append(f"Same title as #{v['id']} ({v.get('status')}) but a different location ({v.get('location') or 'unknown'}): treated as a separate posting.")
    prior = fj.prior_applications(company, cfg)
    if prior:
        warnings.append("You already applied or prepared here: " + "; ".join(prior[:3]) + ".")

    j = fj.job(SOURCE, company, title, location, url, date.today().isoformat(), jd, salary=salary)
    real_load_seen = fj.load_seen
    fj.load_seen = lambda c: (set(), set())  # same trick as saved.py: score it even though it is new to seen.json anyway
    try:
        kept, reasons, _ = fj.prefilter([j], cfg, 3650)
    finally:
        fj.load_seen = real_load_seen
    why, gaps, angle, score, tier, sal = "Added by hand.", "", "", "—", "", salary or "—"
    if not kept:
        warnings.append(f"Fails the search rules: {', '.join(reasons) or 'filtered'}.")
        score, tier = "0", "C"
    else:
        j = kept[0]
        j["description"] = j["description"][:6000]
        sal = fj.salary_label(j) or sal
        sc = cfg["scoring"]
        ok, locnote = rc.location_ok(j)
        if not ok:
            warnings.append("Location unconfirmed: it is not clearly remote US or in your home area.")
        pts, tier = j["prescore"]["points"], j["prescore"]["tier"]
        why = "; ".join(j["prescore"]["breakdown"]) or why
        res = {}
        if judge and ok and tier != "C":
            try:
                auto = {**rc.DEFAULTS, **cfg.get("automation", {})}
                profile = open(os.path.join(lj.ROOT, "search-instructions.md")).read()
                res, _note = rc.judge([j], profile, auto, False)
            except Exception as e:  # noqa: BLE001  a model failure must not block adding the job
                warnings.append(f"Model judgment unavailable ({type(e).__name__}); scored by the rules only.")
        e = res.get(j["url"])
        if e:
            r = rc.resolve(e, j["title"])
            pts += r["adjust"] + rc.angle_adjust(sc, r["angle"])
            angle, why = r["angle"], r["why"] or why
            gaps = rc.clean(rc.dedupe_sentences(" ".join(x for x in (rc.det_gaps(j, locnote), r["gaps"]) if x)), 600)
            if r["drop"]:
                warnings.append(f"The normal run would drop this: {r['drop']}.")
            if j["strong_hits"]:
                tier = "A" if pts >= sc["a_tier"] else "B" if pts >= sc["b_tier"] else "C"
            else:
                tier = "C"
        elif tier != "C":
            tier = "B" if pts >= sc["b_tier"] else "C"
        score = str(pts)
        if tier == "C" and not warnings:
            warnings.append("Scores C under the search rules (no strong-match theme).")

    entry = {"key": key, "url": url, "company": company, "title": title, "location": location or "—", "angle": angle,
             "score": int(score) if score.lstrip("-").isdigit() else None, "tier": tier, "salary": sal,
             "posted_at": lj.TODAY, "source": SOURCE, "source_label": SOURCE, "status": "New", "why": why,
             "gaps": " ".join(["Added by hand."] + warnings + ([gaps] if gaps else [])).strip(), "description": jd}
    if stale:
        for u in stale:
            seen.pop(u, None)
        lj.save_seen(seen)
        warnings.append("An earlier run had filtered this posting out; you added it by hand.")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"logged": [entry], "dropped": []}, f)
    try:
        lj.add(f.name)
    finally:
        os.unlink(f.name)
    jid = lj.load_seen()[url]["id"]
    res = lj.set_statuses([{"id": jid, "status": "Apply"}])
    if res.get("errors"):
        raise ValueError("; ".join(res["errors"]))
    lj.set_cover_letter(jid, (tier == "A") if letter is None else letter)
    return {"id": jid, "score": score, "tier": tier, "angle": angle, "warnings": warnings}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--jd-file", default="")
    ap.add_argument("--url", default="")
    ap.add_argument("--location", default="")
    ap.add_argument("--salary", default="")
    ap.add_argument("--letter", choices=("yes", "no", "auto"), default="auto")
    ap.add_argument("--no-judge", action="store_true", help="rules only, no model call")
    a = ap.parse_args()
    out = add_by_hand(a.company, a.title, (open(a.jd_file).read() if a.jd_file else ""), a.url, a.location, a.salary,
                      {"yes": True, "no": False, "auto": None}[a.letter], judge=not a.no_judge)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
