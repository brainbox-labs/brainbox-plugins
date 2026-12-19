"""Golden test for brain-knowledge-prep/scripts/prep.py.

Builds a fixture folder (all data fake, binaries generated here so none are checked in), then runs
inventory -> scripted decisions -> approve -> build -> verify with the real `brainbox collect`.
The manifest must match golden_manifest.json (ignoring mtime and brainbox-dependent fields).
Regenerate the golden file with UPDATE_GOLDEN=1.

Two scenarios: no isolation (everything base) and two isolated tenants.

Run: python3 -m unittest discover -s tests/brain-knowledge-prep -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PREP = os.path.join(HERE, "..", "..", "plugins", "brain", "skills", "brain-knowledge-prep", "scripts", "prep.py")
GOLDEN = os.path.join(HERE, "golden_manifest.json")
GOLDEN_ISO = os.path.join(HERE, "golden_isolated.json")
MTIME = 1700000000


def have_brainbox():
    try:
        return subprocess.run(["brainbox", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


# ---------------------------------------------------------------- fixture builders

def zip_bytes(parts):
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in parts:
            zi = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, content)
    return buf.getvalue()


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
PK = "http://schemas.openxmlformats.org/package/2006/relationships"


def docx(paragraphs):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    return zip_bytes([
        ("[Content_Types].xml", f'<?xml version="1.0"?><Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'),
        ("_rels/.rels", f'<?xml version="1.0"?><Relationships xmlns="{PK}"><Relationship Id="rId1" Type="{R}/officeDocument" Target="word/document.xml"/></Relationships>'),
        ("word/document.xml", f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'),
    ])


def xlsx(sheets, chart=False, macros=False):
    """sheets: [(name, [[cell, ...], ...])]; cells are str or number."""
    parts = []
    ids = "".join(f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, (n, _) in enumerate(sheets))
    rels = "".join(f'<Relationship Id="rId{i + 1}" Type="{R}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(sheets)))
    parts.append(("[Content_Types].xml", f'<?xml version="1.0"?><Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/></Types>'))
    parts.append(("_rels/.rels", f'<?xml version="1.0"?><Relationships xmlns="{PK}"><Relationship Id="rId1" Type="{R}/officeDocument" Target="xl/workbook.xml"/></Relationships>'))
    parts.append(("xl/workbook.xml", f'<?xml version="1.0"?><workbook xmlns="{S}" xmlns:r="{R}"><sheets>{ids}</sheets></workbook>'))
    parts.append(("xl/_rels/workbook.xml.rels", f'<?xml version="1.0"?><Relationships xmlns="{PK}">{rels}</Relationships>'))
    for i, (_, rows) in enumerate(sheets):
        xml_rows = ""
        for ri, row in enumerate(rows, 1):
            cells = ""
            for ci, v in enumerate(row):
                ref = f"{chr(65 + ci)}{ri}"
                if isinstance(v, str) and v.startswith("="):
                    cells += f'<c r="{ref}"><f>{v[1:]}</f><v>0</v></c>'
                elif isinstance(v, str):
                    cells += f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'
                else:
                    cells += f'<c r="{ref}"><v>{v}</v></c>'
            xml_rows += f'<row r="{ri}">{cells}</row>'
        parts.append((f"xl/worksheets/sheet{i + 1}.xml", f'<?xml version="1.0"?><worksheet xmlns="{S}"><sheetData>{xml_rows}</sheetData></worksheet>'))
    if chart:
        parts.append(("xl/charts/chart1.xml", f'<?xml version="1.0"?><c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"/>'))
    if macros:
        parts.append(("xl/vbaProject.bin", b"macro bytes"))
    return zip_bytes(parts)


def tiny_png(shade):
    import struct
    import zlib
    raw = b"".join(b"\x00" + bytes([shade, 0, 0]) * 4 for _ in range(4))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def docx_with_images(paragraph):
    """A docx with two inline pictures; `brainbox collect` turns them into data: URI images."""
    def draw(i, rid):
        return (f'<w:p><w:r><w:drawing><wp:inline><wp:extent cx="95250" cy="95250"/><wp:docPr id="{i}" name="Picture {i}" descr="figure {i}"/>'
                '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:blipFill><a:blip r:embed="{rid}"/></pic:blipFill></pic:pic>'
                '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')
    body = f"<w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p>" + draw(1, "rId5") + "<w:p><w:r><w:t>Second figure follows.</w:t></w:r></w:p>" + draw(2, "rId6")
    return zip_bytes([
        ("[Content_Types].xml", f'<?xml version="1.0"?><Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'),
        ("_rels/.rels", f'<?xml version="1.0"?><Relationships xmlns="{PK}"><Relationship Id="rId1" Type="{R}/officeDocument" Target="word/document.xml"/></Relationships>'),
        ("word/_rels/document.xml.rels", f'<?xml version="1.0"?><Relationships xmlns="{PK}"><Relationship Id="rId5" Type="{R}/image" Target="media/image1.png"/><Relationship Id="rId6" Type="{R}/image" Target="media/image2.png"/></Relationships>'),
        ("word/document.xml", f'<?xml version="1.0"?><w:document xmlns:w="{W}" xmlns:r="{R}" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><w:body>{body}</w:body></w:document>'),
        ("word/media/image1.png", tiny_png(200)), ("word/media/image2.png", tiny_png(90)),
    ])


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(range(32))
NO_TEXT_PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
               b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R/Size 4>>\n%%EOF\n")
ONBOARDING = docx(["Welcome to onboarding.", "Greet every customer within ten seconds.", "Keep the counter clean and tidy."])


def build_fixture(root):
    files = {
        "policies/refund-policy.md": "# Refund policy\n\nExamplecorp refunds within 30 days with a receipt.\n",
        "policies/refund-policy_v2.md": "# Refund policy\n\nExamplecorp refunds within 45 days with a receipt (updated).\n",
        "policies/refund-policy_final.md": "# Refund policy\n\nExamplecorp refunds within 60 days, no receipt needed for members.\n",
        "policies/Returns Policy.md": "# Returns\n\nReturned goods go back to the shelf after a quality check by staff.\n",
        "training/onboarding-basics.docx": ONBOARDING,
        "training/backup/onboarding-basics-backup.docx": ONBOARDING,
        "training/store-visit-notes.md": "# Store visit notes\n\nExamplecorp store 12 needs a new till and better signage.\n",
        "notes/~$draft.docx": b"lock",
        "tmp/scratch.tmp": b"scratch data",
        "empty.txt": b"",
        ".DS_Store": b"\x00\x00\x00\x01Bud1",
        "media/logo.png": PNG,
        "data/prices.csv": "item,price\nBagel,2.50\nCroissant,3.20\nBaguette,4.10\n",
        "data/staff-directory.csv": "name,email\nJane Sample,jane.sample@example.com\nTom Placeholder,tom.p@example.com\n",
        "data/stock.xlsx": xlsx([("Stock", [["item", "qty"], ["Bagel", 120], ["Croissant", 80]]),
                                 ("Suppliers", [["supplier", "city"], ["Mill One", "Springfield"], ["Dairy Two", "Shelbyville"]])]),
        "data/forecast.xlsx": xlsx([("Forecast", [["month", "sales"], ["Jan", 100], ["Total", "=SUM(B2:B2)"]])], chart=True),
        "data/prospects.csv": "id,city\n4111111111111111,Springfield\n4012888888881881,Shelbyville\n",
        "data/macros.xlsm": xlsx([("Sheet1", [["a", "b"], [1, 2]])], macros=True),
        "locations/riverside/roster.md": "# Riverside Branch staff roster\n\nOpening shift: Jane and Tom. Closing shift: Priya.\n",
        "locations/hilltop/leads.md": "# Hilltop Branch local leads\n\nThree schools and a gym asked for a quote this month.\n",
        "docs/field-guide.docx": docx_with_images("Field guide with two inline figures."),
        "docs/embedded.md": ("# Embedded\n\n![chart](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAQAAAAE)\n\n"
                             '<img alt="x" src="data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ==">\n\n'
                             "Inline: data:image/png;base64,iVBORw0KGgoAAAANSUhEUg== end of the page text.\n"),
        "data/thumbs.csv": "id,thumb\n1,data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAQ\n2,none\n",
        "scans/signed-contract.pdf": NO_TEXT_PDF,
        "hr/1-1 notes - Jane.md": "# 1:1 with Jane\n\nWe talked about goals and growth for next quarter.\n",
        "hr/onboarding-form.md": ("# Onboarding form (sample)\n\nName: Jane Sample\nEmail: jane.sample@example.com\n"
                                  "Phone: +1 415 555 0132\nDate of birth: 1990-04-12\nHome address: 42 Maple Street, Springfield\n"
                                  "Card on file: 4111 1111 1111 1111\nIBAN: GB82 WEST 1234 5698 7654 32\n"),
        "hr/tax-form-sample.md": "# Tax form sample\n\nEmployee national ID: 123-45-6789\nFiled for the last tax year.\n",
        "ops/regional/east/store-12/checklists/opening.md": "# Opening checklist\n\nUnlock the doors, start the ovens, count the till float.\n",
        "Misc/old-pricing.md": "# Old pricing\n\nPrices before the last review, kept for history only.\n",
        "bundle.zip": zip_bytes([
            ("faq.md", "# FAQ\n\nHow do I reset my password? Use the reset link on the sign-in page.\n"),
            ("pricing-notes.docx", docx(["Examplecorp pricing notes.", "Bundles are discounted by ten percent."])),
        ]),
    }
    for i in range(1, 27):
        files[f"flat/item-{i:02d}.md"] = f"# Item {i}\n\nShelf note number {i} for Examplecorp, written for the fixture.\n"
    for rel, content in files.items():
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())
        os.utime(p, (MTIME, MTIME))


TENANTS = [{"name": "Riverside", "terms": ["Riverside Branch"]}, {"name": "Hilltop", "terms": ["Hilltop Branch"]}]


def apply_decisions(manifest_path, isolate):
    """The scripted 'model + user' step: only manifest edits."""
    m = jload(manifest_path)
    for r in m["files"]:
        r["summary"] = "company logo" if r["path"] == "media/logo.png" else f"fixture: {r['path'].rsplit('/', 1)[-1]}"
        if r["kind"] == "personal_note_candidate":
            r["personal_note"] = r["path"].startswith("hr/1-1")
        if isolate and r["path"] == "locations/riverside/roster.md":
            r["proposed"]["dest"] = "tenant:Riverside"
        if isolate and r["path"] == "locations/hilltop/leads.md":
            r["proposed"]["dest"] = "tenant:Hilltop"
    m["pii_actions"] = {"email": "keep", "phone": "redact", "date_of_birth": "redact", "home_address": "redact",
                        "card": "redact", "iban_bank": "redact", "national_id": "out"}
    m["tenants"] = json.loads(json.dumps(TENANTS)) if isolate else []
    jdump(m, manifest_path)


def jload(path):
    with open(path) as f:
        return json.load(f)


def jdump(obj, path):
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


def run(*args):
    p = subprocess.run([sys.executable, "-I", PREP] + list(args), capture_output=True, text=True)
    try:
        data = json.loads(p.stdout)
    except ValueError:
        data = {"raw": p.stdout, "err": p.stderr}
    return p.returncode, data


def failed(report):
    return sorted(c["id"] for c in report["checks"] if c["status"] == "fail")


def detail(report, n):
    return next(c["detail"] for c in report["checks"] if c["id"] == n)


def normalized(manifest):
    m = json.loads(json.dumps(manifest))
    for k in ("approved_hash", "out_hash", "brainbox_version"):
        m.pop(k, None)
    for r in m["files"]:
        r.pop("mtime", None)
    return m


def real_dry_run(out, folder, path, skipped=None, drop=None):
    """A dry-run JSON shaped like the real `brainbox sync --dry-run --json`: sourceKey is URL-encoded and prefixed with
    the folder name, a CSV is <name>.csv.md, and prices.csv comes as three pages."""
    ns = folder.rsplit("/", 1)[-1]
    root = os.path.join(out, *folder.split("/"))
    pages = []
    for dp, _, fns in os.walk(root):
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), root).replace(os.sep, "/")
            if drop and rel == drop:
                continue
            if rel == "data/prices.csv":
                pages += [f"{rel} (part {i} of 3).md" for i in (1, 2, 3)]
            else:
                pages.append(rel + (".md" if rel.endswith((".csv", ".tsv")) else ""))
    added = [{"sourceKey": urllib.parse.quote(f"{ns}/{p}", safe=" ()"), "name": p} for p in sorted(pages)]
    data = {"org": "Example Org", "project": "example", "dryRun": True, "namespace": ns, "projectMissing": True,
            "added": added, "changed": [], "unchanged": [], "deleted": 0, "pendingDeletes": 0, "archived": 0,
            "skippedByServer": 0, "skippedByTransform": skipped or 0}
    jdump(data, path)


class Pipe:
    """One finished inventory -> decisions -> approve -> build run in its own temp folder."""

    def __init__(self, isolate):
        self.isolate = isolate
        self.tmp = tempfile.mkdtemp(prefix="prep-test-")
        self.src, self.out = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "out")
        build_fixture(self.src)
        rc, self.inv = run("inventory", self.src, self.out)
        assert rc == 0, self.inv
        apply_decisions(os.path.join(self.out, "manifest.json"), isolate)
        rc, self.appr = run("approve", self.out)
        assert rc == 0, self.appr
        rc, self.built = run("build", self.src, self.out)
        assert rc == 0, self.built
        self.folders = ["base"] + (["tenant/Riverside", "tenant/Hilltop"] if isolate else [])
        self.dry = {}
        self.write_dry()

    def write_dry(self):
        for f in self.folders:
            self.dry[f] = os.path.join(self.tmp, f.replace("/", "_") + ".json")
            real_dry_run(self.out, f, self.dry[f])

    def dry_args(self, dry=None):
        args = []
        for f, p in (dry or self.dry).items():
            args += ["--dry-run-json", f"{f}={p}"]
        return args

    def verify(self, src=None, out=None, dry=None):
        return run("verify", src or self.src, out or self.out, *self.dry_args(dry))

    def copy(self):
        d = tempfile.mkdtemp(prefix="prep-neg-")
        shutil.copytree(self.src, os.path.join(d, "src"))
        shutil.copytree(self.out, os.path.join(d, "out"))
        dry = {}
        for f, p in self.dry.items():
            dry[f] = os.path.join(d, os.path.basename(p))
            shutil.copy2(p, dry[f])
        return d, os.path.join(d, "src"), os.path.join(d, "out"), dry


@unittest.skipUnless(have_brainbox(), "brainbox CLI not installed")
class PrepGolden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.A, cls.B = Pipe(False), Pipe(True)

    @classmethod
    def tearDownClass(cls):
        for p in (cls.A, cls.B):
            shutil.rmtree(p.tmp, ignore_errors=True)

    def neg(self, pipe):
        d, src, out, dry = pipe.copy()
        self.addCleanup(shutil.rmtree, d, True)
        return d, src, out, dry

    def rows(self, pipe):
        return {r["path"]: r for r in jload(os.path.join(pipe.out, "manifest.json"))["files"]}

    def golden(self, pipe, golden_path):
        rc, rep = pipe.verify()
        self.assertEqual(rc, 0, json.dumps(rep, indent=1))
        self.assertEqual([c["id"] for c in rep["checks"]], list(range(1, 18)))
        self.assertTrue(all(c["status"] == "pass" for c in rep["checks"]), rep)
        got = normalized(jload(os.path.join(pipe.out, "manifest.json")))
        if os.environ.get("UPDATE_GOLDEN"):
            with open(golden_path, "w") as f:
                json.dump(got, f, indent=2, sort_keys=True)
                f.write("\n")
        self.assertEqual(got, jload(golden_path))

    def test_no_isolation_all_green_and_golden(self):
        self.golden(self.A, GOLDEN)
        self.assertEqual(self.A.appr["tenants"], {})
        self.assertFalse(os.path.exists(os.path.join(self.A.out, "tenant")))
        self.assertTrue(os.path.isfile(os.path.join(self.A.out, "base", "audit.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.A.out, "base", "locations", "riverside", "roster.md")))

    def test_isolation_all_green_and_golden(self):
        self.golden(self.B, GOLDEN_ISO)
        self.assertTrue(os.path.isfile(os.path.join(self.B.out, "tenant", "Riverside", "locations", "riverside", "roster.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.B.out, "tenant", "Hilltop", "locations", "hilltop", "leads.md")))
        self.assertFalse(os.path.exists(os.path.join(self.B.out, "base", "locations")))
        self.assertFalse(os.path.exists(os.path.join(self.B.out, "tenant", "audit.md")))
        with open(os.path.join(self.B.out, "base", "audit.md")) as f:
            audit = f.read()
        self.assertIn("- Riverside: 1 file(s)", audit)
        self.assertNotIn("roster", audit)                     # tenant files are counted, never named

    def test_inventory_prints_reorg_signals(self):
        sig = {s["signal"] for s in self.A.inv["reorg_signals"]}
        self.assertEqual(sig, {"version_clutter", "junk_folder_names", "too_deep", "too_flat", "inconsistent_naming"})
        rc, later = run("signals", self.A.out)          # after approve: same signals, evaluated on final destinations
        self.assertEqual({s["signal"] for s in later["reorg_signals"]}, sig)
        self.assertNotIn("mixed_folder", {s["signal"] for s in later["reorg_signals"]})

    def test_expected_decisions(self):
        rows = self.rows(self.A)
        reason = lambda p: (rows[p]["final"]["dest"], rows[p]["final"]["reason"])
        self.assertEqual(rows["training/backup/onboarding-basics-backup.docx"]["dup_of"], "training/onboarding-basics.docx")
        for p, why in [(".DS_Store", "junk"), ("empty.txt", "junk"), ("media/logo.png", "media"),
                       ("data/forecast.xlsx", "complex_sheet"), ("data/macros.xlsm", "complex_sheet"),
                       ("scans/signed-contract.pdf", "no_text"), ("hr/1-1 notes - Jane.md", "personal_note"),
                       ("hr/tax-form-sample.md", "user_excluded"), ("training/backup/onboarding-basics-backup.docx", "duplicate")]:
            self.assertEqual(reason(p), ("out", why), p)
        self.assertEqual(rows["data/prospects.csv"]["pii"], [])   # Luhn-valid ids without a card word are not cards
        self.assertEqual(rows["data/stock.xlsx"]["sheets"], ["Stock", "Suppliers"])
        self.assertEqual(rows["training/onboarding-basics.docx"]["final"]["dest"], "base")  # unset means base
        out = self.A.out
        self.assertTrue(os.path.isfile(os.path.join(out, "base", "data", "stock__Suppliers.csv")))
        with open(os.path.join(out, "base", "hr", "onboarding-form.md")) as f:
            form = f.read()
        self.assertIn("jane.sample@example.com", form)       # email: keep
        for gone in ("415 555", "1990-04-12", "Maple Street", "4111", "GB82"):
            self.assertNotIn(gone, form)
        self.assertIn("[REDACTED:card]", form)

    def test_embedded_images_are_removed_counted_and_audited(self):
        rows = self.rows(self.A)
        self.assertEqual([rows[p]["embedded_images_removed"] for p in
                          ("docs/field-guide.docx", "docs/embedded.md", "data/thumbs.csv", "docs/../data/prices.csv".replace("docs/../", ""))],
                         [2, 3, 1, 0])
        self.assertTrue(any("2 embedded image" in f for f in rows["docs/field-guide.docx"]["flags"]))
        guide = os.path.join(self.A.out, "base", "docs", "field-guide.md")
        with open(guide) as f:
            text = f.read()
        self.assertEqual(text.count("[image]"), 2)
        self.assertLess(len(text), 200)
        with open(os.path.join(self.A.out, "base", "docs", "embedded.md")) as f:
            self.assertEqual(f.read().count("[image]"), 3)
        with open(os.path.join(self.A.out, "base", "data", "thumbs.csv")) as f:
            self.assertEqual(f.read(), "id,thumb\n1,[image]\n2,none\n")
        with open(os.path.join(self.A.out, "base", "audit.md")) as f:
            audit = f.read()
        self.assertIn("`docs/field-guide.docx`: 2 embedded images removed", audit)
        self.assertIn("`docs/embedded.md`: 3 embedded images removed", audit)
        _, rep = self.A.verify()
        self.assertEqual(rep["checks"][-1]["status"], "pass")

    def test_neg_leftover_data_uri_fails_17(self):
        _, src, out, dry = self.neg(self.A)
        with open(os.path.join(out, "base", "docs", "embedded.md"), "a") as f:
            f.write("![late](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAQ)\n")
        rc, rep = self.A.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(17, failed(rep))
        self.assertIn("embedded.md", detail(rep, 17))

    def test_dry_run_mapping_handles_real_shape(self):
        data = jload(self.B.dry["base"])
        self.assertTrue(any("%2F" in a["sourceKey"] for a in data["added"]))
        self.assertTrue(any(".csv.md" in a["name"] for a in data["added"]))
        self.assertTrue(any("(part 2 of 3)" in a["name"] for a in data["added"]))
        rc, rep = self.B.verify()
        self.assertEqual(rc, 0)
        self.assertIn("projectMissing", detail(rep, 15))

    # ---- negative tests: each must fail the named check

    def test_neg_extra_file_in_out_fails_6(self):
        _, src, out, dry = self.neg(self.A)
        with open(os.path.join(out, "base", "stray.md"), "w") as f:
            f.write("not in the manifest\n")
        rc, rep = self.A.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(6, failed(rep))

    def test_neg_manifest_edited_after_approve_fails_5(self):
        _, src, out, dry = self.neg(self.A)
        p = os.path.join(out, "manifest.json")
        m = jload(p)
        m["files"][0]["summary"] = "edited after approval"
        jdump(m, p)
        rc, rep = self.A.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(5, failed(rep))
        rc, res = run("build", src, out)
        self.assertEqual(rc, 2)
        self.assertIn("changed after approval", res["error"])

    def test_neg_modified_source_fails_1(self):
        _, src, out, dry = self.neg(self.A)
        with open(os.path.join(src, "data", "prices.csv"), "a") as f:
            f.write("Muffin,2.00\n")
        rc, rep = self.A.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(1, failed(rep))
        rc, res = run("build", src, out)
        self.assertEqual(rc, 2)
        self.assertIn("source changed", res["error"])

    def test_neg_unredacted_pii_fails_11(self):
        _, src, out, dry = self.neg(self.A)
        with open(os.path.join(out, "base", "policies", "refund-policy.md"), "a") as f:
            f.write("Call +1 415 555 0199 for help.\n")
        rc, rep = self.A.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(11, failed(rep))

    def test_neg_tenant_term_in_other_tenant_fails_12(self):
        _, src, out, dry = self.neg(self.B)
        with open(os.path.join(out, "tenant", "Hilltop", "locations", "hilltop", "leads.md"), "a") as f:
            f.write("Referred by the Riverside Branch.\n")
        rc, rep = self.B.verify(src, out, dry)
        self.assertEqual(rc, 1)
        self.assertIn(12, failed(rep))
        self.assertIn("Riverside", detail(rep, 12))

    def test_neg_tenant_term_in_base_fails_12(self):
        _, src, out, dry = self.neg(self.B)
        with open(os.path.join(out, "base", "policies", "refund-policy.md"), "a") as f:
            f.write("Ask the Hilltop Branch.\n")
        rc, rep = self.B.verify(src, out, dry)
        self.assertIn(12, failed(rep))

    def test_own_term_in_own_tenant_is_fine(self):
        rc, rep = self.B.verify()
        self.assertEqual(detail(rep, 12), "2 tenants checked")

    def test_neg_missing_page_fails_15(self):
        _, src, out, dry = self.neg(self.B)
        real_dry_run(out, "base", dry["base"], drop="policies/refund-policy.md")
        rc, rep = self.B.verify(src, out, dry)
        self.assertEqual(failed(rep), [15])
        self.assertIn("refund-policy.md", detail(rep, 15))

    def test_neg_missing_dry_run_for_a_folder_fails_15(self):
        _, src, out, dry = self.neg(self.B)
        dry.pop("tenant/Hilltop")
        rc, rep = self.B.verify(src, out, dry)
        self.assertEqual(failed(rep), [15])
        self.assertIn("no dry-run JSON for tenant/Hilltop", detail(rep, 15))

    def test_neg_skipped_pages_fail_15(self):
        _, src, out, dry = self.neg(self.B)
        data = jload(dry["base"])
        data["skippedByTransform"] = [data["added"][0]]
        data["added"] = data["added"][1:]
        jdump(data, dry["base"])
        rc, rep = self.B.verify(src, out, dry)
        self.assertEqual(failed(rep), [15])
        self.assertIn("skippedByTransform", detail(rep, 15))

    def test_neg_stale_dry_run_fails_15(self):
        _, src, out, dry = self.neg(self.B)
        os.utime(dry["base"], (1_000_000_000, 1_000_000_000))
        rc, rep = self.B.verify(src, out, dry)
        self.assertEqual(failed(rep), [15])
        self.assertIn("older than the build", detail(rep, 15))

    # ---- approve

    def fresh_inventory(self):
        d = tempfile.mkdtemp(prefix="prep-appr-")
        self.addCleanup(shutil.rmtree, d, True)
        shutil.copytree(self.A.src, os.path.join(d, "src"))
        out = os.path.join(d, "out")
        self.assertEqual(run("inventory", os.path.join(d, "src"), out)[0], 0)
        return out

    def test_approve_refuses_unresolved_decisions(self):
        rc, res = run("approve", self.fresh_inventory())
        self.assertEqual(rc, 2)
        self.assertIn("confirm personal_note", res["error"])

    def test_approve_refuses_unapproved_target_path_change(self):
        out = self.fresh_inventory()
        apply_decisions(os.path.join(out, "manifest.json"), False)
        p = os.path.join(out, "manifest.json")
        m = jload(p)
        row = next(r for r in m["files"] if r["path"] == "policies/refund-policy_v2.md")
        row["final"]["target_path"] = "policies/refund-policy.md"      # also collides, but approve stops first
        jdump(m, p)
        rc, res = run("approve", out)
        self.assertEqual(rc, 2)
        self.assertIn("reorg is not approved", res["error"])
        m["files"][next(i for i, r in enumerate(m["files"]) if r["path"] == row["path"])]["final"]["target_path"] = "policies/refund-v2.md"
        m["reorg"] = {"approved": True, "signals": ["version_clutter"]}
        jdump(m, p)
        rc, res = run("approve", out)
        self.assertEqual(rc, 0, res)
        self.assertIn("reorganized: yes, 1 file(s)", generate_audit_for(out))

    def test_approve_refuses_unknown_tenant(self):
        out = self.fresh_inventory()
        apply_decisions(os.path.join(out, "manifest.json"), False)
        p = os.path.join(out, "manifest.json")
        m = jload(p)
        next(r for r in m["files"] if r["path"] == "flat/item-01.md")["proposed"]["dest"] = "tenant:Nowhere"
        jdump(m, p)
        rc, res = run("approve", out)
        self.assertEqual(rc, 2)
        self.assertIn("tenant:Nowhere", res["error"])


@unittest.skipUnless(have_brainbox() and hasattr(os, "symlink"), "needs brainbox and symlinks")
class Symlinks(unittest.TestCase):
    """Symlinks are never skipped silently: each is a row that needs a decision."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="prep-link-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src, self.out, ext = (os.path.join(self.tmp, n) for n in ("src", "out", "ext"))
        for rel, text in {"src/plain.md": "# Plain\n\nA regular file next to the links, long enough to keep.\n",
                          "ext/linked-doc.md": "# Linked doc\n\nThis file lives outside the source and is linked in.\n",
                          "ext/folder/a.md": "# Folder note A\n\nFirst note inside a linked folder, long enough.\n",
                          "ext/folder/b.md": "# Folder note B\n\nSecond note inside a linked folder, long enough.\n"}.items():
            fp = os.path.join(self.tmp, *rel.split("/"))
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w") as f:
                f.write(text)
        with open(os.path.join(ext, "bundle.zip"), "wb") as f:
            f.write(zip_bytes([("inner.md", "# Inner\n\nA document inside a zip that is reached through a symlink.\n")]))
        os.makedirs(self.out)
        for name, target in {"file-link.md": "../ext/linked-doc.md", "folder-link": "../ext/folder",
                             "zip-link.zip": "../ext/bundle.zip", "broken.md": "../ext/missing.md",
                             "loop-a": "loop-b", "loop-b": "loop-a", "up-link": ".", "out-link": "../out"}.items():
            os.symlink(target, os.path.join(self.src, name))

    def inventory(self):
        rc, res = run("inventory", self.src, self.out)
        self.assertEqual(rc, 0, res)
        return res

    def edit(self, **actions):
        p = os.path.join(self.out, "manifest.json")
        m = jload(p)
        for r in m["files"]:
            if r["path"] in actions:
                r["symlink_action"] = actions[r["path"]]
            if r["kind"] == "symlink" and r["path"] not in actions and r.get("symlink_action") is None:
                r["symlink_action"] = "out"
        jdump(m, p)

    def test_every_link_is_a_row_and_undecided_links_block_approve(self):
        res = self.inventory()
        self.assertEqual(res["symlinks"], 8)
        rows = {r["path"]: r for r in jload(os.path.join(self.out, "manifest.json"))["files"]}
        self.assertEqual(rows["zip-link.zip"]["kind"], "symlink")
        self.assertEqual(rows["zip-link.zip"]["link_target"], "../ext/bundle.zip")
        self.assertEqual(rows["zip-link.zip"]["proposed"], {"dest": "out", "target_path": None, "reason": "symlink"})
        self.assertEqual({p: rows[p]["link_problem"] for p in ("broken.md", "loop-a", "up-link", "out-link", "file-link.md")},
                         {"broken.md": "broken", "loop-a": "loop", "up-link": "loop", "out-link": "inside_out", "file-link.md": None})
        self.assertNotIn("zip-link.zip/inner.md", rows)               # never followed silently
        rc, err = run("approve", self.out)
        self.assertEqual(rc, 2)
        self.assertIn("folder-link -> ../ext/folder: symlink needs a decision", err["error"])

    def test_follow_refused_for_broken_loop_and_inside_out(self):
        self.inventory()
        self.edit(**{"broken.md": "follow", "loop-a": "follow", "up-link": "follow", "out-link": "follow"})
        rc, err = run("approve", self.out)
        self.assertEqual(rc, 2)
        for msg in ("broken link", "loop link", "inside out link"):
            self.assertIn(msg, err["error"])
        rc, err = run("inventory", self.src, self.out)                 # the rerun refuses too, with the reason
        self.assertEqual(rc, 2)
        self.assertIn("cannot follow symlink", err["error"])

    def test_follow_requires_a_rerun_of_inventory(self):
        self.inventory()
        self.edit(**{"file-link.md": "follow"})
        rc, err = run("approve", self.out)
        self.assertEqual(rc, 2)
        self.assertIn("run inventory again", err["error"])

    def test_leave_out_run_is_green_and_builds_only_real_files(self):
        self.inventory()
        self.edit()
        rc, res = run("approve", self.out)
        self.assertEqual(rc, 0, res)
        self.assertEqual(run("build", self.src, self.out)[0], 0)
        rows = {r["path"]: r for r in jload(os.path.join(self.out, "manifest.json"))["files"]}
        self.assertTrue(all(rows[p]["final"] == {"dest": "out", "target_path": None, "reason": "symlink"}
                            for p in rows if rows[p]["kind"] == "symlink"))
        with open(os.path.join(self.out, "base", "audit.md")) as f:
            self.assertIn("`zip-link.zip`: symlink", f.read())
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "base"))), ["audit.md", "plain.md"])
        rc, rep = run("verify", self.src, self.out)
        self.assertEqual(failed(rep), [])
        self.assertEqual(rc, 0)

    def test_follow_run_builds_the_targets_files(self):
        self.inventory()
        self.edit(**{"file-link.md": "follow", "folder-link": "follow", "zip-link.zip": "follow"})
        rc, res = run("inventory", self.src, self.out)                 # rerun: the decisions are carried over
        self.assertEqual(rc, 0, res)
        rows = {r["path"]: r for r in jload(os.path.join(self.out, "manifest.json"))["files"]}
        for p in ("file-link.md", "folder-link/a.md", "folder-link/b.md", "zip-link.zip/inner.md"):
            self.assertIn(p, rows)
        self.assertTrue(rows["folder-link"]["followed"])
        self.assertEqual(run("approve", self.out)[0], 0)
        self.assertEqual(run("build", self.src, self.out)[0], 0)
        got = sorted(os.path.relpath(os.path.join(d, f), os.path.join(self.out, "base"))
                     for d, _, fs in os.walk(os.path.join(self.out, "base")) for f in fs)
        self.assertEqual(got, ["audit.md", "file-link.md", "folder-link/a.md", "folder-link/b.md", "plain.md",
                               "zip-link/inner.md"])
        rc, rep = run("verify", self.src, self.out)
        self.assertEqual((rc, failed(rep)), (0, []))
        with open(os.path.join(self.tmp, "ext", "folder", "a.md"), "a") as f:   # content behind a link is covered by check 1
            f.write("changed\n")
        rc, rep = run("verify", self.src, self.out)
        self.assertIn(1, failed(rep))

    def test_check_2_counts_a_new_link(self):
        self.inventory()
        self.edit()
        run("approve", self.out)
        run("build", self.src, self.out)
        os.symlink("../ext/linked-doc.md", os.path.join(self.src, "late-link.md"))
        rc, rep = run("verify", self.src, self.out)
        self.assertIn(2, failed(rep))
        self.assertIn("late-link.md", detail(rep, 2))


