---
name: brain-knowledge-prep
description: "Use this skill when a folder or export of company files (Drive, zip, local folder) has to be sorted before it goes into BrainBox. It sorts files into the base brain (generic to the organization) and the tenant brain (specific to this customer or location), checks with the user what goes in and what stays out, flags personal data and anything that is not knowledge, and writes a clean folder plus an audit note for brain-ingest. Invoke for: prepare these files for the brain, organize this folder for BrainBox, onboard a company from its files."
---

# brain-knowledge-prep: Sort Files into the Base and Tenant Brains

Goal: all of the company's context, organized properly in the base and tenant brains. Nothing is uploaded here; `brain-ingest` does that after the user approves.

## Ground rules

- **Work on a copy.** Never change the source. Write the output to a separate folder.
- **The user decides what goes in.** If they have access to the folder, assume they own it. Suggest, never decide for them.
- **Shared by default.** Assume everyone in the company can see what goes in. Say this up front: the brain becomes shared information, so they should watch for anything they would not want every employee to see. If that assumption is wrong for this company, help them split the content by audience before going further.
- **Customers are company knowledge.** Names, accounts and deals are fine. Personal data (PII) is different: ask the user how to handle it (keep, redact, or leave out) rather than deciding.
- **Never upload from this skill.** `brainbox sync --dry-run` is the only sync allowed here.

## Flow

All state lives in one file, `<out>/manifest.json`, one row per source file. You and the user edit only the manifest; `scripts/prep.py` (Python 3, standard library) does everything else, so the same source and the same manifest always give the same output. The manifest is never uploaded.

`scripts/` is next to this SKILL.md. Set `PREP=<this skill's folder>/scripts/prep.py` and always call `python3 -I "$PREP" ...` by that absolute path, never relative to the current folder. Every command prints JSON.

### 0. Say up front

The brain is shared: everyone in the company will see what goes in. If that is wrong for this company, help the user split the source by audience and run this flow once per audience.

### 1. Look (script, then you)

Run `python3 -I "$PREP" inventory <source> <out>`. It goes through the files in path order, and for each file the first rule that matches decides:

1. Same hash as an earlier file: left out as `duplicate` (the shortest path is kept).
2. Junk (`.DS_Store`, `~$` lock files, `.tmp`, empty files): left out as `junk`.
3. Image, video or audio: left out as `media`, with an audit line saying the artifact exists. Zip: each file inside goes through these rules. Other binaries: left out as `unsupported`.
4. Spreadsheet: csv and tsv are simple tables. An xlsx sheet with formulas, pivots, charts, merged headers or more than one table is `complex_sheet`: left out and flagged ("point to the underlying data?"), because we store information, not analysis. Each sheet of a simple xlsx becomes its own CSV.
5. Document: text is extracted with `brainbox collect`. Little or no text (a scanned PDF) is flagged.
6. Looks like a personal note (1:1, performance review, diary): marked `personal_note_candidate`.
7. Every kept file is scanned for PII (email, phone, national ID, bank, card, date of birth, address). Only types and counts are recorded.

It prints counts and the reorg signals. Then fill the model fields in the manifest:

- `summary`: one line per row.
- `proposed.dest`: `base` only if nothing in the file is specific to this company (generic training, templates). Otherwise `tenant`. If unsure, `tenant`, and say so in the plan.
- `personal_note`: true or false on each candidate. Personal notes are left out; they belong in the owner's personal pages, loaded separately with `save_personal_page` (later).

The script reads every file; you read inside a file only when one of these decisions needs it. Do not hunt for conflicting values or fix data.

### 2. Propose and decide (user)

Show a short table: file, proposed destination, note, with the flags and the PII types found. Ask the user in one batch:

1. What goes in and what stays out. Offer your proposal as the default; they decide.
2. PII: keep, redact or leave out, per type found.
3. Which words only make sense for this company (company name, domain, customer names). They go in `tenant_terms` and must not appear in anything sent to base.
4. Reorganize? Ask only if `inventory` (or `python3 -I "$PREP" signals <out>`) reported a signal: version clutter, junk folder names, too deep, too flat, a folder mixing base and tenant, or inconsistent naming. Say which signal fired ("12 files in `Sales/` are versions of 3 documents"). If they say yes, show a table of old path to new path, and apply only what they approve, in `final.target_path`. If no signal fired, keep the original layout and do not ask.

Write the answers into the manifest (`final.dest` where it differs from your proposal, `pii_actions`, `tenant_terms`, `final.target_path`), then run `python3 -I "$PREP" approve <out>`. It refuses if anything is unanswered and records the approved hash.

### 3. Build (script)

Run `python3 -I "$PREP" build <source> <out>`. It refuses if the manifest changed after approval or the source changed since inventory. The source is never touched.

```
<out>/
  manifest.json   the decisions (not uploaded)
  base/
  tenant/
    audit.md      what went where, what was left out and why, what was flagged, user decisions
```

`audit.md` is generated from the manifest and travels with the tenant payload. It holds no file contents, only paths, destinations, reasons and the user's answers.

### 4. Verify (script)

Preview with `brainbox sync <out>/tenant --project <tenant project id> --dry-run --json > <out>/dry-run.json`, then run `python3 -I "$PREP" verify <source> <out> --dry-run-json <out>/dry-run.json`. It exits 0 only if every check passes:

- Source: unchanged since inventory.
- Manifest: one row per source file; every row has a destination and every left-out row a reason; every PII type has a decision; it is the approved manifest.
- Output: exactly the approved files, nothing extra or missing; byte-identical on rebuild; no left-out or duplicate content; tables are CSV and documents markdown; no path escapes `<out>`.
- Content: no PII left of the types the user chose to redact or leave out; no `tenant_terms` in base; `audit.md` matches the manifest and holds no PII.
- Handoff: `brainbox --version` is 0.22.5 or later (if older, point to `brain-upgrade`); the dry-run `added` list is exactly the files in `tenant/`; the output is unchanged since build.

Fix what fails and rerun. Tell the user about anything you cannot fix. Verify proves every decision was recorded, approved and applied; it cannot prove a judgment (base or tenant) was right, which is why the user approves the table.

### 5. Approve, then hand off (user)

Show the user the plan, the flags and the verify report, and ask for approval. Right before loading, run `verify` once more; if it fails, stop. Then:

| Destination | How it is loaded |
|---|---|
| tenant | `brainbox sync <out>/tenant --project <tenant project id>`, then follow `brain-ingest`. |
| base | Ready for a person to load. This skill does not load it. |
| left out | Never loaded. |

If anything in the manifest or the clean folder changes after approval, ask again: edit, then run `approve`, `build` and `verify` once more.
