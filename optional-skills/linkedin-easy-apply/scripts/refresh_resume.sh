#!/bin/bash
# Regenerate the resume PDF (profile.resume_pdf) from profile.resume_source_docx when the docx is newer (or the PDF is missing).
# Prints "up to date" or "regenerated". Run in preflight so the PDF used for Easy Apply is never stale.
set -e
D="$(cd "$(dirname "$0")/.." && pwd)"
get() { python3 -c "import json,os,sys; print(os.path.expanduser(json.load(open(sys.argv[1]))['profile'][sys.argv[2]]))" "$D/config.json" "$1"; }
SRC="$(get resume_source_docx)"; OUT="$(get resume_pdf)"
if [ ! -f "$SRC" ]; then echo "source docx not found: $SRC" >&2; exit 1; fi
if [ -f "$OUT" ] && [ ! "$SRC" -nt "$OUT" ]; then echo "up to date"; exit 0; fi
T="$(mktemp -d)"
soffice --headless --convert-to pdf --outdir "$T" "$SRC" >/dev/null 2>&1
mv "$T/$(basename "${SRC%.docx}").pdf" "$OUT"; rmdir "$T"
echo "regenerated from $(basename "$SRC")"
