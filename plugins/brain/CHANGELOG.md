# Changelog

## 0.4.1

`brain-recall`, `brain-memory` and `brain-dream` mention `update_skill` (replace a wrong skill's body as its next version, with `expectedVersion`; write-scoped keys) and `archive_skill` (reversible; present only when the org turns on agent archive tools, so every skill has a fallback). Activating, rejecting proposals and hard delete stay with people.

## 0.4.0

New skill `brain-knowledge-prep`: sorts a folder of company files into the customer's shared base brain, with optional isolated tenant brains per location or end customer (base by default), and stops for approval before any upload. A bundled script (`scripts/prep.py`: inventory, signals, approve, build, verify) does the deterministic work: duplicates by hash, junk, media, complex spreadsheets, PII scan, the build and 16 verify checks. The model only proposes base or a tenant and confirms personal notes; the user decides what goes in, how each PII type is handled, and whether to reorganize (offered only when the script finds a reorg signal). It needs CLI 0.22.5 or later to load spreadsheets from a folder. `brain-ingest`: sync reads xlsx, csv and tsv from CLI 0.22.5 (older CLIs ignore them without warning), `brainbox sync` takes `--project <id>` and not `--tenant`, and the path table points messy customer exports at `brain-knowledge-prep`. Symlinks are listed for a decision, never skipped silently; embedded base64 images are replaced with `[image]`; rerunning `inventory` keeps every decision for unchanged files; the hand-off sync uses `--analysis-depth none`.

## 0.3.1

Wiki tools take `pageId` only: the old `id` alias is retiring. `brain-recall` and `brain-dream` now say to pass an entry's `id` as `pageId` to `save_wiki_page` and `get_wiki_page`, including with `mode: "append"`.

## 0.3.0

Two skills for agent memory, after Anthropic's "Components of agent memory": `brain-memory` (what to remember and where: traces as the transcript, learnings, one wiki page per subject, personal pages; read `get_index` first; keep the injected layer small) and `brain-dream` (a scheduled pass that verifies learnings and wiki claims against traces, merges duplicates, adds links, retires contradicted learnings, archives duplicate pages when `archive_wiki_page` is available, and logs each run). Backlinks, the `get_index` wiki section and `archive_wiki_page` depend on org settings; the skills degrade without them.

## 0.2.6

`brain-ingest` Sync section gains the lessons from a large real sync (about 5.4k pages): one root per namespace subtree and why a parent root must not be re-run after splitting (siblings show up as `pendingDeletes`), `--flat` roots for pages directly in a parent namespace, per-folder roots for big sets, the supported file types and skipped directories (convert anything else to markdown before sync), that editing a transform re-sends every doc once, frontmatter and link rules, and a caveat to verify counts with `get_index` on projects over 1000 docs.

## 0.2.5

`brain-ingest` teaches `brainbox sync <dir>`: keeping a docs folder (a repo's `kb/` or `docs/`) in step with the Brain by stable `sourceKey`, optional committed client-side transforms, `--dry-run` first, and deletes that are never archived without the user's explicit yes (`pendingDeletes`, then `brainbox prune`). `brain-recall` notes synced docs live under a wiki namespace; `brain-setup` points `kb/` and `docs/` folders at sync. Needs `@brainbox-labs/cli` 0.17.0 or later for `brainbox prune`, which requires Node 24.

Installable from Codex: the repo is now also a Codex marketplace (`.agents/plugins/marketplace.json`) and `brain` carries a `.codex-plugin/plugin.json`, sharing the same `skills/` and `.mcp.json` as the Claude plugin.

## 0.2.4

brain-setup offers the Olist sample brain (`brainbox demo olist`) when the directory scan finds nothing to ingest, so a first question never requires data of your own. It credits Olist (CC BY-NC-SA 4.0), suggests starter questions over the domain model and wiki, and nudges toward `brain-ingest` after the first answer. Needs `@brainbox-labs/cli` 0.16.4 or later.

## 0.2.3

brain-setup no longer claims `init` creates `.brainbox/` and a project on its own: that needs `--project`, and the one-step path is `brainbox ingest --project <name> <source>`.

## 0.2.2

brain-setup now inspects the working directory before asking what to connect: it scans for docs, SQL files and database URLs (never printing passwords), recommends a concrete `brainbox ingest` command with counts, and suggests a first question drawn from what was ingested.

## 0.2.1

brain-setup no longer offers the Olist demo (parked in CLI 0.15.0); first run goes straight to connecting the user's data with `brainbox ingest`.

## 0.2.0

Six new skills, moved from ctx-layer-clients and rewritten for the public `@brainbox-labs/cli`: `brain-setup`, `brain-ingest`, `brain-workflow`, `brain-score`, `brain-status`, `brain-upgrade`. Sign-in is `brainbox login` (or `brainbox init`) (no API keys or `.env`); the CLI runs via `npx -y @brainbox-labs/cli@latest`. `brain-ingest` leads with one-shot `brainbox ingest <source>`. `brain-recall` merged with the ctx-layer-clients version (the manual `bb_proj_` key steps are gone: the bundled org MCP uses OAuth). The per-skill update-check preambles were removed; `brain-upgrade` covers updates.

## 0.1.0

First release. Recall only: the BrainBox org MCP plus the `brain-recall` skill. Ingest comes when the CLI is public.
