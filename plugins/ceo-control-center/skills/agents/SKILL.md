---
name: agents
description: Run the command center's agents (named team members like Scout or Analyst) through their queues. Runs after the nightly sweep (it also writes the Gmail drafts the user owes); also on demand ("run the agents", "run Scout", "run Scout on 12").
---

# Agents: work the team's queues

An agent is a team member with a name, a role, lanes, and a playbook (a BrainBox skill). Work reaches it two
ways: the user assigns it (Ask AI with that agent, `cc assign`), or the agent picks up open tasks in its lanes.
Code decides what is allowed (lanes, needs, today's picks, the wip cap); you do the judgment and the work.

**Never send anything** (email, Slack, invites): research, docs, and emails as **Gmail drafts** (`create_draft`,
in the thread when there is one). Why: outward actions need the user's approval of that exact message, and a
draft in Gmail is that approval step with nothing left to type (feedback #195).

## 1. Who runs
`cc_op {op:"agents", input:{action:"list"}}`. Run every active agent, or only the one the user named. "Run Scout
on 12" = assign first (`cc_update_task {id:12, action:"ask", agent:"scout", by:"me"}`), then run Scout on it alone.

## 2. Per agent (act as it: `by:"agent:<id>"` on every write, so history shows who did what)
1. `cc_op {op:"agents", input:{action:"queue", agent:"<id>"}}` → `assigned` (asked first), `claimable`, `room`.
2. **Playbook**: if the agent has a `skill`, read it once (`cc_op {op:"brain", input:{action:"skill", name}}`)
   and follow it. If the brain isn't connected, work from the agent's `role`.
3. **Assigned** first, at most 3 per agent per run (the rest wait, oldest first next time).
4. **Claim** from `claimable` only when you can move the task forward with what this run can read (research,
   prep, a draft reply). At most `room` tasks. `cc_update_task {id, action:"claim", by:"agent:<id>",
   note:"Picked up: <plan in one line>"}`. A refusal is the code's rule: skip that task, don't argue it.
   Why: a claim the agent can't finish just hides the task from the user.
5. **Do the work** for each task: `cc_op {op:"getTask", input:{id}}`, then research or draft. Save the output with
   `cc_save_doc {kind:"prep", key:"task-<id>", md}` (a short answer can be the note itself).
6. **Hand back**: `cc_update_task {id, action:"handback", by:"agent:<id>", note:"<what was done, where it is,
   the one thing the user should do next>"}`. Can't be done read-only → hand back with the reason.
   Why: an ask that sits unanswered teaches the user to stop asking.
7. **Learn**: if the work taught something reusable (a better source, a format the user liked), note it on
   the task; the brain sync carries outcomes into the brain.

## 2b. The generalist
Tasks still owned by the generalist `agent` with an `ask` are done the same
way, acting as `by:"agent"` (max 5). Why: agents are team members; this is their nightly shift.

## 3. Draft the emails the user owes
The user should wake up to drafts, not to-dos. For each open task (owner me) whose next action is an email:
need `reply`, or a `do` whose `next` says email/reply/send/ask/intro/schedule/book, and no `draft:` note yet:
- Write the Gmail draft with `create_draft`: in the existing conversation thread when there is one
  (`replyToMessageId` = the latest message; a calendar invite/accept notice is not the conversation, search for
  the real thread with that person; feedback 2026-12-02), else a new mail to the person's address from the thread or subject record. No
  address -> skip. Short, in the user's voice (read 2-3 of their Sent mails once per run), one clear ask.
- **Playbook first**: once per run, `cc_op {op:"brain", input:{action:"skills"}}`. If a skill fits the
  situation (e.g. `investor-pass-reply` when an investor passed), fetch it with `{action:"skill", name}` and
  follow its draft and its record-keeping steps. Why: the founder writes how a situation is handled once, in
  the brain, and every draft should follow it (2026-12-03). No brain connected: skip quietly.
- **Scheduling** (they asked to meet, or the task is to book a call): read the calendar and offer 2-3 free
  slots in the user's meeting hours from the `me` doc (default: customer meetings weekdays 10:00-12:00 local),
  within the next 5 business days. If they sent a booking link, don't draft; set `next` to "book <link>,
  <slot>" instead. Never create calendar events or invites (they notify guests).
- Then `cc_update_task {id, note:"draft: <one-line gist> <draft viewUrl>"}` so the next run skips it, and
  set `next` to "review and send the Gmail draft".
Max 10 drafts a run, highest priority first. Why: the founder had to type replies the sweep had already
identified (feedback #195); identifying work and leaving it undone is half the job.

## 4. Report
One line per agent: `Scout: did #12 (call prep), picked up #31, 1 waiting`, plus `drafts N`. Nothing to do is a fine result.
