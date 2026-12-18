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

All state lives in one file, `<out>/manifest.json`, one row per source file. You and the user edit only the manifest; `scripts/prep.py` (Python 3, standard library) does everything else. The manifest is never uploaded. `scripts/` is next to this SKILL.md: call it by its absolute path (`python3 -I <skill folder>/scripts/prep.py`), never relative to the current folder. Every command prints JSON.

### 1. Look at the folder (file level)

Run `python3 -I scripts/prep.py inventory <source> <out>`. It hashes every file, finds duplicates and junk, checks types, extracts text with `brainbox collect`, scans for PII and fills every deterministic field. It prints the counts and the reorg signals. Then fill the model fields in the manifest: a one-line `summary` per row, `proposed.dest` (base or tenant; unset means tenant), and `personal_note` true or false on each `personal_note_candidate` row. The script reads every file; you read inside a file only when a decision needs it (base or tenant, personal note). Do not hunt for conflicting values or fix data.

### 2. Agree the plan with the user

Show a short table: file, proposed destination, note. Ask the user in one batch:

1. What goes in and what stays out. Offer defaults, they decide.
2. PII: keep, redact or leave out, per kind of data found.
3. Whether to reorganize folders (rename, merge, regroup). Only offer this if `inventory` or `prep.py signals <out>` reports a reorg signal (version clutter, junk folder names, too deep, too flat, mixed base/tenant folder, inconsistent naming). Only with their approval; otherwise keep the original layout. To reorganize, edit `final.target_path`.
4. Which words only make sense for this company (company name, domain, customer names). They go in `tenant_terms` and must not appear in anything sent to base.

Write the answers into the manifest: `pii_actions` (keep, redact or out, per type found), `tenant_terms`, and `final.dest` where they differ from your proposal. Then run `python3 -I scripts/prep.py approve <out>`. It resolves the decisions, refuses if something is unanswered, and records the approved hash.

Destinations:

- **base**: generic to the industry (training material, templates). Nothing specific to this company.
- **tenant**: specific to this company: customers, prices, locations, policies, processes.
- **left out**: junk, duplicates, anything the user chose to exclude.

### 3. What to store, what to flag

- **Documents and simple tables** (one row per thing, plain values): store.
- **Complex spreadsheets** (formulas, pivot tables, charts, model outputs): do not store. Flag them in the plan. We store information, not analysis. The user may point to the underlying data instead.
- **Images, video, audio**: do not store. Add a line to the audit note saying the artifact exists in the source and what it seems to be.
- **Personal notes** (for example 1:1 notes between a manager and a report): leave out of this pipeline. They belong in the owner's personal pages, loaded separately with `save_personal_page` (later). List them in the plan so the user knows.

The script converts with `brainbox collect files` (docx, pdf, html, md to markdown, locally, from a scratch folder with an empty `.brainbox/`). Tables go in as CSV, not converted to markdown; each sheet of a simple xlsx becomes its own CSV.

### 4. Build the clean folder

Run `python3 -I scripts/prep.py build <source> <out>`. It refuses if the manifest changed after approval or the source changed since inventory.

```
<out>/
  manifest.json   the decisions (not uploaded)
  base/
  tenant/
    audit.md      what went where, what was left out and why, what was flagged, user decisions
```

`audit.md` is generated from the manifest and sits in the tenant folder so it travels with the payload to the BrainBox project. It holds no file contents, only paths, destinations, reasons and the user's answers.

### 5. Approve, then hand off

Preview with `brainbox sync <out>/tenant --project <tenant project id> --dry-run --json`, save the JSON to a file, then run `python3 -I scripts/prep.py verify <source> <out> --dry-run-json <file>`. It checks the manifest, the output, PII, tenant terms, the audit note, the preview and `brainbox --version` (0.22.5 or later; if older, point to `brain-upgrade`). It exits 0 only if every check passes. Fix what fails and rerun; tell the user about anything you cannot fix.

Show the user the plan, the flags and the verify report, and ask for approval. Once approved:

| Destination | How it is loaded |
|---|---|
| tenant | `brainbox sync <out>/tenant --project <tenant project id>`, then follow `brain-ingest`. |
| base | Ready for a person to load. This skill does not load it. |
| left out | Never loaded. |

If anything in the manifest or the clean folder changes after approval, ask again: edit, run `approve`, `build` and `verify` once more.
