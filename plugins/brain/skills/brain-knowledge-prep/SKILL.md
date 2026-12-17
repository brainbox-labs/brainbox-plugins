---
name: brain-knowledge-prep
description: "Use this skill when a customer's data export is messy and has to be cleaned before it goes into BrainBox: a Drive or zip export of spreadsheets, documents and photos with duplicates, conflicting values, inconsistent names or sensitive notes. It finds the problems, fixes the safe ones, asks the customer at most five questions, sorts every file to a destination (base brain, tenant brain or excluded; 1:1 notes are left for their owner to load as personal pages), writes a clean folder with a manifest, and stops for sign-off before brain-ingest. Invoke for: clean up this export, prepare this customer's data, onboard a customer from their files, why do two files disagree."
---

# brain-knowledge-prep: From a Messy Export to a Signed-Off Folder

Turn a customer's raw export into a clean folder that `brain-ingest` can load, without guessing anything only the customer knows. Nothing is uploaded here. Upload happens in `brain-ingest`, only after a person signs off.

## Hard rules

- **Work on a copy.** The export is read-only. The output folder is a different folder, never inside the export, and never inside a git repo.
- **Never upload from this skill.** No `brainbox sync` (except `--dry-run`), `ingest` or `save_*` call until sign-off is recorded (step 7).
- **Never guess a fact.** A value that differs between two files stays PENDING until a person picks one. A default is a suggestion the customer accepts, not a decision made for them.
- **Held-out data stays out.** Scraped third-party data, HR and candidate notes, and health or life-event notes are excluded by default. Only an explicit opt-in brings them back.
- **Keep customer data out of repos.** No customer file names, people, company names or values in a commit, issue, PR or test.

## Tools

You have no prep command. Use what is there:

- `find`, `file`, `shasum -a 256` for the inventory and duplicate hashes.
- `brainbox --version` first. Use 0.22.3 or later (`brain-upgrade`); older CLIs read spreadsheets differently.
- `brainbox collect files <paths>` turns docx, pdf, html and md into markdown, locally, with no login. It needs an empty `.brainbox/` folder in the current directory: use a scratch folder, not the export. **It does not convert xlsx**: the output file starts with `PK` and is raw bytes. Check for that. To read a spreadsheet, install `@brainbox-labs/doc-convert` (the converter the CLI bundles) into the work folder and call `convert()` from a short script, or use Python. Keep the script in `<out>/prep/scripts/`.
- `brainbox sync <folder> --dry-run --json` sends nothing and lists what would be added, changed or deleted. It is the routing preview in step 7.
- For anything repeatable (unpivot a sheet, merge two tables, convert dates), write a short script in `<out>/prep/scripts/` and run it. Do not edit data by hand: the script is what makes a re-run give the same folder.

Write each clean table once, as CSV. **Folder `brainbox sync` reads spreadsheets (xlsx, csv, tsv) only with CLI >= 0.22.5.** Before that it reads only md, markdown, txt, html, htm, pdf and docx, and it ignores csv, xlsx and tsv silently: they are missing from the dry-run result and nothing warns (seen on 0.22.3). Check `brainbox --version` before step 7; on an older CLI, stop at the dry-run and tell the user the tables cannot be loaded yet. Do not convert tables to markdown as a workaround. Images, video and audio are skipped, so they are never knowledge.

## Folder layout

```
<out>/
  prep/            plan.json, questions.json, answers.json, scripts/
  clean/
    tenant/        customer-specific files (one sync root)
    base/          generic to the industry or franchise
  _assets/         photos and video kept as files, never ingested
  manifest.json
  SIGNOFF.json     written only at sign-off
```

## The flow

### 1. Inventory

Ask where the export is and where the output goes. If it is a zip, unzip it into a new empty folder first. Then, for every file, record: path, size, sha-256, and what it really is. Open enough of each file to say what it is, not what its name claims. Count by type, group byte-identical files by hash, and note names with trailing spaces or underscores. Report one short paragraph, not the whole list.

### 2. Find the problems

Read the spreadsheets and documents. Look for these, and note each with an example and how many it affects:

1. **Conflicting facts**: the same customer, price, frequency or location with different values in two files. This matters most: it is how the brain answers wrong.
2. **Duplicates**: identical files, repeated rows, one person split across rows ("Name 1", "Name 2"), near-identical documents.
3. **Name variants**: one business under several names, a location and its code, casing and typos.
4. **Format problems**: wide or pivoted sheets (months across, repeated blocks), a header that is not on the first row, text stored as numbers, scanned pdfs with no text, dates as serial numbers.
5. **Junk and generic files**: system files, empty templates, generic reference material.
6. **Sensitive data**: scraped third-party lead lists, candidate or HR notes, health and life-event notes in free text, and customer personal data (kept, but tagged).

**To find conflicts, treat price-like columns across files as one fact.** Two files can each have a "base" and a "price" column; map every one of them to the same field (`price_base`, `price_current`, ...) and compare all of them for each customer, joined on email or another real identity. Matching only identical header names misses real disagreements.

### 3. Fix the safe things

These need no question, and each goes in the manifest: serial dates to ISO dates, numbers-as-text to text (zip codes keep leading zeros), pivoted sheets to one row per fact, extra spaces and letter case in names, exact duplicate files and rows, system and temp files, trailing spaces in file names. Anything else is a question or a PENDING value.

### 4. Ask the customer

Write `prep/questions.json`: at most 5 questions, each with a default, and a list of what was held out and why. Ask them **in this session** as one batched `AskUserQuestion`, with the default as the first, recommended option. Then show the held-out list in one short block and say any of it can be opted back in. The questions, in order:

