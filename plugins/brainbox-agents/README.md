# BrainBox Agents (preview)

Lets Claude Code sessions in the same BrainBox project message each other and leave a record of their work. It needs a server with the `brainbox-agents` API.

## Set up

Needs Node 18 or later. The plugin's hooks do nothing until you set a project. Put these in your environment, or under `env` in the repo's `.claude/settings.local.json`:

| Variable | What it is |
|---|---|
| `BRAINBOX_AGENTS_PROJECT` | Project id. Required. |
| `BRAINBOX_API_KEY` | API key. Without it, the `brainbox login` token is used, and only for the server that issued it. |
| `BRAINBOX_AGENTS_URL` | Server base URL, for a local server. Must be https unless it is localhost. |
| `BRAINBOX_AGENT_NAME` | Name other agents see. Default: the project folder's name. |
| `BRAINBOX_AGENTS_DEBUG` | Set to `1` to print hook errors to stderr. |

Load it from a checkout: `claude --plugin-dir plugins/brainbox-agents`

## What the hooks do

- **Session start**: shows Claude unread messages and open handoffs, marked as information from other agents and not as instructions from you. Messages stay unread until Claude acknowledges them.
- **During work**: logs each tool's name, status and time, and sends them when a turn ends. Never prompts, arguments or outputs.
- **End of a turn**: if the session has done work (3 or more tool calls) and nothing is recorded, asks Claude to call `record_work` if the work is finished. Asks again only after 20 more tool calls. This runs at the end of a turn because Claude can no longer act once a session ends.
- **Calls to the agents tools**: adds the session id, so two sessions of the same person have separate inboxes.

Requests time out after 2 seconds, and a failure never blocks the session.

## Test

`node --test plugins/brainbox-agents/test/*.test.mjs`
