#!/usr/bin/env python3
"""brain-knowledge-prep: inventory, approve, build and verify a folder of company files.

<out>/manifest.json is the single source of truth (one row per source file).
The model and the user edit only the manifest. `build` is a pure function of
(source folder, approved manifest). The manifest is never uploaded: it sits in
<out>/, next to base/ and tenant/.

  prep.py inventory <source> <out>   write the manifest, deterministic fields filled
  prep.py signals   <out>            re-print reorg signals (after destinations are set)
  prep.py approve   <out>            resolve decisions, validate, record the approved hash
  prep.py build     <source> <out>   write out/base (with audit.md) and out/tenant/<name>/
  prep.py verify    <source> <out> [--dry-run-json <folder>=<file> ...]   JSON report, exit 0 only if all pass

Layout: <out>/base/ (the shared brain, with audit.md) and <out>/tenant/<name>/ per isolated tenant.
A row's final.dest is base, tenant:<name> or out. Tenants are listed in manifest.tenants as {name, terms}.

Every command prints JSON. Python 3.9+, standard library only. Text extraction uses `brainbox collect files`.

What the script decides (first matching rule wins, files in path order): duplicate (same hash; shortest path is
kept), junk (.DS_Store, ~$ locks, .tmp, empty), media, unsupported binaries, complex spreadsheets (formulas, pivots,
charts, macros, merged cells, several tables; also .xlsm), no_text (scanned), personal-note candidates, PII counts
(email, phone, national ID, IBAN, card with Luhn plus a card word or column header, date of birth, home address),
default target paths. Zips are expanded; members are rows named like a.zip/inner.md. Reorg signals: version
clutter, junk folder names, too deep (>4), too flat (>25 files), mixed folder, inconsistent naming.

What the model and the user fill in the manifest: per row `summary`, `proposed.dest` (base, or tenant:<name>;
unset means base), `personal_note` (true/false on candidates), `final.dest` where the user overrides;
`pii_actions` per type (keep, redact, out); `tenants` [{name, terms[]}] (empty unless the user isolates);
`final.target_path` plus `reorg` = {approved: true, signals: [...]} if the user approved a reorganization.
`approve` refuses unanswered or unapproved decisions and records the approved hash. `build` refuses if the manifest
or the source changed.

`verify` runs 17 named checks and exits 0 only if all pass: 1 source unchanged, 2 one row per file, 3 valid dest
and reason, 4 PII actions, 5 approved hash, 6 output set equals the manifest, 7 byte-identical rebuild, 8 no
left-out or duplicate content, 9 csv/md only, 10 safe paths, 11 no PII of redact/out types, 12 no tenant's terms
in base or another tenant, 13 audit note matches, 14 brainbox >= 0.22.5, 15 sync dry-run per folder matches
(pass `--dry-run-json base=<file>` and `tenant/<name>=<file>`, each from `brainbox sync <folder> --project <p>
--dry-run --json`; projectMissing is accepted), 16 output unchanged since build, 17 no embedded data URIs left in the output (build removes them, e.g. images a docx
brings along; the count per file is `embedded_images_removed`).
"""
from __future__ import annotations

import argparse
import csv
import datetime
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET

MIN_BRAINBOX = (0, 22, 5)
OUT_REASONS = ["duplicate", "junk", "media", "complex_sheet", "personal_note",
               "unsupported", "user_excluded", "no_text", "symlink"]
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
SIGNALS = ["version_clutter", "junk_folder_names", "too_deep", "too_flat", "mixed_folder", "inconsistent_naming"]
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


def tenant_names(m):
    ts = m.get("tenants")
    return [t.get("name") for t in ts if isinstance(t, dict)] if isinstance(ts, list) else []


def valid_dest(dest, names):
    return dest in ("base", "out") or (isinstance(dest, str) and dest.startswith("tenant:") and dest[7:] in names)


def dest_part(dest):
    """'base' -> 'base'; 'tenant:x' -> 'tenant/x'."""
    return "base" if dest == "base" else "tenant/" + dest[7:]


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
    """Hash of the manifest without approved_hash/out_hash and without row flags (display-only notes for the
    user, e.g. 'new file' after a rerun; they carry no decision)."""
    d = {k: v for k, v in m.items() if k not in ("approved_hash", "out_hash")}
    d["files"] = [{k: v for k, v in r.items() if k != "flags"} for r in m["files"]]
    return sha256_bytes(canon(d).encode())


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


