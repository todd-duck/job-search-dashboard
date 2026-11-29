#!/usr/bin/env python3
"""When are two postings the same job?

The old rule was company + title. That wrongly merged different openings that share a title (for example one "Senior Solutions Engineer"
posted separately for different regions and pay bands): the second one was dropped as "already seen" and could not be added by hand.

New rule: same company + title is a duplicate only when the places overlap (or either place is unknown, which stays conservative: a
LinkedIn tracker row has no location, so it still blocks). Different, known places = a separate posting, kept and flagged as similar.
An identical URL is always the same posting; that check happens before this one.
"""
import re

STATES = {"alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
          "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky",
          "louisiana": "la", "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms", "missouri": "mo",
          "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc",
          "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc",
          "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
          "wisconsin": "wi", "wyoming": "wy"}
GENERIC = {"us", "usa", "u.s.", "remote", "united states", "metro", "hybrid", "anywhere", "onsite", "on-site", "or", "and", "the", "area", "greater"}


def loc_tokens(loc):
    """Region/city tokens from a location string. 'US-IL-Remote / Dallas, TX' -> {'il', 'dallas', 'tx'}. Empty set = unknown."""
    out = set()
    for part in re.split(r"[/;|,\n]|\s-\s|(?<=\w)-(?=\w)|\(|\)", str(loc or "").lower()):
        words = [w for w in re.findall(r"[a-z]+", part) if w not in GENERIC]
        if words:
            name = " ".join(words)
            out.add(STATES.get(name, name))
            out.update(STATES[w] for w in words if w in STATES)  # "Remote - Georgia" and "US-GA-Remote" both give 'ga'
    out.discard("or")  # the word "or" is not Oregon
    return out


def same_place(a, b):
    ta, tb = loc_tokens(a), loc_tokens(b)
    return not ta or not tb or bool(ta & tb)


def is_dup(key, location, known):
    """known: {key: [locations seen]} (or a plain set of keys, which counts as location unknown)."""
    if key not in known:
        return False
    locs = known[key] if isinstance(known, dict) else [""]
    return any(same_place(l, location) for l in locs)


def remember(known, key, location):
    known.setdefault(key, []).append(location or "")
