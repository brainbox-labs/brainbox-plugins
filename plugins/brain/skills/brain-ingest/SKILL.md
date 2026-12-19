---
name: brain-ingest
description: "Use this skill when the user wants to ingest a Postgres, Trino or Athena database, SQL files, documents or an Agent Skill into BrainBox. One command does the whole pipeline. Invoke for: connect my database to BrainBox, add documents to the brain, push my schema, train BrainBox on my data, keep my docs folder synced."
---

# brain-ingest: Ingest Data into BrainBox

Teach BrainBox about the user's data: Postgres, Trino and Athena schemas, SQL files and documents, turned into an annotated context layer that agents can query.

## Before you start

Check the user is signed in:

```bash
brainbox whoami
```

Exit code 1 means not logged in: tell the user to run `brainbox login` (or `brain-setup`) and come back. Do not read credentials files, and never ask for an API key or write a `.env`.

The CLI runs via `npx -y @brainbox-labs/cli@latest <cmd>`, or as `brainbox <cmd>` if installed globally. Examples below use `brainbox`.

## Choose the path

| What you have | Path |
|---|---|
| Postgres, Trino or Athena database, SQL files, runbooks, policy docs | **One-shot ingest** (below) |
| Meeting notes, emails, support tickets, Slack threads (raw events) | **Process events** (below) |
| A folder of docs to keep in step with the Brain (a repo's `kb/` or `docs/`) | **Sync** (below) |
| Files to merge into a reusable Agent Skill | **Agent Skill** (below) |
| A customer's messy export (duplicates, conflicting values, sensitive notes) | Run `brain-knowledge-prep` first; it ends with a signed-off folder to load from here |

A one-off set of documents goes to one-shot ingest; a folder that keeps changing goes to sync, so you never re-ingest it by hand. If unsure: recent, time-stamped day-to-day content goes to process events; structural, schema or policy content goes to one-shot ingest.

## One-shot ingest

```bash
brainbox ingest <source...> [--project <name>] [--tables a,b] [--review] [--analysis-depth none|shallow|deep] [--json]
```

`<source>` is one or more of:

- `postgres://...`, `trino://user[:password]@host[:port]/catalog[/schema]` or `athena://...`
- `.sql` files, directories or globs
- document paths or globs (PDF, DOCX and HTML are converted to markdown automatically)

This single command runs the whole pipeline: init, stage, commit, push, context generation, polling until ready, and approve. It creates `.brainbox/` if missing and names the project after the current directory unless `--project` is given. Find the database URL in the user's README or ask them. `--tables a,b` limits which tables are ingested; `--analysis-depth` controls document analysis (`deep` for dense runbooks, `none` to store verbatim). With `--review` it stops before approving and prints a review URL.

With `--json` the result is `{org, project, projectId, published, versions[], reviewUrl, warnings[]}`. Always surface `warnings[]` and `reviewUrl` to the user.

If the CLI reports `0 tables`, the connection worked but the schema was not found: rerun with `--verbose`. Trino has no enforced keys or indexes, so only tables and columns are staged.

### Review before publishing

When the user wants to check the generated annotations before they are published, run with `--review`. **Do NOT approve on the user's behalf.** Show the user the review URL from the output and wait:

> The context is ready. Please review the generated annotations (entities, relationships, vocabulary, rules) at the link below before I publish:
>
> **[review URL]**
>
> Let me know when you're happy for me to approve, or if anything needs adjusting first.

Only after the user explicitly says to approve ("looks good", "approve it", "go ahead"), run `brainbox repo meta approve`. Share the layer version and review URL from the output, then suggest `brain-recall` to ask the first question.

## Process events (meeting notes, emails, tickets)

No commit or push is needed. Call the `process_event` MCP tool directly: read each event file, then pass the full text, `eventType`, `participants`, and a `source` pointer back to the file. Reuse the same `threadId` for events in one series.

- If the text is already processed (you wrote the summary), pass `interpret: false` to store it verbatim with no LLM call.
- Always set `source.externalId` so retries do not duplicate the trace.
- After each call, check `learningCandidates` and call `create_learning` for any with `confidence: high`.

## Sync a docs folder

```bash
brainbox sync <dir> [--namespace <ns>] [--transform <name>] [--dry-run] [--force] [--analysis-depth ...] [--json]
```

Use this instead of re-running `brainbox ingest` on a folder that keeps changing. Sync keeps the folder in step with the Brain by a stable `sourceKey` per file: new and edited docs are ingested, unchanged ones are skipped. Run `--dry-run` first on a new folder to see what it would do. The namespace defaults to the folder name.

### Roots and ownership

A sync root owns its namespace and everything under it (unless `--flat`). The server keeps no owner record: the client lists pages by namespace prefix and matches them to files by `sourceKey`. So use one root per namespace subtree:

- **Never re-run a parent root after splitting it into per-child roots.** The parent still claims every child's pages, finds no matching files under its own folder, and reports every sibling as `pendingDeletes`.
- **Pages that sit directly in a parent namespace need their own `--flat` root**, or nothing will ever update them: no child root owns them.
- **For big sets, prefer one root per folder.** Runs are smaller, a failure stays inside one run, and a rerun resumes because docs that already landed are skipped server-side.

### What sync picks up

Sync reads `md`, `markdown`, `txt`, `html`, `htm`, `pdf` and `docx`, and, with CLI 0.22.5 or later, `xlsx`, `csv` and `tsv` (one page per sheet; a long table arrives as several "part N of M" pages). Older CLIs ignore spreadsheets silently: they are missing from the result and nothing warns, so check `brainbox --version`. Dot-directories and `node_modules` are skipped, so never write generated output under `.brainbox/`. Anything else (JSON, exports) has to be converted to markdown **before** you sync; `--transform` only rewrites files sync already picks up, it does not add new ones.

### Frontmatter and links

Only string-valued frontmatter keys become page metadata; arrays and objects stay in the body. Links become the wiki graph: write `[[root/relative/path]]` (the namespace plus the file name, no extension) or a relative markdown link like `[text](x.md)`. A `sourceKey` is an identity, not a link target, so it does not resolve in links.

**When the files need rewriting first** (strip internal sections, add frontmatter, flatten includes), write a small committed script at `.brainbox/transforms/<name>.mjs` (or `.ts`, as plain typed JS with no enums) and pass `--transform <name>`. Run `brainbox sync --help` for the script contract. Editing the script changes every doc's version hash, so the next sync re-sends everything once: settle the script on a `--dry-run` before the real run.

A frontmatter `sourceKey:` keeps a renamed file's identity, so the rename does not look like a delete plus a new doc. Use `--force` only for a doc that looks stuck after a failed ingest.

### Check the result against the index

On projects with more than 1000 docs, the sync summary's added and deleted counts can be wrong until ctx-layer-clients#119 lands. Duplicates are still prevented server-side, so a rerun is safe; verify the outcome with `get_index` rather than trusting the counts.

### Deletes

You have no terminal to answer prompts, so sync never archives anything on its own: it reports `pendingDeletes` (the pages whose files are gone). **Do NOT archive on the user's behalf.** Show the user those pages and ask:

> These pages no longer have a file in the folder. Archive them in the Brain?
>
> - [title] (`[sourceKey]`)
>
> Tell me which to archive, or none.

Only after the user explicitly says yes, archive exactly the approved ones with `brainbox prune <sourceKey...>`, taking the keys verbatim from `pendingDeletes[].sourceKey` (they look like `kb%2Fold.md`). Prune exits 0 even when a key is unknown, so check `notFound` in its `--json` result and tell the user about any. Use `--prune` on sync only if they approve all of them. If they say no or do not answer, leave the pages in place.

## Agent Skill

```bash
brainbox meta ingest skill <name> <files...> --description "<what this skill does>"
```

Merges local files (text, markdown, html, pdf, docx) into one Agent Skill. It resolves immediately: no commit, push or approve step.

## Advanced / debugging: step by step

Use this only when `brainbox ingest` fails partway and you need to see or rerun a single stage. It is the same pipeline, one stage at a time.

```bash
brainbox repo init --org <name> --project <name>   # or: brainbox repo clone <project-name>
brainbox meta ingest db <url>                      # or: meta ingest doc <files...>, or: meta ingest dbt <dir>
brainbox repo commit -m "add <source>"
brainbox repo push
brainbox repo meta create
brainbox repo meta status                          # poll until status: ready (usually 1-3 minutes)
brainbox repo meta approve                         # only after user review
```

Other options: `--profile-data[=full]` adds column statistics (derived stats, not raw rows; `full` also sends up to 50 distinct values per column, so check `brainbox profile preview` first if a column may hold PII). `brainbox meta ingest mcp <url>` stages an MCP server.

**Customer tenants:** commands that resolve org/project accept `--tenant <name>` instead of `--project <name>`. Use it when the user gives a tenant name: tenant overlay projects are named "<tenant name> - Tenant Overlay", so `--project` with the tenant name would silently create an empty orphan project. `--tenant` matches the exact tenant name and fails if none exists. `sync`, `prune` and `ingest` are the exceptions: they reject `--tenant`; a tenant is a project, so pass `--project <tenant project id>`.

Rerun any command with `--verbose` for full HTTP logs (the Authorization header is always redacted).

| Symptom | Likely cause | Fix |
|---|---|---|
| `ECONNREFUSED` on Postgres | DB not running or wrong host/port | Check the connection string |
| `password authentication failed` | Wrong credentials in the URL | Check username/password |
| `API error 401` or `403` | Not signed in, or wrong organization | Run `brainbox login` again, check `brainbox whoami` |
| `0 tables` | Wrong DB or schema | Rerun with `--verbose` |
| `meta create` stays `processing` | Generation still running | Poll `repo meta status` for up to 5 minutes |
| Profiling is slow on large schemas | Full-table cardinality queries | Limit to specific tables |