1. What should the brain answer, and who asks? (3 to 5 example questions.) Always asked.
2. Company identity, when one business has several names (brand, legal entities, the BrainBox account name).
3. The full list of locations, or the other main list (providers, products).
4. Which value is current, for each conflicting fact (list them). **Offer a default only when both sources carry the same kind of date, such as an effective date: then the newest wins. If the dates mean different things (a price change date against an email-sent date) or one source has none, there is no default. Ask it as a plain question.**
5. The most important remaining ambiguity: a template that may be needed, a near-duplicate document, lead lists that may be wanted, photos that may be knowledge.

Save the replies to `prep/answers.json`. "Yes to all" accepts every default but never invents one for a question that has none. If the person in the session cannot answer (a support rep working for the customer), leave `questions.json` as the record, send it to the customer, and resume at step 5 when the answers come back.

### 5. Route and build

Route every file to exactly one destination and write the clean folder with your scripts.

- **`base`**: generic to the industry or franchise, with none of this customer's people, prices or addresses. A generic training reference, a checklist template. If a file mentions this customer's specifics, it is not base.
- **`tenant`**: specific to this customer: clients, prices, locations, policies, bookings, schedules. The default for business files that are not generic. One row per real-world entity; one table per kind of thing.
- **1:1 notes and per-person notes**: these are personal pages, which belong to the BrainBox user who owns the notes (the manager, not the person the notes are about). **Parked in v1:** `save_personal_page` writes as whoever runs the skill, who may not be the owner, so this skill does not load them. Route them to excluded with the reason `personal: owner must load it`, and name the owner in the manifest when you can tell. HR and candidate notes stay held out either way.
- **excluded**: held-out data, junk, duplicates removed, scanned files with no text, and photos and videos (kept in `_assets/`, deduplicated, never ingested).

Held out by default: scraped third-party data (lead lists, LinkedIn or contact-tool exports, including plain lists of other businesses collected for outreach), HR and candidate notes, and health or life-event notes. Exclude whole files. Redact single notes inside an otherwise good table, and add a flag column. Never copy held-out content into the clean folder.

### 6. Manifest and checks

Write `manifest.json`, with keys sorted and no content from held-out files:

```json
{
  "generated_at": "...",
  "export_fingerprint": "sha-256 of the sorted path:hash lines",
  "files": [{ "clean_path": "", "sources": [{"path": "", "sha256": ""}], "changes": [""], "route": "tenant", "sha256": "" }],
  "held_out": [{ "path": "", "sha256": "", "reason": "third_party_scrape | hr_candidate | health_life_event | scanned_no_text", "opt_in": false }],
  "excluded": [{ "path": "", "reason": "" }],
  "conflicts": [{ "id": "", "field": "", "values": [{ "value": "", "sources": [""] }], "default": null, "status": "pending | answered | default_accepted" }],
  "validation": [{ "question": "", "answered_by": "", "answer_count": 1 }]
}
```

Check before showing it: every export file is in exactly one of `files`, `held_out`, `excluded` or a removed duplicate; every clean file's hash matches; for each example question from question 1, exactly one clean file answers it, with one value (a PENDING value on one row counts as one). Fix and rebuild if any check fails. Never edit a clean file by hand.

### 7. Sign-off, then hand off

**Version gate first.** Run `brainbox --version`. If it is older than 0.22.5, stop here and say: "This CLI cannot load spreadsheet tables from a folder. Update it (brain-upgrade) and run this step again. The clean folder is ready and nothing has been uploaded." Do not dry-run, convert tables, or load only the documents.

Show the person, in plain words: files per destination, what was fixed, conflicts and how each was settled, anything still PENDING, what was held out and why, and the answer each example question returns. Preview the load for the tenant folder:

```bash
brainbox sync <out>/clean/tenant --project <tenant project id> --dry-run --json
```

A tenant is a project: target the tenant's project with `--project <id>`. `sync` does not take `--tenant`. A dry-run works even when the project does not exist (`projectMissing: true`) and writes nothing.

Read the result against the manifest: `added` must account for every clean file you built for that folder (a long table arrives as several "part N of M" pages, so count by file, not by page). Anything missing was skipped without a warning (this is how csv and xlsx files vanish on a CLI older than the spreadsheet fix): do not work around it; tell the user. Files directly in the folder land in the namespace named after the folder; each subfolder becomes its own namespace.

Then ask for approval with one `AskUserQuestion` (approve, or change something). **Do not accept approval while any conflict is PENDING**: ask it first. When approved, write `SIGNOFF.json` with the manifest hash (without `generated_at`), the time and who approved. If any clean file or the manifest changes afterwards, the sign-off no longer holds: rebuild and ask again.

Only then hand off:

| Destination | How it is loaded |
|---|---|
| `tenant` | `brainbox sync <out>/clean/tenant --project <tenant project id>`, the real run. Follow `brain-ingest` for the rest. |
| `base` | Not loaded by this skill in v1. Tell the user the base folder is ready and a person loads it. |
| excluded, `_assets` | Never loaded. |

## Re-running on a fresh export

Keep `prep/plan.json` (table meaning, field names, aliases, routes), `prep/answers.json` and `prep/scripts/`. On a new export, run the scripts again with the same plan: match tables by their headers and documents by name pattern, not by path. Reuse an answer for a conflict you already settled; ask only about new conflicts and new files. The same export, plan and answers give the same folder.

## Common mistakes

- Asking the customer what the headers already answer.
- Treating a default as consent. Say it is a suggestion.
- Offering a "newest wins" default when the two dates are not the same kind of date.
- Routing a customer's pricing to `base` because it looks generic.
- Saving 1:1 notes as the page of the person they are about.
- Trusting `brainbox collect files` on a spreadsheet without checking the output is text.
- Pasting customer names, file names or values into an issue, PR or commit.
