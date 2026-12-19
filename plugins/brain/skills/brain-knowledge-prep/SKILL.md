---
name: brain-knowledge-prep
description: "Use this skill when a folder or export of company files (Drive, zip, local folder) has to be sorted before it goes into BrainBox. It puts what is worth keeping into the customer's shared (base) brain, optionally isolates some of it per location or end customer, checks with the user what goes in and what stays out, flags personal data and anything that is not knowledge, and writes a clean folder plus an audit note for brain-ingest. Invoke for: prepare these files for the brain, organize this folder for BrainBox, onboard a company from its files."
---

# brain-knowledge-prep: Sort Files into the Brain

Goal: all of the company's context, organized properly in its brain. Nothing is uploaded here; `brain-ingest` does that after the user approves.

**Definitions.** The **base** brain is the customer's shared brain: everything in it is visible to the whole company, and the company name belongs there. A **tenant** is an optional isolated brain for one location or end customer. Every tenant shares the base brain. Isolating is only worth it when information must not reach the others.

Example, a franchise: policies, training and pricing are shared, so they go to base. One location's staff roster or local leads go to that location's tenant, but only if the customer chose to isolate. By default everything goes to base.

## Ground rules

- **Work on a copy.** Never change the source. Write the output to a separate folder.
- **The user decides what goes in.** Suggest, never decide for them.
- **Shared by default.** Say up front that everything in base is visible to everyone in the company. If that is wrong, help them split the source by audience first.
- **Customers are company knowledge.** Names, accounts and deals are fine. Personal data (PII) is different: ask the user (keep, redact or leave out), do not decide.
- **Never upload from this skill.** `brainbox sync --dry-run` is the only sync allowed here.

## Flow

`scripts/prep.py` (next to this file) does everything deterministic: `inventory`, `signals`, `approve`, `build`, `verify`. Run `--help` for what it decides, what is yours to fill in, and the manifest fields. All state is `<out>/manifest.json`, one row per source file. Edit only the manifest; it is never uploaded.

1. **Look.** Run `inventory`. Then fill in `summary` per row, `proposed.dest` (`base`, or `tenant:<name>` if tenants exist; when unsure, base, and say so) and `personal_note` on candidates. Read inside a file only when a decision needs it. Do not hunt for conflicting values or fix data.
2. **Decide.** Show a table (file, proposed destination, note, flags, PII types found) and ask once:
   - What goes in and what stays out.
   - PII: keep, redact or leave out, per type.
   - "Do you want any information kept in a separate brain per location or end customer?" Trade-off: isolated information can't be combined in an answer with other tenants' information. TODO-user-confirm: exact limitations wording. Only if yes: name the tenants, set each row to base or `tenant:<name>`, and ask per tenant for the company names that must not appear anywhere else (`terms`).
   - Each symlink `inventory` lists: follow it or leave it out? Set `symlink_action`; after any `follow`, rerun `inventory`.
   - Reorganize? Only if `inventory` or `signals` reported a signal. Say which fired, show the old to new path table, and on approval set `reorg` to `{approved: true, signals: [...]}` and the new `final.target_path`. `approve` refuses path changes without it.
3. **Approve and build.** Write the answers into the manifest, run `approve`, then `build`.
4. **Verify.** Per synced folder (`base`, each `tenant/<name>`) save `brainbox sync <folder> --project <project> --dry-run --json` to a file, then run `verify <source> <out> --dry-run-json <folder>=<file>` for each. It exits 0 only if everything passes. Fix what fails; tell the user what you cannot fix. Verify proves decisions were recorded and applied, not that a judgment was right, which is why the user approves the table.
5. **Hand off.** Show the user the plan, flags and verify report. After approval, run `verify` once more; if it fails, stop.

| Destination | How it is loaded |
|---|---|
| base (`<out>/base`) | `brainbox sync <out>/base --project <base project> --analysis-depth none`, then `brain-ingest`. |
| tenant (`<out>/tenant/<name>`) | `brainbox sync <out>/tenant/<name> --project <that tenant's project> --analysis-depth none`, then `brain-ingest`. |
| left out | Never loaded. |

`sync` rejects `--tenant`: a tenant is a project, so pass its project. Dry-run before a project exists reports `projectMissing: true`; that is expected, pass the name it will have. TODO-user-confirm: how a tenant project is created and linked to the base brain is not covered by `brainbox sync`, so create tenants in BrainBox first and do not rely on `--project` auto-create.

If the manifest or the output changes after approval, ask again and rerun `approve`, `build` and `verify`.