@unittest.skipUnless(have_brainbox() and hasattr(os, "symlink"), "needs brainbox and symlinks")
class Rerun(unittest.TestCase):
    """Rerunning inventory must not drop a user or model decision for a file that did not change."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="prep-rerun-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src, self.out = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "out")
        build_fixture(self.src)
        os.makedirs(os.path.join(self.tmp, "ext"))
        with open(os.path.join(self.tmp, "ext", "linked.md"), "w") as f:
            f.write("# Linked\n\nA file that lives outside the source and is reached through a link.\n")
        os.symlink("../ext", os.path.join(self.src, "ext-link"))
        self.mp = os.path.join(self.out, "manifest.json")
        self.assertEqual(run("inventory", self.src, self.out)[0], 0)

    def row(self, m, path):
        return next(r for r in m["files"] if r["path"] == path)

    def decide(self):
        """Use every decision field, approve, and return the approved manifest."""
        m = jload(self.mp)
        self.row(m, "ext-link")["symlink_action"] = "follow"
        jdump(m, self.mp)
        self.assertEqual(run("inventory", self.src, self.out)[0], 0)
        apply_decisions(self.mp, True)                       # summary, personal_note, proposed.dest, pii_actions, tenants
        m = jload(self.mp)
        self.row(m, "flat/item-02.md")["final"]["dest"] = "out"                    # user_excluded
        self.row(m, "flat/item-03.md")["final"]["dest"] = "tenant:Hilltop"         # override
        self.row(m, "flat/item-04.md")["final"]["target_path"] = "flat/renamed-04.md"   # reorg move
        m["reorg"] = {"approved": True, "signals": ["too_flat"]}
        jdump(m, self.mp)
        rc, res = run("approve", self.out)
        self.assertEqual(rc, 0, res)
        return jload(self.mp)

    @staticmethod
    def decisions(m):
        rows = {r["path"]: (r["summary"], r["personal_note"], r.get("symlink_action"), r["proposed"]["dest"],
                            r["final"]["dest"], r["final"]["reason"], r["final"]["target_path"]) for r in m["files"]}
        return rows, m["pii_actions"], m["tenants"], m["reorg"]

    def test_unchanged_rerun_keeps_every_decision_and_the_approved_hash(self):
        before = self.decide()
        h1 = before["approved_hash"]
        rc, res = run("inventory", self.src, self.out)
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["rerun"], {"carried": len(before["files"]), "reset": 0, "new": 0, "gone": 0,
                                        "decisions_changed": 0, "reorg": "kept"})
        rc, res = run("approve", self.out)
        self.assertEqual(rc, 0, res)
        after = jload(self.mp)
        self.assertEqual(self.decisions(after), self.decisions(before))
        self.assertEqual(after["approved_hash"], h1)
        self.assertEqual(self.row(after, "flat/item-02.md")["final"]["reason"], "user_excluded")
        self.assertEqual(self.row(after, "flat/item-04.md")["final"]["target_path"], "flat/renamed-04.md")

    def test_edited_file_resets_only_its_row(self):
        before = self.decide()
        with open(os.path.join(self.src, "flat", "item-05.md"), "a") as f:
            f.write("An edit after the decisions were made.\n")
        with open(os.path.join(self.src, "brand-new.md"), "w") as f:
            f.write("# New\n\nA file that did not exist at the last inventory, long enough to keep.\n")
        rc, res = run("inventory", self.src, self.out)
        self.assertEqual(rc, 0, res)
        self.assertEqual((res["rerun"]["reset"], res["rerun"]["new"], res["rerun"]["carried"]),
                         (1, 1, len(before["files"]) - 1))
        after = jload(self.mp)
        edited = self.row(after, "flat/item-05.md")
        self.assertIsNone(edited["summary"])
        self.assertEqual(edited["final"]["dest"], None)
        self.assertIn("changed since the last inventory: needs a decision", edited["flags"])
        self.assertIn("new file: needs a decision", self.row(after, "brand-new.md")["flags"])
        b, a = self.decisions(before)[0], self.decisions(after)[0]
        same = lambda d: {k: v for k, v in d.items() if k not in ("flat/item-05.md", "brand-new.md")}
        self.assertEqual(same(b)["flat/item-02.md"], same(a)["flat/item-02.md"])
        self.assertEqual(self.row(after, "flat/item-04.md")["final"]["target_path"], "flat/renamed-04.md")

    def test_script_verdict_wins_and_is_flagged(self):
        self.decide()
        with open(os.path.join(self.src, "a.md"), "wb") as out_f, open(os.path.join(self.src, "flat", "item-03.md"), "rb") as in_f:
            out_f.write(in_f.read())                          # a shorter-path copy: item-03 becomes the duplicate
        rc, res = run("inventory", self.src, self.out)
        self.assertEqual(res["rerun"]["decisions_changed"], 1)
        row = self.row(jload(self.mp), "flat/item-03.md")
        self.assertEqual((row["proposed"]["reason"], row["final"]["dest"]), ("duplicate", None))   # override dropped
        self.assertIn("decision changed by rerun", row["flags"])

    def test_reorg_is_reset_when_a_carried_path_is_invalid(self):
        self.decide()
        m = jload(self.mp)
        self.row(m, "flat/item-04.md")["final"]["target_path"] = "../escape.md"
        jdump(m, self.mp)
        rc, res = run("inventory", self.src, self.out)
        self.assertTrue(res["rerun"]["reorg"].startswith("reset:"), res["rerun"])
        after = jload(self.mp)
        self.assertFalse(after["reorg"]["approved"])
        self.assertIn("no longer valid", after["reorg"]["reset_reason"])
        self.assertIsNone(self.row(after, "flat/item-04.md")["final"]["target_path"])

    def test_every_manifest_field_is_classified_as_decision_or_derived(self):
        sys.path.insert(0, os.path.dirname(PREP))
        import prep
        m = self.decide()
        row_keys = set().union(*(r.keys() for r in m["files"]))
        self.assertEqual(row_keys - prep.ROW_DECISION - prep.ROW_DERIVED, set(), "classify new row fields in prep.py")
        self.assertEqual(set(m) - prep.TOP_DECISION - prep.TOP_DERIVED, set(), "classify new manifest fields in prep.py")


class NamingStyle(unittest.TestCase):
    def test_single_lowercase_word_is_not_a_style(self):
        sys.path.insert(0, os.path.dirname(PREP))
        import prep
        self.assertIsNone(prep._style("northside"))
        self.assertEqual(prep._style("staff-list"), "kebab")
        rows = [{"path": p, "proposed": {"dest": None, "target_path": p}, "final": {}, "kind": "document"}
                for p in ("northside/hiring.md", "northside/sales.md", "northside/new-hires.md")]
        self.assertNotIn("inconsistent_naming", {s["signal"] for s in prep.reorg_signals(rows)})


def generate_audit_for(out):
    sys.path.insert(0, os.path.dirname(PREP))
    import prep
    return prep.generate_audit(jload(os.path.join(out, "manifest.json")))


if __name__ == "__main__":
    unittest.main()