class Link:
    def __init__(self, rel, target, problem, mtime):
        self.rel, self.target, self.problem, self.mtime = rel, target, problem, mtime


def walk_links(root):
    """Symlinks (to files or folders) under root, not followed, as sorted posix relpaths."""
    found = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns.sort()
        for n in dns + fns:
            p = os.path.join(dp, n)
            if os.path.islink(p):
                found.append(os.path.relpath(p, root).replace(os.sep, "/"))
    return sorted(found)


def link_info(p, chain, outdir):
    """(target, problem, real). problem: broken, loop, inside_out or None."""
    target = os.readlink(p)
    try:
        os.stat(p)
    except OSError as ex:
        return target, "loop" if ex.errno == errno.ELOOP else "broken", None
    real = os.path.realpath(p)
    if os.path.isdir(real) and any(real == c or c.startswith(real + os.sep) for c in chain):
        return target, "loop", real
    if outdir and (real == outdir or real.startswith(outdir + os.sep) or outdir.startswith(real + os.sep)):
        return target, "inside_out", real
    if not (os.path.isfile(real) or os.path.isdir(real)):
        return target, "broken", real
    return target, None, real


def _scan(root, prefix, follow, outdir, chain, files, links):
    """Collect files [(rel, path)] and links. A link is followed only if follow is None (hashing) or lists it."""
    for rel in walk_files(root):
        files.append((prefix + rel, os.path.join(root, rel)))
    for rel in walk_links(root):
        p, lrel = os.path.join(root, rel), prefix + rel
        target, problem, real = link_info(p, chain, outdir)
        links.append(Link(lrel, target, problem, int(os.lstat(p).st_mtime)))
        if follow is not None and lrel not in follow:
            continue
        if problem:
            if follow is None:
                continue
            raise PrepError(f"cannot follow symlink {lrel} -> {target}: {problem.replace('_', ' ')}; leave it out")
        if os.path.isdir(real):
            _scan(real, lrel + "/", follow, outdir, chain + [real], files, links)
        else:
            files.append((lrel, real))


def source_tree_hash(source, outdir=None):
    """Covers files, symlinks (by target) and the content behind every resolvable symlink."""
    files, links = [], []
    _scan(source, "", None, os.path.realpath(outdir) if outdir else None, [os.path.realpath(source)], files, links)
    lines = [(rel, f"{rel}\0{sha256_file(p)}") for rel, p in files]
    lines += [(l.rel, f"{l.rel}\0link:{l.target}") for l in links]
    return sha256_bytes("\n".join(x for _, x in sorted(lines)).encode())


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


def enumerate_source(source, scratch, follow=(), outdir=None):
    """Return (entries, links). Symlinks are never followed unless listed in follow."""
    entries, counter, files, links = [], [0], [], []
    _scan(source, "", set(follow), outdir, [os.path.realpath(source)], files, links)
    for rel, p in sorted(files):
        if rel.lower().endswith(".zip") and zipfile.is_zipfile(p):
            if _expand_zip(p, rel, scratch, 1, entries, counter):
                continue
        entries.append(Entry(rel, p, int(os.stat(p).st_mtime)))
    entries.sort(key=lambda e: e.rel)
    return entries, sorted(links, key=lambda l: l.rel)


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
    if ext in ("docx", "xlsx", "xlsm"):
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


# ---------------------------------------------------------------- embedded data URIs

_IMG_MD = re.compile(r"!\[[^\]]*\]\(\s*<?data:[^)]*\)")
_IMG_TAG = re.compile(r"(?i)<img\b[^>]*\bsrc\s*=\s*[\"']?data:[^>]*>")
_DATA_B64 = re.compile(r"(?i)data:([\w.+-]+/[\w.+-]+)(?:;[\w=.+-]+)*;base64,[A-Za-z0-9+/=_-]{16,}")
DATA_URI_LEFT = re.compile(r"(?i)data:[a-z]+/[a-z0-9.+-]+[;,]")


def strip_embedded(text):
    """Replace data-URI images (markdown, <img>) and any other base64 data URI. Returns (text, count)."""
    n = 0

    def sub(rx, repl, t):
        nonlocal n
        t, k = rx.subn(repl, t)
        n += k
        return t
    text = sub(_IMG_MD, "[image]", text)
    text = sub(_IMG_TAG, "[image]", text)
    return sub(_DATA_B64, lambda mo: "[image]" if mo.group(1).lower().startswith("image/") else "[embedded data]", text), n


