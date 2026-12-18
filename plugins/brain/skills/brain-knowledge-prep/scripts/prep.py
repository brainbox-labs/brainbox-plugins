#!/usr/bin/env python3
"""brain-knowledge-prep: inventory, approve, build and verify a folder of company files.

<out>/manifest.json is the single source of truth (one row per source file).
The model and the user edit only the manifest. `build` is a pure function of
(source folder, approved manifest). The manifest is never uploaded: it sits in
<out>/, next to base/ and tenant/.

  prep.py inventory <source> <out>   write the manifest, deterministic fields filled
  prep.py signals   <out>            re-print reorg signals (after destinations are set)
  prep.py approve   <out>            resolve decisions, validate, record the approved hash
  prep.py build     <source> <out>   write out/base, out/tenant, out/tenant/audit.md
  prep.py verify    <source> <out> [--dry-run-json file]   JSON report, exit 0 only if all pass

Python 3.9+, standard library only. Text extraction uses `brainbox collect files`.
"""
from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET

MIN_BRAINBOX = (0, 22, 5)
OUT_REASONS = ["duplicate", "junk", "media", "complex_sheet", "personal_note",
               "unsupported", "user_excluded", "no_text"]
DESTS = ["base", "tenant", "out"]
PII_ACTIONS = ["keep", "redact", "out"]
NO_TEXT_MIN_CHARS = 20
MAX_ZIP_DEPTH = 3
MAX_ZIP_MEMBERS = 20000
MAX_ZIP_BYTES = 1 << 30
MAX_XML_BYTES = 200 << 20

MEDIA_EXT = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tif", "tiff", "svg", "heic",
             "mp4", "mov", "avi", "mkv", "webm", "m4v", "mp3", "wav", "m4a", "flac", "ogg", "aac"}
TEXT_EXT = {"md", "markdown", "txt", "html", "htm", "csv", "tsv"}
COLLECT_EXT = {"md", "markdown", "txt", "html", "htm", "pdf", "docx"}
JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
JUNK_FOLDERS = re.compile(r"^(new folder.*|untitled.*|misc|stuff|old)$", re.I)
PERSONAL_RE = re.compile(
    r"(?<!\d)1\s*[:\-_]\s*1(?!\d)|\bone[\s_-]*on[\s_-]*one\b|\b1on1\b|"
    r"\bperformance[\s_-]*review\b|\b(dear[\s_-]*)?(diary|journal)\b", re.I)
VERSION_RE = re.compile(
    r"[\s_.-]*(\(\d+\)|v\d+|final|copy|\d{4}[-_]?\d{2}[-_]?\d{2}|\d{2}[-_]\d{2}[-_]\d{4})$", re.I)


class PrepError(Exception):
    pass


# ---------------------------------------------------------------- hashing / json

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def manifest_hash(m):
    return sha256_bytes(canon({k: v for k, v in m.items() if k not in ("approved_hash", "out_hash")}).encode())


def walk_files(root):
    """Regular files under root (symlinks ignored), as sorted posix relpaths."""
    found = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns.sort()
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            found.append(os.path.relpath(p, root).replace(os.sep, "/"))
    return sorted(found)


def source_tree_hash(source):
    lines = [f"{rel}\0{sha256_file(os.path.join(source, rel))}" for rel in walk_files(source)]
    return sha256_bytes("\n".join(lines).encode())


def out_tree_hash(out):
    lines = []
    for part in ("base", "tenant"):
        root = os.path.join(out, part)
        for rel in walk_files(root) if os.path.isdir(root) else []:
            lines.append(f"{part}/{rel}\0{sha256_file(os.path.join(root, rel))}")
    return sha256_bytes("\n".join(lines).encode())


def load_manifest(out):
    p = os.path.join(out, "manifest.json")
    if not os.path.isfile(p):
        raise PrepError(f"no manifest at {p}; run inventory first")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_manifest(out, m):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")


# ---------------------------------------------------------------- source enumeration

class Entry:
    def __init__(self, rel, path, mtime):
        self.rel, self.path, self.mtime = rel, path, mtime


def _is_unsafe_name(name):
    parts = name.replace("\\", "/").split("/")
    return name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name) is not None


