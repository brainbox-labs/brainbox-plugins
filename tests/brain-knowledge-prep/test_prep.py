"""Golden test for brain-knowledge-prep/scripts/prep.py.

Builds a fixture folder (all data fake, binaries generated here so none are checked in), then runs
inventory -> scripted decisions -> approve -> build -> verify with the real `brainbox collect`.
The manifest must match golden_manifest.json (ignoring mtime and brainbox-dependent fields).
Regenerate the golden file with UPDATE_GOLDEN=1.

Run: python3 -m unittest discover -s tests/brain-knowledge-prep -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PREP = os.path.join(HERE, "..", "..", "plugins", "brain", "skills", "brain-knowledge-prep", "scripts", "prep.py")
GOLDEN = os.path.join(HERE, "golden_manifest.json")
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


def xlsx(sheets, formula=False, chart=False):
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
    return zip_bytes(parts)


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


def apply_decisions(manifest_path):
    """The scripted 'model + user' step: only manifest edits."""
    with open(manifest_path) as f:
        m = json.load(f)
    for r in m["files"]:
        r["summary"] = "company logo" if r["path"] == "media/logo.png" else f"fixture: {r['path'].rsplit('/', 1)[-1]}"
        if r["path"] in ("training/onboarding-basics.docx", "bundle.zip/faq.md"):
            r["proposed"]["dest"] = "base"
        if r["kind"] == "personal_note_candidate":
            r["personal_note"] = r["path"].startswith("hr/1-1")
    m["pii_actions"] = {"email": "keep", "phone": "redact", "date_of_birth": "redact", "home_address": "redact",
                        "card": "redact", "iban_bank": "redact", "national_id": "out"}
    m["tenant_terms"] = ["Examplecorp", "examplecorp.example"]
    with open(manifest_path, "w") as f:
        json.dump(m, f, indent=2)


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


def normalized(manifest):
    m = json.loads(json.dumps(manifest))
    for k in ("approved_hash", "out_hash", "brainbox_version"):
        m.pop(k, None)
    for r in m["files"]:
        r.pop("mtime", None)
    return m


@unittest.skipUnless(have_brainbox(), "brainbox CLI not installed")
class PrepGolden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="prep-test-")
        cls.src = os.path.join(cls.tmp, "src")
        cls.out = os.path.join(cls.tmp, "out")
        build_fixture(cls.src)
        rc, cls.inv = run("inventory", cls.src, cls.out)
        assert rc == 0, cls.inv
        apply_decisions(os.path.join(cls.out, "manifest.json"))
        rc, cls.appr = run("approve", cls.out)
        assert rc == 0, cls.appr
        rc, cls.built = run("build", cls.src, cls.out)
        assert rc == 0, cls.built
        files = []
        for dp, _, fns in os.walk(os.path.join(cls.out, "tenant")):
            files += [os.path.relpath(os.path.join(dp, f), os.path.join(cls.out, "tenant")) for f in fns]
        cls.dry = os.path.join(cls.tmp, "dry.json")
        with open(cls.dry, "w") as f:
            json.dump({"added": sorted(files), "modified": [], "removed": []}, f)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def fresh(self):
        """A private copy of the finished src/out pair for a negative test."""
        d = tempfile.mkdtemp(prefix="prep-neg-")
        self.addCleanup(shutil.rmtree, d, True)
        shutil.copytree(self.src, os.path.join(d, "src"))
        shutil.copytree(self.out, os.path.join(d, "out"))
        return os.path.join(d, "src"), os.path.join(d, "out")

    def test_inventory_prints_reorg_signals(self):
        sig = {s["signal"] for s in self.inv["reorg_signals"]}
        self.assertEqual(sig, {"version_clutter", "junk_folder_names", "too_deep", "too_flat", "inconsistent_naming"})
        rc, later = run("signals", self.out)
        self.assertIn("mixed_folder", {s["signal"] for s in later["reorg_signals"]})

    def test_all_green_and_matches_golden(self):
        rc, rep = run("verify", self.src, self.out, "--dry-run-json", self.dry)
        self.assertEqual(rc, 0, json.dumps(rep, indent=1))
        self.assertTrue(rep["ok"])
        self.assertEqual([c["id"] for c in rep["checks"]], list(range(1, 17)))
        with open(os.path.join(self.out, "manifest.json")) as f:
            got = normalized(json.load(f))
        if os.environ.get("UPDATE_GOLDEN"):
            with open(GOLDEN, "w") as f:
                json.dump(got, f, indent=2, sort_keys=True)
                f.write("\n")
        with open(GOLDEN) as f:
            self.assertEqual(got, json.load(f))

    def test_expected_decisions(self):
        with open(os.path.join(self.out, "manifest.json")) as f:
            rows = {r["path"]: r for r in json.load(f)["files"]}
        reason = lambda p: (rows[p]["final"]["dest"], rows[p]["final"]["reason"])
        self.assertEqual(reason("training/backup/onboarding-basics-backup.docx"), ("out", "duplicate"))
        self.assertEqual(rows["training/backup/onboarding-basics-backup.docx"]["dup_of"], "training/onboarding-basics.docx")
        for p, why in [(".DS_Store", "junk"), ("empty.txt", "junk"), ("notes/~$draft.docx", "junk"), ("tmp/scratch.tmp", "junk"),
                       ("media/logo.png", "media"), ("data/forecast.xlsx", "complex_sheet"),
                       ("scans/signed-contract.pdf", "no_text"), ("hr/1-1 notes - Jane.md", "personal_note"),
                       ("hr/tax-form-sample.md", "user_excluded")]:
            self.assertEqual(reason(p), ("out", why), p)
        self.assertEqual(rows["data/stock.xlsx"]["sheets"], ["Stock", "Suppliers"])
        self.assertTrue(os.path.isfile(os.path.join(self.out, "tenant", "data", "stock__Suppliers.csv")))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "base", "bundle", "faq.md")))
        with open(os.path.join(self.out, "tenant", "hr", "onboarding-form.md")) as f:
            form = f.read()
        self.assertIn("jane.sample@example.com", form)       # email: keep
        for gone in ("415 555", "1990-04-12", "Maple Street", "4111", "GB82"):
            self.assertNotIn(gone, form)                       # redacted
        self.assertIn("[REDACTED:card]", form)

    # ---- negative tests: each must fail the named check

    def test_neg_extra_file_in_out_fails_6(self):
        src, out = self.fresh()
        with open(os.path.join(out, "tenant", "stray.md"), "w") as f:
            f.write("not in the manifest\n")
        rc, rep = run("verify", src, out)
        self.assertEqual(rc, 1)
        self.assertIn(6, failed(rep))

    def test_neg_manifest_edited_after_approve_fails_5(self):
        src, out = self.fresh()
        p = os.path.join(out, "manifest.json")
        m = jload(p)
        m["files"][0]["summary"] = "edited after approval"
        jdump(m, p)
        rc, rep = run("verify", src, out)
        self.assertEqual(rc, 1)
        self.assertIn(5, failed(rep))
        rc, res = run("build", src, out)                     # build refuses too
        self.assertEqual(rc, 2)
        self.assertIn("changed after approval", res["error"])

    def test_neg_modified_source_fails_1(self):
        src, out = self.fresh()
        with open(os.path.join(src, "data", "prices.csv"), "a") as f:
            f.write("Muffin,2.00\n")
        rc, rep = run("verify", src, out)
        self.assertEqual(rc, 1)
        self.assertIn(1, failed(rep))
        rc, res = run("build", src, out)
        self.assertEqual(rc, 2)
        self.assertIn("source changed", res["error"])

    def test_neg_unredacted_pii_fails_11(self):
        src, out = self.fresh()
        with open(os.path.join(out, "tenant", "policies", "refund-policy.md"), "a") as f:
            f.write("Call +1 415 555 0199 for help.\n")
        rc, rep = run("verify", src, out)
        self.assertEqual(rc, 1)
        self.assertIn(11, failed(rep))

    def test_neg_tenant_term_in_base_fails_12(self):
        src, out = self.fresh()
        with open(os.path.join(out, "base", "bundle", "faq.md"), "a") as f:
            f.write("Ask Examplecorp support.\n")
        rc, rep = run("verify", src, out)
        self.assertEqual(rc, 1)
        self.assertIn(12, failed(rep))

    def test_neg_dry_run_mismatch_fails_15(self):
        src, out = self.fresh()
        added = jload(self.dry)["added"]
        bad = os.path.join(os.path.dirname(out), "dry.json")
        jdump({"added": added[1:]}, bad)
        rc, rep = run("verify", src, out, "--dry-run-json", bad)
        self.assertEqual(rc, 1)
        self.assertEqual(failed(rep), [15])

    def test_approve_refuses_unresolved_decisions(self):
        d = tempfile.mkdtemp(prefix="prep-appr-")
        self.addCleanup(shutil.rmtree, d, True)
        shutil.copytree(self.src, os.path.join(d, "src"))
        rc, _ = run("inventory", os.path.join(d, "src"), os.path.join(d, "out"))
        self.assertEqual(rc, 0)
        rc, res = run("approve", os.path.join(d, "out"))
        self.assertEqual(rc, 2)
        self.assertIn("confirm personal_note", res["error"])
        self.assertIn("tenant_terms", res["error"])


if __name__ == "__main__":
    unittest.main()