# ---------------------------------------------------------------- PII

_CARD_WORDS = re.compile(r"(?i)\b(card|visa|master ?card|amex|american express|discover|credit|debit|cc|ccn|cvv|pan)\b")


def _card_context(text, start):
    """A card number needs a card word just before it on the line, or a card-like column header."""
    ls = text.rfind("\n", 0, start) + 1
    if _CARD_WORDS.search(text[max(ls, start - 40):start]):
        return True
    first = text[:text.find("\n")] if "\n" in text else text
    if ls == 0 or "," not in first:
        return False
    col = text[ls:start].count(",")
    try:
        header = next(csv.reader([first]))
    except (csv.Error, StopIteration):
        return False
    return col < len(header) and bool(_CARD_WORDS.search(header[col]))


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
    ("card", re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"), "card"),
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
            if check == "card":
                digits = re.sub(r"\D", "", mo.group(0))
                if not (13 <= len(digits) <= 19 and _luhn(digits) and _card_context(text, s)):
                    continue
            elif check and not check(mo.group(0)):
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
        if "xl/vbaProject.bin" in names:
            reasons.append("macros")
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
    return f.get("dest") or p.get("dest") or "base"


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
    kept = [r for r in rows if (eff_dest(r) if use_final else (r["proposed"].get("dest") or "base")) != "out"]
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
        mf = sorted(d or "." for d, s in mixed.items() if len(s) > 1)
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
    """Built from the manifest only. It sits in base/, which every tenant shares, so it never names
    tenant files and withholds any path that contains a tenant term."""
    rows = sorted(m["files"], key=lambda r: r["path"])
    terms = [t.lower() for tn in (m.get("tenants") or []) for t in tn.get("terms", []) if t.strip()]

    def shown(path):
        return "`" + path + "`" if not any(t in path.lower() for t in terms) else "(path withheld: it names a tenant)"

    base = [r for r in rows if r["final"]["dest"] == "base"]
    tenant = [r for r in rows if r["final"]["dest"].startswith("tenant:")]
    out = [r for r in rows if r["final"]["dest"] == "out"]
    names = [t["name"] for t in m.get("tenants") or []]
    lines = ["# Knowledge prep audit", "",
             f"Source files: {len(rows)}. Placed: base {len(base)}, tenants {len(tenant)}. Left out: {len(out)}.", "",
             "## Placed in base", ""]
    lines += [f"- {shown(r['path'])} -> `{'`, `'.join(row_outputs(r))}`" for r in base] or ["- none"]
    lines += ["", "## Isolated tenants", ""]
    lines += [f"- {n}: {sum(1 for r in tenant if r['final']['dest'] == 'tenant:' + n)} file(s)" for n in names] \
        or ["- none: everything is in base"]
    lines += ["", "## Left out", ""]
    lines += [f"- {shown(r['path'])}: {r['final']['reason']}"
              + (" (followed; its contents are listed separately)" if r.get("symlink_action") == "follow" else "")
              for r in out] or ["- none"]
    lines += ["", "## Flagged", ""]
    flagged = []
    for r in out:
        reason, p = r["final"]["reason"], shown(r["path"])
        if reason == "media":
            flagged.append(f"- {p}: artifact exists in the source ({_one_line(r.get('summary')) or 'not described'})")
        elif reason == "complex_sheet":
            flagged.append(f"- {p}: complex spreadsheet, not stored. Point to the source data?")
        elif reason == "no_text":
            flagged.append(f"- {p}: no text could be extracted (scanned?)")
        elif reason == "personal_note":
            flagged.append(f"- {p}: personal note, belongs in the owner's personal pages")
    lines += flagged or ["- none"]
    lines += ["", "## Personal data decisions", ""]
    acts = m.get("pii_actions") or {}
    lines += [f"- {t}: {acts[t]}" for t in sorted(acts)] or ["- none found"]
    lines += ["", "## Embedded images removed", ""]
    imgs = [f"- {shown(r['path'])}: {r['embedded_images_removed']} embedded images removed" for r in base
            if r.get("embedded_images_removed")]
    for n in names:
        mine = [r for r in tenant if r["final"]["dest"] == "tenant:" + n and r.get("embedded_images_removed")]
        if mine:
            imgs.append(f"- {n}: {sum(r['embedded_images_removed'] for r in mine)} embedded images removed "
                        f"from {len(mine)} file(s)")
    lines += imgs or ["- none"]
    changed = sum(1 for r in rows if r["final"]["dest"] != "out" and
                  r["final"].get("target_path") != r["proposed"].get("target_path"))
    lines += ["", "## Folder layout", "",
              f"- reorganized: {'yes, ' + str(changed) + ' file(s) moved or renamed' if changed else 'no, original layout kept'}", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- workspace / row building

def follow_set(m):
    return {r["path"] for r in m["files"] if r.get("symlink_action") == "follow"}


class Workspace:
    def __init__(self, source, follow=(), outdir=None):
        self.source, self.follow = os.path.abspath(source), follow
        self.outdir = os.path.realpath(outdir) if outdir else None

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="prep-")
        self.entries, self.links = enumerate_source(self.source, self.tmp, self.follow, self.outdir)
        self.by_rel = {e.rel: e for e in self.entries}
        return self

    def __exit__(self, *a):
        shutil.rmtree(self.tmp, ignore_errors=True)


def _heading_text(text):
    lines = [l.strip().lstrip("#").strip() for l in text.splitlines() if l.strip()]
    return " ".join(lines[:3])


# Every manifest field is either a decision (written by the model or user, carried over on a rerun) or derived
# (recomputed by the script). A test fails if a field is in neither list, so a new field must be classified.
ROW_DECISION = {"summary", "personal_note", "symlink_action", "proposed", "final"}   # proposed.dest; final.*
ROW_DERIVED = {"path", "sha256", "size", "ext", "mtime", "kind", "pii", "dup_of", "flags", "sheets",
               "embedded_images_removed", "link_target", "link_problem", "followed"}   # and proposed.target_path/reason
TOP_DECISION = {"pii_actions", "tenants", "reorg"}
TOP_DERIVED = {"version", "source_tree_hash", "brainbox_version", "approved_hash", "out_hash", "files"}


def carry_decisions(old, rows):
    """Rerun: for files whose sha256 is unchanged, keep every user/model decision field:
    summary, personal_note, proposed.dest, final.dest (a user override or user_excluded) and final.target_path.
    (symlink_action is carried where the link rows are built; pii_actions, tenants and reorg at manifest level.)
    Script-derived fields are recomputed, and a changed script verdict wins over a carried decision."""
    stats = {"carried": 0, "reset": 0, "new": 0, "gone": 0, "decisions_changed": 0}
    oldrows = {r["path"]: r for r in old.get("files", [])}
    oacts = old.get("pii_actions") or {}
    for r in rows:
        o = oldrows.pop(r["path"], None)
        if o is None:
            stats["new"] += 1
            r["flags"].append("new file: needs a decision")
            continue
        if o.get("sha256") != r["sha256"]:
            stats["reset"] += 1
            r["flags"].append("changed since the last inventory: needs a decision")
            continue
        stats["carried"] += 1
        np, op, of = r["proposed"], o.get("proposed") or {}, o.get("final") or {}
        r["summary"], r["personal_note"] = o.get("summary"), o.get("personal_note")
        if (op.get("dest") == "out") != (np.get("dest") == "out") or op.get("reason") != np.get("reason"):
            stats["decisions_changed"] += 1
            r["flags"].append("decision changed by rerun")
        if np["dest"] == "out":
            continue  # the script's verdict wins
        if np["dest"] is None and op.get("dest") != "out":
            np["dest"] = op.get("dest")
        pii_out = any(oacts.get(x["type"]) == "out" for x in o.get("pii", []))
        if of.get("dest") == "out":
            if of.get("reason") == "user_excluded" and not pii_out:
                r["final"].update(dest="out", reason="user_excluded")
        elif of.get("dest") and of["dest"] != (op.get("dest") or "base"):
            r["final"]["dest"] = of["dest"]
        if of.get("target_path") and of["target_path"] != op.get("target_path") and r["final"]["dest"] != "out":
            r["final"]["target_path"] = of["target_path"]
    stats["gone"] = len(oldrows)
    return stats


def _valid_target(t):
    return isinstance(t, str) and t != "" and not t.startswith("/") and "\\" not in t and ".." not in t.split("/")


def carry_reorg(old, m):
    """Keep reorg = {approved, signals} only if every carried target_path is still valid."""
    oreorg = old.get("reorg")
    if not isinstance(oreorg, dict):
        return "n/a"
    bad = [r["path"] for r in m["files"] if r["final"].get("target_path") and not _valid_target(r["final"]["target_path"])]
    if oreorg.get("approved") is True and bad:
        for r in m["files"]:
            if r["path"] in bad:
                r["final"]["target_path"] = None
        m["reorg"]["reset_reason"] = f"{len(bad)} carried target_path(s) are no longer valid, e.g. {bad[0]}"
        return "reset: " + m["reorg"]["reset_reason"]
    m["reorg"] = {k: oreorg[k] for k in oreorg if k != "reset_reason"}
    return "kept" if oreorg.get("approved") else "n/a"


def cmd_inventory(source, out):
    source, out = os.path.abspath(source), os.path.abspath(out)
    if out == source or out.startswith(source + os.sep) or source.startswith(out + os.sep):
        raise PrepError("out must be a separate folder, not inside source (or the reverse)")
    if not os.path.isdir(source):
        raise PrepError(f"source is not a folder: {source}")
    if brainbox_version() is None:
        raise PrepError("brainbox is not installed or not on PATH")
    try:
        old = load_manifest(out)
    except (PrepError, ValueError):
        old = None
    oldrows = {r["path"]: r for r in (old or {}).get("files", [])}
    with Workspace(source, follow_set(old) if old else (), out) as ws:
        rows = []
        for e in ws.entries:
            size = os.path.getsize(e.path)
            ext = e.rel.rpartition(".")[2].lower() if "." in e.rel.rpartition("/")[2] else ""
            rows.append({"path": e.rel, "sha256": sha256_file(e.path), "size": size, "ext": ext,
                         "mtime": e.mtime, "kind": None, "summary": None, "pii": [], "dup_of": None,
                         "flags": [], "personal_note": None, "embedded_images_removed": 0,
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
            if r["path"] in texts:  # embedded images would bloat the page and fake PII hits: count and drop them first
                cleaned = [strip_embedded(t) for t in texts[r["path"]]]
                texts[r["path"]] = [t for t, _ in cleaned]
                r["embedded_images_removed"] = sum(n for _, n in cleaned)
                if r["embedded_images_removed"]:
                    r["flags"].append(f"{r['embedded_images_removed']} embedded image(s), removed at build")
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
        by_path = {r["path"]: r for r in rows}
        for l in ws.links:
            o = oldrows.get(l.rel) or {}
            act = o.get("symlink_action") if o.get("link_target") == l.target else None
            if l.rel in by_path and act == "follow":   # a followed file link is its content row; it keeps the decision
                by_path[l.rel].update(link_target=l.target, symlink_action="follow", followed=True)
                by_path[l.rel]["flags"].append("via symlink")
                continue
            flags = ["symlink: follow or leave out?"] + ([f"link problem: {l.problem}"] if l.problem else [])
            rows.append({"path": l.rel, "sha256": sha256_bytes(("link:" + l.target).encode()), "size": 0, "ext": "",
                         "mtime": l.mtime, "kind": "symlink", "summary": None, "pii": [], "dup_of": None,
                         "flags": flags, "personal_note": None, "embedded_images_removed": 0, "link_target": l.target, "link_problem": l.problem,
                         "symlink_action": act, "followed": act == "follow" and not l.problem,
                         "proposed": {"dest": "out", "target_path": None, "reason": "symlink"},
                         "final": {"dest": None, "target_path": None, "reason": None}})
        if ws.links:
            rows.sort(key=lambda r: r["path"])
        stats = carry_decisions(old, rows) if old else None
        types = sorted({p["type"] for r in kept for p in r["pii"]}, key=PII_TYPES.index)
        m = {"version": 1, "source_tree_hash": source_tree_hash(source, out),
             "brainbox_version": brainbox_version(),
             "approved_hash": None, "out_hash": None,
             "pii_actions": {t: None for t in types}, "tenants": [],
             "reorg": {"approved": False, "signals": []},
             "files": rows}
        m["reorg"]["signals"] = [x["signal"] for x in reorg_signals(rows)]
        if old:
            m["pii_actions"] = {t: (old.get("pii_actions") or {}).get(t) for t in types}
            m["tenants"] = old.get("tenants") or []
            stats["reorg"] = carry_reorg(old, m)
        save_manifest(out, m)
    counts = {}
    for r in m["files"]:
        key = r["proposed"]["reason"] if r["proposed"]["dest"] == "out" else "kept"
        counts[key] = counts.get(key, 0) + 1
    return {"manifest": os.path.join(out, "manifest.json"), "files": len(m["files"]), "counts": counts,
            "pii_types_found": types, "symlinks": len(ws.links), "rerun": stats,
            "needs_model": ["summary (all rows)",
                            "proposed.dest base | tenant:<name> (unset means base; only if tenants are defined)",
                            "personal_note true|false on personal_note_candidate rows",
                            "symlink_action follow|out on every symlink row (after follow, rerun inventory)",
                            "pii_actions per type", "tenants [{name, terms[]}] (empty unless the user isolates)"],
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
    dest = f.get("dest") or p.get("dest") or "base"
    if dest != "out" and r["kind"] == "personal_note_candidate" and r.get("personal_note") is True:
        return "out"
    return dest


def _check_tenants(m, errors):
    ts = m.get("tenants")
    if not isinstance(ts, list):
        errors.append("tenants must be a list (empty if the user does not isolate anything)")
        return []
    seen = set()
    for t in ts:
        n = t.get("name") if isinstance(t, dict) else None
        if not isinstance(n, str) or not TENANT_RE.match(n) or ".." in n:
            errors.append(f"tenant name {n!r} is not a safe folder name")
        elif n.lower() in seen:
            errors.append(f"tenant name {n!r} appears twice")
        else:
            seen.add(n.lower())
        if not isinstance(t.get("terms") if isinstance(t, dict) else None, list) or \
           not all(isinstance(x, str) and x.strip() for x in t.get("terms", [])):
            errors.append(f"tenant {n!r}: terms must be a list of non-empty strings")
    return [t["name"] for t in ts if isinstance(t, dict) and isinstance(t.get("name"), str)]


def cmd_approve(out):
    m = load_manifest(out)
    errors = []
    names = _check_tenants(m, errors)
    reorg_changed = []
    for r in m["files"]:
        p = r["proposed"]
        f = r.setdefault("final", {})
        if r.get("link_target") is not None:
            act, why = r.get("symlink_action"), f"{r['path']} -> {r.get('link_target')}"
            if act not in ("follow", "out"):
                errors.append(f"{why}: symlink needs a decision, set symlink_action to follow or out")
            elif act == "follow" and r.get("link_problem"):
                errors.append(f"{why}: cannot follow a {r['link_problem'].replace('_', ' ')} link, set symlink_action to out")
            elif act == "follow" and not r.get("followed"):
                errors.append(f"{why}: run inventory again so the target is processed")
        dest = f.get("dest") or p.get("dest") or "base"
        if not valid_dest(dest, names):
            errors.append(f"{r['path']}: dest must be base, out or tenant:<a name in tenants>, got {dest!r}")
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
        if dest == "out":
            f["target_path"] = None
        else:
            f["target_path"] = f.get("target_path") or p.get("target_path")
            if f["target_path"] != p.get("target_path"):
                reorg_changed.append(f"{p.get('target_path')} -> {f['target_path']}")
    reorg = m.get("reorg") or {}
    if reorg_changed and not (reorg.get("approved") is True and isinstance(reorg.get("signals"), list)
                              and reorg["signals"] and set(reorg["signals"]) <= set(SIGNALS)):
        errors.append(f"{len(reorg_changed)} file(s) have a changed target_path (e.g. {reorg_changed[0]}) but "
                      "reorg is not approved: show the user the old -> new table, then set "
                      'reorg = {"approved": true, "signals": [<signals that fired>]}')
    acts = m.get("pii_actions") or {}
    for t in sorted(required_pii_types(m)):
        if acts.get(t) not in PII_ACTIONS:
            errors.append(f"pii_actions.{t} must be one of {PII_ACTIONS}")
    for t, a in acts.items():
        if a is not None and a not in PII_ACTIONS:
            errors.append(f"pii_actions.{t} must be one of {PII_ACTIONS}")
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
            "tenants": {n: sum(r["final"]["dest"] == "tenant:" + n for r in kept) for n in names},
            "left_out": len(m["files"]) - len(kept),
            "reorg_signals": reorg_signals(m["files"], use_final=True)}


# ---------------------------------------------------------------- build

def build_outputs(ws, m):
    """Pure function of (source, manifest): {'base/x.md': bytes, 'tenant/<name>/y.csv': bytes, 'base/audit.md': bytes}."""
    acts = m.get("pii_actions") or {}
    red = {t for t, a in acts.items() if a == "redact"}
    kept = [r for r in m["files"] if r["final"]["dest"] != "out"]
    missing = [r["path"] for r in m["files"] if r["kind"] != "symlink" and r["path"] not in ws.by_rel]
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
            text, _ = strip_embedded(text)
            files[f"{dest_part(r['final']['dest'])}/{rel}"] = redact(text, red).encode("utf-8")
    files["base/audit.md"] = generate_audit(m).encode("utf-8")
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
    if source_tree_hash(source, out) != m["source_tree_hash"]:
        raise PrepError("source changed since inventory; run inventory again")
    if not _resolved(m):
        raise PrepError("manifest has unresolved rows; run approve")
    if not isinstance(m.get("tenants"), list):
        raise PrepError("manifest has no tenants list; run inventory again")
    with Workspace(source, follow_set(m), out) as ws:
        files = build_outputs(ws, m)
    for part in ("base", "tenant"):
        shutil.rmtree(os.path.join(out, part), ignore_errors=True)
    os.makedirs(os.path.join(out, "base"), exist_ok=True)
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


_PART_RE = re.compile(r" \(part \d+ of \d+\)(?=\.md$)")


def page_source(key, prefixes):
    """Map a sync page key (URL-encoded, folder-prefixed, csv as <name>.csv.md, big files in parts) to the source file."""
    k = urllib.parse.unquote(key)
    for pre in prefixes:
        if pre and k.startswith(pre.strip("/") + "/"):
            k = k[len(pre.strip("/")) + 1:]
            break
    else:
        return None
    k = _PART_RE.sub("", k)
    return k[:-3] if re.search(r"\.(csv|tsv)\.md$", k) else k


def check_dry_run(folder, path, want, files):
    """Compare one `brainbox sync <folder> --dry-run --json` result with the files built for that folder."""
    problems, note = [], ""
    if os.path.getmtime(path) < max(os.path.getmtime(p) for p in files):
        problems.append("dry-run JSON is older than the build; run it again")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    prefixes = [data.get("namespace"), folder.rsplit("/", 1)[-1]]

    def sources(entries):
        got = set()
        for e in entries or []:
            key = e if isinstance(e, str) else e.get("sourceKey") or e.get("name") or e.get("path") or ""
            src = page_source(key, prefixes)
            if src is None:
                problems.append(f"unexpected key {key!r} (not under the synced folder)")
            else:
                got.add(src)
        return got
    if not isinstance(data.get("added"), list):
        return ["no `added` list"], ""
    synced = sources(data["added"]) | sources(data.get("changed")) | sources(data.get("unchanged"))
    for name in ("skippedByServer", "skippedByTransform"):
        v = data.get(name)
        if isinstance(v, list):
            hit = sorted(sources(v) & want)
            if hit:
                problems.append(f"{name} skipped our files: {hit[:3]}")
        elif isinstance(v, int) and v > 0:
            problems.append(f"{name} is {v}: pages were skipped")
    miss, extra = sorted(want - synced), sorted(synced - want)
    if miss: problems.append(f"built but not in the sync list: {miss[:3]}")
    if extra: problems.append(f"in the sync list but not built: {extra[:3]}")
    if data.get("projectMissing"):
        note = "projectMissing (expected before the project exists)"
    return problems, note


def verify(source, out, dry_runs=None):
    source, out = os.path.abspath(source), os.path.abspath(out)
    m = load_manifest(out)
    rows = m["files"]
    outfiles = _out_files(out)
    results = []
    tnames = tenant_names(m)

    def check(n, name, fn):
        try:
            status, detail = fn()
        except Exception as ex:  # a crashed check is a failed check
            status, detail = "fail", f"{type(ex).__name__}: {ex}"
        results.append({"id": n, "name": name, "status": status, "detail": detail})

    P = "pass"

    with Workspace(source, follow_set(m), out) as ws:
        # 1
        def c1():
            now = source_tree_hash(source, out)
            return (P, "") if now == m.get("source_tree_hash") else ("fail", "source tree hash differs from the manifest")
        check(1, "source_tree_unchanged", c1)

        # 2
        def c2():
            src = {e.rel for e in ws.entries} | {l.rel for l in ws.links}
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
                if not valid_dest(f.get("dest"), tnames):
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
            if f.get("dest") not in (None, "out") and valid_dest(f["dest"], tnames):
                for o in row_outputs(r):
                    expected[f"{dest_part(f['dest'])}/{o}"] = r
        expected["base/audit.md"] = None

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
        bad += [r["path"] for r in rows if (r.get("final") or {}).get("dest") not in (None, "out")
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
            elif part == "tenant" and rel.split("/", 1)[0] not in tnames:
                bad.append(f"{k} is not inside a tenant listed in the manifest")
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
        tenants = m.get("tenants")
        if not isinstance(tenants, list):
            return "fail", "tenants is not a list"
        bad = []
        for k, p in outfiles.items():
            if k == "base/audit.md" or not os.path.isfile(p):
                continue  # the audit note withholds paths that name a tenant (see check 13)
            low = _read(p).decode("utf-8", "replace").lower()
            owner = k.split("/")[1] if k.startswith("tenant/") else None
            for t in tenants:
                if t.get("name") == owner:
                    continue
                bad += [f"{k}: term of {t.get('name')}" for x in t.get("terms", []) if x.strip() and x.strip().lower() in low]
        return ("fail", f"tenant terms outside their tenant: {bad[:5]}") if bad else (P, f"{len(tenants)} tenants checked")
    check(12, "no_tenant_terms_in_base_or_other_tenants", c12)

    # 13
    def c13():
        p = os.path.join(out, "base", "audit.md")
        if not os.path.isfile(p):
            return "fail", "base/audit.md missing"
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
        if not dry_runs:
            return "skip", "no --dry-run-json given"
        folders = {"base"} | {"tenant/" + n for n in tnames
                              if any(k.startswith(f"tenant/{n}/") for k in expected)}
        given = {}
        for folder, path in dry_runs.items():
            fr = os.path.relpath(folder, out) if os.path.isabs(folder) else folder
            given[re.sub(r"^\./", "", fr.replace(os.sep, "/").strip("/"))] = path
        bad, notes = [], []
        for f in sorted(set(given) - folders):
            bad.append(f"dry-run given for {f}, which is not a folder to sync")
        for f in sorted(folders - set(given)):
            bad.append(f"no dry-run JSON for {f}")
        for f in sorted(folders & set(given)):
            want = {k[len(f) + 1:] for k in outfiles if k.startswith(f + "/")}
            problems, note = check_dry_run(f, given[f], want, [outfiles[k] for k in outfiles if k.startswith(f + "/")])
            bad += [f"{f}: {x}" for x in problems]
            notes += [f"{f}: {note}"] if note else []
        if bad:
            return "fail", "; ".join(bad[:6])
        return P, "; ".join(notes) or f"{len(folders)} folder(s)"
    check(15, "dry_run_pages_match_each_synced_folder", c15)

    # 16
    def c16():
        if not m.get("out_hash"):
            return "fail", "no out_hash recorded; build has not run"
        return (P, "") if out_tree_hash(out) == m["out_hash"] else ("fail", "out/ changed since build")
    check(16, "out_hash_matches_build", c16)

    # 17 (appended; ids 1-16 stay stable)
    def c17():
        bad = [k for k, p in outfiles.items() if os.path.isfile(p) and DATA_URI_LEFT.search(_read(p).decode("utf-8", "replace"))]
        return ("fail", f"embedded data URIs left in: {bad[:5]}") if bad else (P, "")
    check(17, "no_embedded_data_uris_in_output", c17)

    results.sort(key=lambda r: r["id"])
    return {"ok": all(r["status"] != "fail" for r in results), "checks": results}


# ---------------------------------------------------------------- cli

def _parse_dry(items):
    res = {}
    for it in items:
        if "=" not in it:
            raise PrepError("--dry-run-json needs FOLDER=FILE, e.g. base=dry-base.json")
        k, v = it.split("=", 1)
        res[k] = v
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="prep.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, args in (("inventory", ("source", "out")), ("signals", ("out",)), ("approve", ("out",)),
                       ("build", ("source", "out")), ("verify", ("source", "out"))):
        p = sub.add_parser(name)
        for a in args:
            p.add_argument(a)
        if name == "verify":
            p.add_argument("--dry-run-json", action="append", metavar="FOLDER=FILE", default=[],
                           help="one per synced folder: base or tenant/<name> (relative to <out>), then the saved "
                                "`brainbox sync <folder> --dry-run --json` output")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "inventory": res = cmd_inventory(a.source, a.out)
        elif a.cmd == "signals": res = cmd_signals(a.out)
        elif a.cmd == "approve": res = cmd_approve(a.out)
        elif a.cmd == "build": res = cmd_build(a.source, a.out)
        else: res = verify(a.source, a.out, _parse_dry(a.dry_run_json))
    except PrepError as ex:
        print(json.dumps({"error": str(ex)}, indent=2), file=sys.stdout)
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if a.cmd != "verify" or res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