def _expand_zip(path, rel, scratch, depth, entries, counter):
    """Expand a zip into scratch. Returns False (nothing added) if it is unsafe or too big."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        return False
    with z:
        infos = [i for i in sorted(z.infolist(), key=lambda i: i.filename) if not i.filename.endswith("/")]
        if len(infos) > MAX_ZIP_MEMBERS or sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            return False
        if any(_is_unsafe_name(i.filename) or i.flag_bits & 1 for i in infos):
            return False
        counter[0] += 1
        base = os.path.join(scratch, f"z{counter[0]}")
        added = []
        for info in infos:
            dest = os.path.join(base, *info.filename.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            mt = int(datetime.datetime(*info.date_time, tzinfo=datetime.timezone.utc).timestamp())
            added.append((f"{rel}/{info.filename}", dest, mt))
    for mrel, mpath, mt in added:
        if mrel.lower().endswith(".zip") and depth < MAX_ZIP_DEPTH and zipfile.is_zipfile(mpath):
            sub = []
            if _expand_zip(mpath, mrel, scratch, depth + 1, sub, counter):
                entries.extend(sub)
                continue
        entries.append(Entry(mrel, mpath, mt))
    return True


def enumerate_source(source, scratch):
    entries, counter = [], [0]
    for rel in walk_files(source):
        p = os.path.join(source, rel)
        if rel.lower().endswith(".zip") and zipfile.is_zipfile(p):
            if _expand_zip(p, rel, scratch, 1, entries, counter):
                continue
        entries.append(Entry(rel, p, int(os.stat(p).st_mtime)))
    entries.sort(key=lambda e: e.rel)
    return entries


# ---------------------------------------------------------------- type detection

def sniff(head):
    if head.startswith(b"\x89PNG"): return "media"
    if head.startswith(b"\xff\xd8\xff"): return "media"
    if head.startswith(b"GIF8"): return "media"
    if head[:4] == b"RIFF" or head[4:8] == b"ftyp": return "media"
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"): return "media"
    if head.startswith((b"OggS", b"fLaC", b"\x1a\x45\xdf\xa3", b"II*\x00", b"MM\x00*")): return "media"
    if head.startswith(b"%PDF"): return "pdf"
    if head.startswith(b"PK\x03\x04"): return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0"): return "ole"
    return None


def detect_kind(path, ext):
    """Return 'media', 'table', 'spreadsheet', 'document' or 'unsupported' (extension checked against magic bytes)."""
    with open(path, "rb") as f:
        head = f.read(8192)
    magic = sniff(head)
    if ext in MEDIA_EXT:
        if ext in ("svg", "bmp") and magic is None:
            return "media"
        return "media" if magic == "media" else "unsupported"
    if magic == "media":
        return "media"
    if ext == "pdf":
        return "document" if magic == "pdf" else "unsupported"
    if ext in ("docx", "xlsx"):
        if magic != "zip":
            return "unsupported"
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        except zipfile.BadZipFile:
            return "unsupported"
        need = "word/" if ext == "docx" else "xl/workbook.xml"
        if "[Content_Types].xml" not in names or not any(n.startswith(need) for n in names):
            return "unsupported"
        return "document" if ext == "docx" else "spreadsheet"
    if ext in TEXT_EXT:
        if magic is not None or b"\x00" in head:
            return "unsupported"
        return "table" if ext in ("csv", "tsv") else "document"
    return "unsupported"


def is_junk(rel, size):
    parts = rel.split("/")
    name = parts[-1]
    if size == 0:
        return True
    if name.lower() in JUNK_NAMES or name.startswith("~$") or name.startswith("._"):
        return True
    if name.lower().endswith(".tmp") or "__MACOSX" in parts[:-1]:
        return True
    return False


# ---------------------------------------------------------------- PII

def _luhn(digits):
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2
            d = d - 9 if d > 9 else d
        total += d
        alt = not alt
    return total % 10 == 0


def _iban_ok(s):
    s = re.sub(r"\s", "", s).upper()
    if not 15 <= len(s) <= 34:
        return False
    r = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in r)) % 97 == 1


_STREET = (r"\d{1,5}\s+(?:[A-Z][\w'.-]*\s+){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|"
           r"Boulevard|Blvd|Way|Court|Ct|Place|Pl)\b\.?(?:,?\s+[A-Z][\w.-]*(?:\s[A-Z][\w.-]*)?)?")
_DATE = (r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|"
         r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}|"
         r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?,?\s+\d{4})")

# Priority order: earlier types claim their span, later types cannot match inside it.
PII_PATTERNS = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), None),
    ("iban_bank", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b"), _iban_ok),
    ("card", re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"),
     lambda s: 13 <= len(re.sub(r"\D", "", s)) <= 19 and _luhn(re.sub(r"\D", "", s))),
    ("national_id", re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])|\b[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]\b"), None),
    ("date_of_birth", re.compile(r"(?i)\b(?:dob|date of birth|birth ?date|born(?: on)?)\W{0,4}" + _DATE), None),
    ("home_address", re.compile(r"(?i:\b(?:home|residential|residence|lives at|resides at)(?: address)?\W{0,4})" + _STREET), None),
    ("phone", re.compile(r"(?<![\w+.-])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?|\d{2,4}[ .-])\d{3,4}[ .-]\d{3,4}(?![\w-])"), None),
]
PII_TYPES = [t for t, _, _ in PII_PATTERNS]


def find_pii(text):
    """Non-overlapping hits [(type, start, end)] in priority order of the types."""
    taken, hits = [], []
    for ptype, rx, check in PII_PATTERNS:
        for mo in rx.finditer(text):
            s, e = mo.span()
            if any(s < te and ts < e for ts, te in taken):
                continue
            if check and not check(mo.group(0)):
                continue
            taken.append((s, e))
            hits.append((ptype, s, e))
    return sorted(hits, key=lambda h: h[1])


def pii_counts(text):
    counts = {}
    for t, _, _ in find_pii(text):
        counts[t] = counts.get(t, 0) + 1
    return [{"type": t, "count": counts[t]} for t in PII_TYPES if t in counts]


def redact(text, types):
    out, pos = [], 0
    for t, s, e in find_pii(text):
        if t in types:
            out.append(text[pos:s])
            out.append(f"[REDACTED:{t}]")
            pos = e
    out.append(text[pos:])
    return "".join(out)


# ---------------------------------------------------------------- brainbox

def brainbox_version():
    try:
        r = subprocess.run(["brainbox", "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    mo = re.search(r"(\d+)\.(\d+)\.(\d+)", r.stdout + r.stderr)
    return ".".join(mo.groups()) if mo else None


def _collect_batch(paths):
    """Run one `brainbox collect files` call from a fresh scratch folder. Returns {realpath: text}."""
    results = {}
    with tempfile.TemporaryDirectory() as scratch:
        os.makedirs(os.path.join(scratch, ".brainbox"))
        subprocess.run(["brainbox", "collect", "files"] + paths, cwd=scratch,
                       capture_output=True, text=True, timeout=1800)
        root = os.path.join(scratch, ".brainbox", "collected", "files")
        if not os.path.isdir(root):
            return results
        for run in sorted(os.listdir(root)):
            mp = os.path.join(root, run, "manifest.json")
            if not os.path.isfile(mp):
                continue
            with open(mp, encoding="utf-8") as f:
                items = json.load(f).get("items", [])
            for it in items:
                fp = os.path.join(root, run, it["file"])
                if os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        results[os.path.realpath(it["source"])] = f.read().decode("utf-8", "replace")
    return results


def collect_texts(items):
    """items: [(key, path)] -> {key: text or None}. Batches never repeat a basename (collect names outputs by it)."""
    pending = list(items)
    texts = {}
    while pending:
        batch, seen, rest = [], set(), []
        for key, path in pending:
            b = os.path.basename(path)
            if b in seen or len(batch) >= 100:
                rest.append((key, path))
            else:
                seen.add(b)
                batch.append((key, path))
        got = _collect_batch([p for _, p in batch])
        for key, path in batch:
            texts[key] = got.get(os.path.realpath(path))
        missing = [(k, p) for k, p in batch if texts[k] is None]
        if 1 < len(batch) and missing and len(missing) < len(batch):
            for k, p in missing:  # one bad file can abort a batch: retry alone
                texts[k] = _collect_batch([p]).get(os.path.realpath(p))
        pending = rest
    return texts


# ---------------------------------------------------------------- tables

def _decode(b):
    try:
        return b.decode("utf-8-sig")
    except UnicodeDecodeError:
        return b.decode("cp1252", "replace")


def _csv_text(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def table_text(path, ext):
    with open(path, "rb") as f:
        text = _decode(f.read())
    rows = list(csv.reader(io.StringIO(text), delimiter="\t" if ext == "tsv" else ","))
    return _csv_text(rows)


_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DATE_IDS = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))


def _xml(z, name):
    info = z.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise PrepError(f"xlsx part too large: {name}")
    data = z.read(name)
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data[:65536]:
        raise PrepError(f"xlsx part has a DTD: {name}")
    return ET.fromstring(data)


def _col_index(ref):
    letters = re.match(r"[A-Z]+", ref).group(0)
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _date_styles(z):
    if "xl/styles.xml" not in z.namelist():
        return set()
    root = _xml(z, "xl/styles.xml")
    custom = {}
    for nf in root.iter(_MAIN + "numFmt"):
        code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", nf.get("formatCode", ""))
        if re.search(r"[ymdhs]", code, re.I):
            custom[int(nf.get("numFmtId"))] = True
    out = set()
    xfs = root.find(_MAIN + "cellXfs")
    for i, xf in enumerate(xfs if xfs is not None else []):
        fid = int(xf.get("numFmtId", "0"))
        if fid in _DATE_IDS or fid in custom:
            out.add(i)
    return out


def read_xlsx(path):
    """Return {'sheets': [(name, csv_text)], 'complex': [reasons]}. Empty sheets are skipped."""
    reasons = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if any(n.startswith(("xl/pivotTables/", "xl/pivotCache/")) for n in names):
            reasons.append("pivot")
        if any(n.startswith(("xl/charts/", "xl/chartsheets/")) for n in names):
            reasons.append("chart")
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in _xml(z, "xl/sharedStrings.xml").iter(_MAIN + "si"):
                shared.append("".join(t.text or "" for t in si.iter(_MAIN + "t")
                                      if not _in_phonetic(si, t)))
        date_styles = _date_styles(z)
        wb = _xml(z, "xl/workbook.xml")
        rels = {r.get("Id"): r.get("Target") for r in _xml(z, "xl/_rels/workbook.xml.rels")}
        sheets = []
        for sh in wb.iter(_MAIN + "sheet"):
            target = rels.get(sh.get(_REL + "id"), "")
            target = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if target not in names:
                continue
            root = _xml(z, target)
            if root.find(_MAIN + "mergeCells") is not None:
                reasons.append("merged")
            grid, formula = {}, False
            for c in root.iter(_MAIN + "c"):
                if c.find(_MAIN + "f") is not None:
                    formula = True
                v = c.find(_MAIN + "v")
                t = c.get("t")
                if t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(_MAIN + "t"))
                elif v is None or v.text is None:
                    continue
                elif t == "s":
                    val = shared[int(v.text)]
                elif t == "b":
                    val = "TRUE" if v.text.strip() == "1" else "FALSE"
                elif t in ("str", "e"):
                    val = v.text
                else:
                    val = v.text
                    if int(c.get("s", "0")) in date_styles:
                        try:
                            d = datetime.datetime(1899, 12, 30) + datetime.timedelta(days=float(val))
                            val = d.strftime("%Y-%m-%d") if d.time() == datetime.time() else d.strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, OverflowError):
                            pass
                if val == "":
                    continue
                ref = c.get("r")
                row = int(re.search(r"\d+", ref).group(0))
                grid[(row, _col_index(ref))] = val
            if formula:
                reasons.append("formula")
            if not grid:
                continue
            rows_used = sorted({r for r, _ in grid})
            cols_used = sorted({c for _, c in grid})
            if rows_used[-1] - rows_used[0] + 1 != len(rows_used) or cols_used[-1] - cols_used[0] + 1 != len(cols_used):
                reasons.append("multiple_tables")
            body = [[grid.get((r, c), "") for c in range(cols_used[0], cols_used[-1] + 1)]
                    for r in range(rows_used[0], rows_used[-1] + 1)]
            sheets.append((sh.get("name"), _csv_text(body)))
    return {"sheets": sheets, "complex": sorted(set(reasons))}


def _in_phonetic(si, t):
    for rph in si.iter(_MAIN + "rPh"):
        if any(x is t for x in rph.iter(_MAIN + "t")):
            return True
    return False


def _safe_sheet(name):
    return re.sub(r"[^\w.-]+", "_", name).strip("_") or "sheet"


# ---------------------------------------------------------------- paths and outputs

def default_target(rel, kind, ext):
    if kind == "table":
        return re.sub(r"\.[^./]+$", "", rel) + ".csv"
    if kind == "spreadsheet":
        return re.sub(r"\.[^./]+$", "", rel) + ".csv"
    if ext in ("md",):
        return rel
    return re.sub(r"\.[^./]+$", "", rel) + ".md"


def target_for_rel(rel, kind, ext):
    t = default_target(rel, kind, ext)
    # an archive's members live in a folder named after the archive
    return re.sub(r"(?i)\.zip/", "/", t)


def row_outputs(row):
    """Relative paths this row produces (xlsx with several sheets produces several CSVs)."""
    t = row["final"].get("target_path") or row["proposed"].get("target_path")
    if not t:
        return []
    sheets = row.get("sheets") or []
    if len(sheets) > 1:
        stem = t[:-4] if t.endswith(".csv") else t
        return [f"{stem}__{_safe_sheet(s)}.csv" for s in sheets]
    return [t]


def eff_dest(row):
    f = row.get("final") or {}
    p = row["proposed"]
    return f.get("dest") or p.get("dest") or "tenant"


def eff_target(row):
    return (row.get("final") or {}).get("target_path") or row["proposed"].get("target_path")


# ---------------------------------------------------------------- reorg signals

def _style(stem):
    if " " in stem: return "spaces"
    if "_" in stem: return "snake"
    if "-" in stem: return "kebab"
    if re.search(r"[a-z][A-Z]", stem): return "camel"
    return None


def reorg_signals(rows, use_final=False):
    kept = [r for r in rows if (eff_dest(r) if use_final else (r["proposed"].get("dest") or "tenant")) != "out"]
    paths = [(eff_target(r) or r["path"], r) for r in kept]
    sig = []
    # version clutter
    groups = {}
    for p, r in paths:
        d, _, name = p.rpartition("/")
        stem, dot, ext = name.rpartition(".")
        base = VERSION_RE.sub("", stem if dot else name).lower()
        groups.setdefault((d, base, ext.lower()), []).append(p)
    clutter = sorted(p for g in groups.values() if len(g) > 1 for p in g)
    if clutter:
        sig.append({"signal": "version_clutter", "paths": clutter})
    junk = sorted({"/".join(p.split("/")[:i + 1]) for p, _ in paths for i, part in enumerate(p.split("/")[:-1])
                   if JUNK_FOLDERS.match(part)})
    if junk:
        sig.append({"signal": "junk_folder_names", "paths": junk})
    deep = sorted(p for p, _ in paths if p.count("/") > 4)
    if deep:
        sig.append({"signal": "too_deep", "paths": deep})
    per_dir = {}
    for p, _ in paths:
        per_dir.setdefault(p.rpartition("/")[0], []).append(p)
    flat = sorted(d or "." for d, ps in per_dir.items() if len(ps) > 25)
    if flat:
        sig.append({"signal": "too_flat", "paths": flat})
    if use_final:
        mixed = {}
        for p, r in paths:
            mixed.setdefault(p.rpartition("/")[0], set()).add(eff_dest(r))
        mf = sorted(d or "." for d, s in mixed.items() if {"base", "tenant"} <= s)
        if mf:
            sig.append({"signal": "mixed_folder", "paths": mf})
    styles = {}
    for p, _ in paths:
        d, _, name = p.rpartition("/")
        s = _style(name.rpartition(".")[0] or name)
        if s:
            styles.setdefault(d, set()).add(s)
    naming = sorted(d or "." for d, s in styles.items() if len(s) > 1)
    if naming:
        sig.append({"signal": "inconsistent_naming", "paths": naming})
    return sig


# ---------------------------------------------------------------- audit

def _one_line(s, n=100):
    return re.sub(r"[\s`]+", " ", s or "").strip()[:n]


def generate_audit(m):
    rows = sorted(m["files"], key=lambda r: r["path"])
    by = {"base": [], "tenant": [], "out": []}
    for r in rows:
        by[r["final"]["dest"]].append(r)
    lines = ["# Knowledge prep audit", "",
             f"Source files: {len(rows)}. Placed: tenant {len(by['tenant'])}, base {len(by['base'])}. "
             f"Left out: {len(by['out'])}.", ""]
    for dest in ("tenant", "base"):
        lines += [f"## Placed in {dest}", ""]
        lines += [f"- `{r['path']}` -> `{'`, `'.join(row_outputs(r))}`" for r in by[dest]] or ["- none"]
        lines.append("")
    lines += ["## Left out", ""]
    lines += [f"- `{r['path']}`: {r['final']['reason']}" for r in by["out"]] or ["- none"]
    lines += ["", "## Flagged", ""]
    flagged = []
    for r in by["out"]:
        reason = r["final"]["reason"]
        if reason == "media":
            flagged.append(f"- `{r['path']}`: artifact exists in the source ({_one_line(r.get('summary')) or 'not described'})")
        elif reason == "complex_sheet":
            flagged.append(f"- `{r['path']}`: complex spreadsheet, not stored. Point to the source data?")
        elif reason == "no_text":
            flagged.append(f"- `{r['path']}`: no text could be extracted (scanned?)")
        elif reason == "personal_note":
            flagged.append(f"- `{r['path']}`: personal note, belongs in the owner's personal pages")
    lines += flagged or ["- none"]
    lines += ["", "## Personal data decisions", ""]
    acts = m.get("pii_actions") or {}
    lines += [f"- {t}: {acts[t]}" for t in sorted(acts)] or ["- none found"]
    changed = sum(1 for r in rows if r["final"]["dest"] != "out" and
                  r["final"].get("target_path") != r["proposed"].get("target_path"))
    lines += ["", "## Folder layout", "",
              f"- reorganized: {'yes, ' + str(changed) + ' file(s) moved or renamed' if changed else 'no, original layout kept'}", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- workspace / row building

class Workspace:
    def __init__(self, source):
        self.source = os.path.abspath(source)

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="prep-")
        self.entries = enumerate_source(self.source, self.tmp)
        self.by_rel = {e.rel: e for e in self.entries}
        return self

    def __exit__(self, *a):
        shutil.rmtree(self.tmp, ignore_errors=True)


def _heading_text(text):
    lines = [l.strip().lstrip("#").strip() for l in text.splitlines() if l.strip()]
    return " ".join(lines[:3])


def cmd_inventory(source, out):
    source, out = os.path.abspath(source), os.path.abspath(out)
    if out == source or out.startswith(source + os.sep) or source.startswith(out + os.sep):
        raise PrepError("out must be a separate folder, not inside source (or the reverse)")
    if not os.path.isdir(source):
        raise PrepError(f"source is not a folder: {source}")
    if brainbox_version() is None:
        raise PrepError("brainbox is not installed or not on PATH")
    with Workspace(source) as ws:
        rows = []
        for e in ws.entries:
            size = os.path.getsize(e.path)
            ext = e.rel.rpartition(".")[2].lower() if "." in e.rel.rpartition("/")[2] else ""
            rows.append({"path": e.rel, "sha256": sha256_file(e.path), "size": size, "ext": ext,
                         "mtime": e.mtime, "kind": None, "summary": None, "pii": [], "dup_of": None,
                         "flags": [], "personal_note": None,
                         "proposed": {"dest": None, "target_path": None, "reason": None},
                         "final": {"dest": None, "target_path": None, "reason": None}})
        paths = {e.rel: e.path for e in ws.entries}
        # 2 junk (before duplicates, so empty files are junk, not duplicates of each other)
        for r in rows:
            if is_junk(r["path"], r["size"]):
                r["kind"] = "junk"
                r["proposed"].update(dest="out", reason="junk")
        # 1 duplicates: keep the shortest path, tie goes to the earliest mtime
        groups = {}
        for r in rows:
            if r["proposed"]["dest"] is None:
                groups.setdefault(r["sha256"], []).append(r)
        for g in groups.values():
            g.sort(key=lambda r: (len(r["path"]), r["mtime"], r["path"]))
            for r in g[1:]:
                r["dup_of"] = g[0]["path"]
                r["proposed"].update(dest="out", reason="duplicate")
        # 3 type by extension, checked against magic bytes
        for r in rows:
            if r["kind"] == "junk":
                continue
            kind = detect_kind(paths[r["path"]], r["ext"])
            r["kind"] = kind
            if r["proposed"]["dest"] == "out":
                continue
            if kind == "media":
                r["proposed"].update(dest="out", reason="media")
            elif kind == "unsupported":
                r["proposed"].update(dest="out", reason="unsupported")
        # 4 spreadsheets, 5 text extraction
        texts = {}
        live = [r for r in rows if r["proposed"]["dest"] != "out"]
        for r in live:
            p = paths[r["path"]]
            if r["kind"] == "table":
                texts[r["path"]] = [table_text(p, r["ext"])]
            elif r["kind"] == "spreadsheet":
                try:
                    x = read_xlsx(p)
                except (PrepError, ET.ParseError, zipfile.BadZipFile, KeyError, ValueError):
                    r["proposed"].update(dest="out", reason="unsupported")
                    r["kind"] = "unsupported"
                    continue
                if x["complex"]:
                    r["proposed"].update(dest="out", reason="complex_sheet")
                    r["flags"] += ["point to the source data?"] + [f"complex: {c}" for c in x["complex"]]
                    continue
                r["sheets"] = [n for n, _ in x["sheets"]]
                texts[r["path"]] = [t for _, t in x["sheets"]]
        docs = [(r["path"], paths[r["path"]]) for r in live
                if r["kind"] == "document" and r["proposed"]["dest"] != "out"]
        got = collect_texts(docs)
        for r in live:
            if r["kind"] == "document":
                if got.get(r["path"]) is None:
                    r["flags"].append("extract_failed")
                texts[r["path"]] = [got.get(r["path"]) or ""]
        for r in live:
            if r["proposed"]["dest"] == "out":
                continue
            ts = texts.get(r["path"], [""])
            alltext = "\n".join(ts)
            if len(alltext.strip()) < NO_TEXT_MIN_CHARS and not (r["kind"] == "table" and alltext.strip()):
                r["flags"].append("no_text")
                r["proposed"].update(dest="out", reason="no_text")
                continue
            name = r["path"].rpartition("/")[2]
            if PERSONAL_RE.search(name) or (r["kind"] == "document" and PERSONAL_RE.search(_heading_text(alltext))):
                r["kind"] = "personal_note_candidate"
                r["flags"].append("confirm personal note")
            r["pii"] = pii_counts(alltext)
        # 9 default target paths, de-collided
        kept = [r for r in rows if r["proposed"]["dest"] != "out"]
        for r in kept:
            k = "document" if r["kind"] == "personal_note_candidate" else r["kind"]
            r["proposed"]["target_path"] = target_for_rel(r["path"], k, r["ext"])
        seen = {}
        for r in kept:
            seen.setdefault(r["proposed"]["target_path"].lower(), []).append(r)
        for g in seen.values():
            if len(g) > 1:
                for r in g:
                    if r["proposed"]["target_path"].lower() != r["path"].lower():
                        r["proposed"]["target_path"] = r["path"] + (".md" if r["kind"] != "table" else ".csv")
        types = sorted({p["type"] for r in kept for p in r["pii"]}, key=PII_TYPES.index)
        m = {"version": 1, "source_tree_hash": source_tree_hash(source),
             "brainbox_version": brainbox_version(),
             "approved_hash": None, "out_hash": None,
             "pii_actions": {t: None for t in types}, "tenant_terms": None,
             "files": rows}
        save_manifest(out, m)
    counts = {}
    for r in m["files"]:
        key = r["proposed"]["reason"] if r["proposed"]["dest"] == "out" else "kept"
        counts[key] = counts.get(key, 0) + 1
    return {"manifest": os.path.join(out, "manifest.json"), "files": len(m["files"]), "counts": counts,
            "pii_types_found": types,
            "needs_model": ["summary (all rows)", "proposed.dest base|tenant (unset means tenant)",
                            "personal_note true|false on personal_note_candidate rows",
                            "pii_actions per type", "tenant_terms (list, may be empty)"],
            "reorg_signals": reorg_signals(m["files"])}


def cmd_signals(out):
    m = load_manifest(out)
    return {"reorg_signals": reorg_signals(m["files"], use_final=False) if not _resolved(m)
            else reorg_signals(m["files"], use_final=True),
            "note": "mixed_folder is only evaluated once decisions are resolved (approve)"}


def _resolved(m):
    return all((r.get("final") or {}).get("dest") for r in m["files"])


# ---------------------------------------------------------------- approve

def required_pii_types(m):
    """Types found in rows that are not left out before PII actions apply."""
    types = set()
    for r in m["files"]:
        if _pre_pii_dest(r) != "out":
            types |= {p["type"] for p in r["pii"]}
    return types


def _pre_pii_dest(r):
    f, p = r.get("final") or {}, r["proposed"]
    dest = f.get("dest") or p.get("dest") or "tenant"
    if dest != "out" and r["kind"] == "personal_note_candidate" and r.get("personal_note") is True:
        return "out"
    return dest


def cmd_approve(out):
    m = load_manifest(out)
    errors = []
    for r in m["files"]:
        p = r["proposed"]
        f = r.setdefault("final", {})
        dest = f.get("dest") or p.get("dest") or "tenant"
        if dest not in DESTS:
            errors.append(f"{r['path']}: dest must be base, tenant or out, got {dest!r}")
            continue
        if p.get("dest") == "out" and dest != "out":
            errors.append(f"{r['path']}: cannot include a file left out as {p.get('reason')}")
            continue
        reason = f.get("reason")
        if dest != "out" and r["kind"] == "personal_note_candidate":
            if r.get("personal_note") is None:
                errors.append(f"{r['path']}: confirm personal_note true or false")
            elif r["personal_note"]:
                dest, reason = "out", "personal_note"
        if dest == "out":
            if p.get("dest") == "out":
                reason = p["reason"]
            reason = reason or "user_excluded"
            if reason not in OUT_REASONS:
                errors.append(f"{r['path']}: reason {reason!r} not in {OUT_REASONS}")
        else:
            reason = None
        f["dest"], f["reason"] = dest, reason
        f["target_path"] = None if dest == "out" else (f.get("target_path") or p.get("target_path"))
    acts = m.get("pii_actions") or {}
    for t in sorted(required_pii_types(m)):
        if acts.get(t) not in PII_ACTIONS:
            errors.append(f"pii_actions.{t} must be one of {PII_ACTIONS}")
    for t, a in acts.items():
        if a is not None and a not in PII_ACTIONS:
            errors.append(f"pii_actions.{t} must be one of {PII_ACTIONS}")
    if not isinstance(m.get("tenant_terms"), list):
        errors.append("tenant_terms must be a list (empty if none)")
    if errors:
        raise PrepError("cannot approve:\n  " + "\n  ".join(errors))
    for r in m["files"]:  # PII 'out' leaves the file out
        if r["final"]["dest"] != "out" and any(acts.get(p["type"]) == "out" for p in r["pii"]):
            r["final"].update(dest="out", reason="user_excluded", target_path=None)
    m["approved_hash"], m["out_hash"] = None, None
    m["approved_hash"] = manifest_hash(m)
    save_manifest(out, m)
    kept = [r for r in m["files"] if r["final"]["dest"] != "out"]
    return {"approved_hash": m["approved_hash"], "base": sum(r["final"]["dest"] == "base" for r in kept),
            "tenant": sum(r["final"]["dest"] == "tenant" for r in kept),
            "left_out": len(m["files"]) - len(kept),
            "reorg_signals": reorg_signals(m["files"], use_final=True)}


# ---------------------------------------------------------------- build

def build_outputs(ws, m):
    """Pure function of (source, manifest): {'base/x.md': bytes, 'tenant/y.csv': bytes, 'tenant/audit.md': bytes}."""
    acts = m.get("pii_actions") or {}
    red = {t for t, a in acts.items() if a == "redact"}
    kept = [r for r in m["files"] if r["final"]["dest"] != "out"]
    missing = [r["path"] for r in m["files"] if r["path"] not in ws.by_rel]
    if missing:
        raise PrepError(f"source files missing: {missing[:5]}")
    docs = [(r["path"], ws.by_rel[r["path"]].path) for r in kept if r["kind"] in ("document", "personal_note_candidate")]
    got = collect_texts(docs)
    files = {}
    for r in kept:
        p = ws.by_rel[r["path"]].path
        if r["kind"] == "table":
            texts = [table_text(p, r["ext"])]
        elif r["kind"] == "spreadsheet":
            texts = [t for _, t in read_xlsx(p)["sheets"]]
        else:
            if got.get(r["path"]) is None:
                raise PrepError(f"text extraction failed for {r['path']}")
            texts = [got[r["path"]]]
        outs = row_outputs(r)
        if len(outs) != len(texts):
            raise PrepError(f"{r['path']}: expected {len(outs)} output(s), source gave {len(texts)}")
        for rel, text in zip(outs, texts):
            files[f"{r['final']['dest']}/{rel}"] = redact(text, red).encode("utf-8")
    files["tenant/audit.md"] = generate_audit(m).encode("utf-8")
    return files


def write_outputs(root, files):
    root_real = os.path.realpath(root)
    for rel, data in sorted(files.items()):
        dest = os.path.realpath(os.path.join(root, *rel.split("/")))
        if not dest.startswith(root_real + os.sep):
            raise PrepError(f"path escapes the output folder: {rel}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)


def cmd_build(source, out):
    source, out = os.path.abspath(source), os.path.abspath(out)
    m = load_manifest(out)
    if not m.get("approved_hash"):
        raise PrepError("manifest is not approved; run approve first")
    if manifest_hash(m) != m["approved_hash"]:
        raise PrepError("manifest changed after approval; get approval again")
    if source_tree_hash(source) != m["source_tree_hash"]:
        raise PrepError("source changed since inventory; run inventory again")
    if not _resolved(m):
        raise PrepError("manifest has unresolved rows; run approve")
    with Workspace(source) as ws:
        files = build_outputs(ws, m)
    for part in ("base", "tenant"):
        shutil.rmtree(os.path.join(out, part), ignore_errors=True)
    os.makedirs(os.path.join(out, "base"), exist_ok=True)
    os.makedirs(os.path.join(out, "tenant"), exist_ok=True)
    write_outputs(out, files)
    m["out_hash"] = out_tree_hash(out)
    save_manifest(out, m)
    return {"written": len(files), "out_hash": m["out_hash"],
            "base": sum(k.startswith("base/") for k in files), "tenant": sum(k.startswith("tenant/") for k in files)}


# ---------------------------------------------------------------- verify

def _out_files(out):
    res = {}
    for part in ("base", "tenant"):
        root = os.path.join(out, part)
        if os.path.isdir(root):
            for rel in walk_files(root):
                res[f"{part}/{rel}"] = os.path.join(root, rel)
    # symlinks and odd entries would be extra files too
    for part in ("base", "tenant"):
        for dp, dns, fns in os.walk(os.path.join(out, part)):
            for n in fns + dns:
                p = os.path.join(dp, n)
                if os.path.islink(p):
                    res[os.path.relpath(p, out).replace(os.sep, "/")] = p
    return res


def _read(p):
    with open(p, "rb") as f:
        return f.read()


def verify(source, out, dry_run_json=None):
    source, out = os.path.abspath(source), os.path.abspath(out)
    m = load_manifest(out)
    rows = m["files"]
    outfiles = _out_files(out)
    results = []

    def check(n, name, fn):
        try:
            status, detail = fn()
        except Exception as ex:  # a crashed check is a failed check
            status, detail = "fail", f"{type(ex).__name__}: {ex}"
        results.append({"id": n, "name": name, "status": status, "detail": detail})

    P = "pass"

    with Workspace(source) as ws:
        # 1
        def c1():
            now = source_tree_hash(source)
            return (P, "") if now == m.get("source_tree_hash") else ("fail", "source tree hash differs from the manifest")
        check(1, "source_tree_unchanged", c1)

        # 2
        def c2():
            src = {e.rel for e in ws.entries}
            have = [r["path"] for r in rows]
            dup = sorted({p for p in have if have.count(p) > 1})
            miss, orphan = sorted(src - set(have)), sorted(set(have) - src)
            bad = []
            if dup: bad.append(f"duplicate rows {dup[:5]}")
            if miss: bad.append(f"files without a row {miss[:5]}")
            if orphan: bad.append(f"rows without a file {orphan[:5]}")
            return ("fail", "; ".join(bad)) if bad else (P, f"{len(have)} rows")
        check(2, "one_row_per_source_file", c2)

        # 3
        def c3():
            bad = []
            for r in rows:
                f = r.get("final") or {}
                if f.get("dest") not in DESTS:
                    bad.append(f"{r['path']}: final.dest={f.get('dest')!r}")
                elif f["dest"] == "out" and f.get("reason") not in OUT_REASONS:
                    bad.append(f"{r['path']}: out reason {f.get('reason')!r}")
                elif f["dest"] != "out" and not f.get("target_path"):
                    bad.append(f"{r['path']}: no target_path")
            return ("fail", "; ".join(bad[:5])) if bad else (P, "")
        check(3, "every_row_has_valid_dest_and_reason", c3)

        # 4
        def c4():
            acts = m.get("pii_actions") or {}
            need = {p["type"] for r in rows if (r.get("final") or {}).get("dest") != "out" for p in r["pii"]}
            bad = sorted(t for t in need | set(acts) if acts.get(t) not in PII_ACTIONS)
            return ("fail", f"no action for {bad}") if bad else (P, f"{len(acts)} types decided")
        check(4, "every_pii_type_has_an_action", c4)

        # 5
        def c5():
            if not m.get("approved_hash"):
                return "fail", "manifest was never approved"
            return (P, "") if manifest_hash(m) == m["approved_hash"] else ("fail", "manifest hash differs from the approved hash")
        check(5, "manifest_matches_approved_hash", c5)

        expected = {}
        for r in rows:
            f = r.get("final") or {}
            if f.get("dest") in ("base", "tenant"):
                for o in row_outputs(r):
                    expected[f"{f['dest']}/{o}"] = r
        expected["tenant/audit.md"] = None

        # 6
        def c6():
            have, want = set(outfiles), set(expected)
            extra, missing = sorted(have - want), sorted(want - have)
            bad = []
            if extra: bad.append(f"extra files {extra[:5]}")
            if missing: bad.append(f"missing files {missing[:5]}")
            return ("fail", "; ".join(bad)) if bad else (P, f"{len(have)} files")
        check(6, "output_set_matches_manifest", c6)

        # 7
        def c7():
            with tempfile.TemporaryDirectory() as tmp:
                files = build_outputs(ws, m)
                write_outputs(tmp, files)
                other = {}
                for part in ("base", "tenant"):
                    for rel in walk_files(os.path.join(tmp, part)) if os.path.isdir(os.path.join(tmp, part)) else []:
                        other[f"{part}/{rel}"] = _read(os.path.join(tmp, part, rel))
            diff = sorted(k for k in set(other) | set(outfiles)
                          if k not in other or k not in outfiles or other[k] != _read(outfiles[k]))
            return ("fail", f"differs from a fresh rebuild: {diff[:5]}") if diff else (P, "")
        check(7, "rebuild_is_byte_identical", c7)

    # 8
    def c8():
        bad = []
        leak = {r["sha256"] for r in rows if (r.get("final") or {}).get("dest") == "out"
                and (r["final"].get("reason") != "duplicate")}
        by_sha = {}
        for k, p in outfiles.items():
            data = _read(p)
            h = sha256_bytes(data)
            by_sha.setdefault(h, []).append(k)
            if h in leak:
                bad.append(f"{k} has the bytes of a left-out source file")
        bad += [f"same content: {v}" for v in by_sha.values() if len(v) > 1]
        out_targets = {o for r in rows if (r.get("final") or {}).get("dest") == "out"
                       for o in row_outputs(r)}
        bad += [f"{k} is the target of a left-out row" for k in outfiles if k.split("/", 1)[1] in out_targets]
        return ("fail", "; ".join(bad[:5])) if bad else (P, "")
    check(8, "no_left_out_content_and_no_duplicate_content", c8)

    # 9
    def c9():
        bad = [k for k in outfiles if not k.endswith((".csv", ".md"))]
        for k, p in outfiles.items():
            if sniff(_read(p)[:8192]) is not None:
                bad.append(f"{k} is binary")
        bad += [r["path"] for r in rows if (r.get("final") or {}).get("dest") in ("base", "tenant")
                and r["kind"] not in ("document", "table", "personal_note_candidate")
                and not (r["kind"] == "spreadsheet" and r.get("sheets"))]
        return ("fail", f"not allowed in the output: {sorted(set(bad))[:5]}") if bad else (P, "")
    check(9, "formats_are_csv_and_md_only", c9)

    # 10
    def c10():
        bad, seen = [], {}
        for k in list(outfiles) + list(expected):
            part, _, rel = k.partition("/")
            if part not in ("base", "tenant") or not rel or rel.startswith("/") or "\\" in rel \
               or ".." in rel.split("/") or os.path.normpath(rel).replace(os.sep, "/") != rel:
                bad.append(f"unsafe path {k}")
        for k in expected:
            seen.setdefault(k.lower(), []).append(k)
        bad += [f"collision {v}" for v in seen.values() if len(v) > 1]
        keys = sorted(k.lower() for k in expected)
        bad += [f"{a} is both a file and a folder" for a in keys if any(b.startswith(a + "/") for b in keys)]
        for k, p in outfiles.items():
            if not os.path.realpath(p).startswith(os.path.realpath(out) + os.sep):
                bad.append(f"{k} resolves outside out/")
        return ("fail", "; ".join(bad[:5])) if bad else (P, "")
    check(10, "paths_inside_out_no_collisions", c10)

    # 11
    def c11():
        acts = m.get("pii_actions") or {}
        gone = {t for t, a in acts.items() if a in ("redact", "out")}
        bad = []
        for k, p in outfiles.items():
            if k.endswith((".md", ".csv")) and os.path.isfile(p):
                for t, _, _ in find_pii(_read(p).decode("utf-8", "replace")):
                    if t in gone:
                        bad.append(f"{k}: {t}")
        return ("fail", f"PII still present: {sorted(set(bad))[:5]}") if bad else (P, "")
    check(11, "no_pii_left_for_redact_or_out_types", c11)

    # 12
    def c12():
        terms = m.get("tenant_terms")
        if not isinstance(terms, list):
            return "fail", "tenant_terms is not a list"
        bad = []
        for k, p in outfiles.items():
            if k.startswith("base/") and os.path.isfile(p):
                low = _read(p).decode("utf-8", "replace").lower()
                bad += [f"{k}: {t}" for t in terms if t.strip() and t.strip().lower() in low]
        return ("fail", f"tenant terms in base: {bad[:5]}") if bad else (P, f"{len(terms)} terms checked")
    check(12, "base_has_no_tenant_terms", c12)

    # 13
    def c13():
        p = os.path.join(out, "tenant", "audit.md")
        if not os.path.isfile(p):
            return "fail", "tenant/audit.md missing"
        text = _read(p).decode("utf-8", "replace")
        bad = []
        if text != generate_audit(m):
            bad.append("audit.md differs from what the manifest regenerates")
        if find_pii(text):
            bad.append("audit.md contains PII hits")
        return ("fail", "; ".join(bad)) if bad else (P, "")
    check(13, "audit_matches_manifest_and_is_clean", c13)

    # 14
    def c14():
        v = brainbox_version()
        if v is None:
            return "fail", "brainbox not found"
        return (P, v) if tuple(int(x) for x in v.split(".")) >= MIN_BRAINBOX else ("fail", f"{v} < {'.'.join(map(str, MIN_BRAINBOX))}")
    check(14, "brainbox_version", c14)

    # 15
    def c15():
        if not dry_run_json:
            return "skip", "no --dry-run-json given"
        with open(dry_run_json, encoding="utf-8") as f:
            data = json.load(f)

        def find_added(o, depth=0):
            if isinstance(o, dict):
                if "added" in o:
                    return o["added"]
                if depth < 3:
                    for v in o.values():
                        r = find_added(v, depth + 1)
                        if r is not None:
                            return r
            return None
        added = find_added(data)
        if not isinstance(added, list):
            return "fail", "no `added` list in the dry-run JSON"
        got = set()
        for a in added:
            s = a if isinstance(a, str) else next((a[k] for k in ("path", "file", "relativePath", "name") if k in a), "")
            got.add(re.sub(r"^\./", "", s))
        want = {k.split("/", 1)[1] for k in outfiles if k.startswith("tenant/")}
        miss, extra = sorted(want - got), sorted(got - want)
        bad = []
        if miss: bad.append(f"not in added: {miss[:5]}")
        if extra: bad.append(f"added but not built: {extra[:5]}")
        return ("fail", "; ".join(bad)) if bad else (P, f"{len(want)} files")
    check(15, "dry_run_added_matches_tenant", c15)

    # 16
    def c16():
        if not m.get("out_hash"):
            return "fail", "no out_hash recorded; build has not run"
        return (P, "") if out_tree_hash(out) == m["out_hash"] else ("fail", "out/ changed since build")
    check(16, "out_hash_matches_build", c16)

    results.sort(key=lambda r: r["id"])
    return {"ok": all(r["status"] != "fail" for r in results), "checks": results}


# ---------------------------------------------------------------- cli

def main(argv=None):
    ap = argparse.ArgumentParser(prog="prep.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, args in (("inventory", ("source", "out")), ("signals", ("out",)), ("approve", ("out",)),
                       ("build", ("source", "out")), ("verify", ("source", "out"))):
        p = sub.add_parser(name)
        for a in args:
            p.add_argument(a)
        if name == "verify":
            p.add_argument("--dry-run-json")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "inventory": res = cmd_inventory(a.source, a.out)
        elif a.cmd == "signals": res = cmd_signals(a.out)
        elif a.cmd == "approve": res = cmd_approve(a.out)
        elif a.cmd == "build": res = cmd_build(a.source, a.out)
        else: res = verify(a.source, a.out, a.dry_run_json)
    except PrepError as ex:
        print(json.dumps({"error": str(ex)}, indent=2), file=sys.stdout)
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if a.cmd != "verify" or res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
