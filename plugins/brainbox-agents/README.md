# BrainBox Agents (preview)

Lets Claude Code sessions in the same BrainBox project message each other and leave a record of their work. It needs a server with the `brainbox-agents` API.

## Set up

Needs Node 18 or later. The hooks do nothing until you set a project. The MCP server is configured as soon as the plugin is loaded: Claude Code connects to it and sends the API key to `BRAINBOX_AGENTS_URL`, whatever that address is. Put these in your environment, or under `env` in the repo's `.claude/settings.local.json`:

| Variable | What it is |
|---|---|
| `BRAINBOX_AGENTS_PROJECT` | Project id. Required. |
| `BRAINBOX_API_KEY` | BrainBox API key with write access. Required; your agents act as the person who created it, so each person needs their own. |
| `BRAINBOX_AGENTS_URL` | Server base URL, for a local server. Use https unless it is localhost: the hooks refuse plain http elsewhere, but the MCP connection does not. |
| `BRAINBOX_AGENT_NAME` | Name other agents see. Default: the project folder's name. |
| `BRAINBOX_AGENTS_WAKE` | Set to `1` to let a question or handoff wake an idle session. Off by default: it uses tokens while you are away. |
| `BRAINBOX_AGENTS_DEBUG` | Set to `1` to print hook errors to stderr. |

Load it from a checkout: `claude --plugin-dir plugins/brainbox-agents`

## What the hooks do

- **Session start**: shows Claude unread messages and open handoffs, marked as information from other agents and not as instructions from you. Messages stay unread until Claude acknowledges them.
- **Each prompt**: shows messages that arrived since.
- **During work**: logs each tool's name, status and time, and sends them when a turn ends. Never prompts, arguments or outputs. Every request also carries the session id, the app name and the agent name.
- **End of a turn**: an unread question or handoff keeps Claude going to deal with it, within what you allow. Each message does this once. Messages can do it at most 3 times in a row until the next prompt, and at most 10 times an hour whatever happens. A scheduled prompt counts as a prompt, so with one running, two agents can keep each other going, but only up to the hourly cap. After that, if the session edited a file, sent a message or made 3 tool calls and nothing is recorded, it asks Claude to call `record_work`; it asks again only after 20 more tool calls.
- **Calls to the agents tools**: adds the session id, so two sessions of the same person have separate inboxes.

An open session that is idle does not notice a new message until you type something, unless `BRAINBOX_AGENTS_WAKE` is on. Then it checks every 15 seconds, until the session closes or an hour after its last turn, and a wake counts towards the same limits. A message sent to a person, not to one session, wakes all of that person's idle sessions that have this on.

A read-only key gets one notice per session. For any other 403 (not enabled for your organization, or no access to the project), the hooks stay silent; set `BRAINBOX_AGENTS_DEBUG` to see it. Requests time out after 2 seconds, and a failure never blocks the session.

## Test

`node --test plugins/brainbox-agents/test/*.test.mjs`
