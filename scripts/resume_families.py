#!/usr/bin/env python3
"""Role-family resumes: the master resume with one phrase swapped in the summary's first sentence.

Why: a tailored resume per posting is used once, so you can never learn which version converts. A handful of family
resumes can be compared. Families live in config.json -> automation.resume_families.

  resume_families.py --build        write <folder>/<master name>-<id>.docx (+ .pdf) from the master
  resume_families.py --list         show families, files and what each is for
  resume_families.py --pick ANGLE   print the family id for a job's Angle column value
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import settings  # noqa: E402
PHRASE = re.compile(r"(specializing in )(.*?)(, with \d+\+ years)", re.S)


def config():
    """Settings the families need: {"resume_master": path, "resume_families": {"folder", "families"}}. Off until families are configured."""
    c = settings.load()
    return {"resume_master": settings.resume_master(), "resume_families": c.get("resume_families") or {}}


def families(cfg=None):
    cfg = cfg or config()
    return (cfg.get("resume_families") or {}).get("families", [])


def folder(cfg=None):
    cfg = cfg or config()
    given = (cfg.get("resume_families") or {}).get("folder", "")
    return os.path.expanduser(given) if given else os.path.join(settings.apps_dir() or ROOT, "resume-families")


def file_for(fam, ext="docx", cfg=None):
    base = os.path.splitext(os.path.basename(os.path.expanduser((cfg or config())["resume_master"])))[0]
    return os.path.join(folder(cfg), f"{base}-{fam['id']}.{ext}")


def pick(angle, cfg=None):
    """Family dict for a job row's Angle. An angle no family claims falls back to the first family."""
    fams = families(cfg)
    for f in fams:
        if angle in f.get("angles", []):
            return f
    return fams[0] if fams else None


def swap_phrase(xml, specializing):
    """Replace the 'specializing in ...' phrase in the summary. Raises when the master's wording doesn't match."""
    esc = specializing.replace("&", "&amp;")
    new, n = PHRASE.subn(lambda m: m.group(1) + esc + m.group(3), xml, count=1)
    if n != 1:
        raise ValueError("couldn't find 'specializing in ..., with N+ years' in the master summary; update PHRASE")
    return new


def build_one(master, out, specializing):
    zin = zipfile.ZipFile(master)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                data = swap_phrase(data.decode("utf-8"), specializing).encode("utf-8")
            zout.writestr(item, data)


def build(pdf=True):
    cfg = config()
    master = os.path.expanduser(cfg["resume_master"])
    os.makedirs(folder(cfg), exist_ok=True)
    made = []
    for f in families(cfg):
        out = file_for(f, cfg=cfg)
        build_one(master, out, f["specializing"])
        if pdf:
            t = tempfile.mkdtemp()
            try:
                subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", t, out], capture_output=True, timeout=180)
                src = os.path.join(t, os.path.basename(out)[:-5] + ".pdf")
                if os.path.exists(src):
                    shutil.move(src, out[:-5] + ".pdf")
            finally:
                shutil.rmtree(t, True)
        made.append(out)
    return made


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--build", action="store_true")
    g.add_argument("--list", action="store_true")
    g.add_argument("--pick", metavar="ANGLE")
    a = ap.parse_args()
    if a.build and not families():
        sys.exit("No families configured: add resume_families to config.json (see config.example.json).")
    if a.build:
        for m in build():
            print("built", m)
    elif a.list:
        for f in families():
            print(f"{f['id']:11} {f['label']:34} angles={f['angles']}  {os.path.exists(file_for(f))}")
    else:
        f = pick(a.pick)
        print(f["id"] if f else "")


if __name__ == "__main__":
    sys.exit(main())
