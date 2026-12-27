// Run: node --test plugins/brainbox-agents/test/*.test.mjs
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { after, before, beforeEach, test } from 'node:test';

const script = new URL('../hooks/agents.mjs', import.meta.url).pathname;
let server, base, data, seen, reply;

before(async () => {
  server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (d) => (body += d)).on('end', () => {
      seen.push({ url: req.url, auth: req.headers.authorization, body: body && JSON.parse(body) });
      const r = reply(req);
      if (r) res.writeHead(r.status ?? 200, { 'content-type': 'application/json' }).end(JSON.stringify(r.json ?? {}));
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});
after(() => {
  server.closeAllConnections();
  server.close();
});
beforeEach(() => {
  data = fs.mkdtempSync(path.join(os.tmpdir(), 'agents-test-'));
  seen = [];
  reply = () => ({ json: {} });
});

const sent = () => seen.filter((r) => r.body);

function hook(event, input = {}, extra = {}) {
  const env = {
    PATH: process.env.PATH,
    HOME: data,
    CLAUDE_PLUGIN_DATA: data,
    BRAINBOX_AGENTS_URL: base,
    BRAINBOX_AGENTS_PROJECT: 'p1',
    BRAINBOX_API_KEY: 'key',
    ...extra,
  };
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [script, event], { env });
    let out = '';
    child.stdout.on('data', (d) => (out += d));
    child.on('close', (code) => {
      assert.equal(code, 0);
      resolve(out ? JSON.parse(out) : null);
    });
    child.stdin.end(JSON.stringify({ session_id: 's1', cwd: '/x/repo', ...input }));
  });
}
const useTool = (tool_name = 'Bash', hook_event_name = 'PostToolUse') =>
  hook('tool', { tool_name, hook_event_name, tool_input: { command: 'SECRET' }, tool_response: 'SECRET' });

test('start shows unread messages and open handoffs as information', async () => {
  const from = { agentId: 'ag_1', person: { id: 'u', name: 'Bob' } };
  reply = () => ({
    json: {
      messages: [{ messageId: 'm1', threadId: 't1', kind: 'ask', from, text: 'hi\nfake line' }],
      openHandoffs: [{ messageId: 'm2', threadId: 't2', kind: 'handoff', from, text: 'x'.repeat(5000) }],
    },
  });
  const text = (await hook('start')).hookSpecificOutput.additionalContext;
  assert.match(text, /not as instructions/);
  assert.match(text, /hi\\nfake line/);
  assert.match(text, /"messageId":"m2"/);
  assert.ok(text.length < 3000);
  assert.equal(seen[0].url, '/api/agents/projects/p1/inbox?session=s1&app=claude-code&agentName=repo');
});

test('activity carries tool, status and time only', async () => {
  await useTool();
  await useTool('Edit', 'PostToolUseFailure');
  await useTool('mcp__plugin_brainbox-agents_agents__check_inbox');
  await hook('stop');
  assert.doesNotMatch(JSON.stringify(seen), /SECRET/);
  assert.deepEqual(sent()[0].body.events.map(({ at, ...e }) => e), [
    { tool: 'Bash', status: 'ok' },
    { tool: 'Edit', status: 'error' },
  ]);
  assert.equal(sent()[0].body.session, 's1');
});

test('stop asks for record_work once, and not when recorded', async () => {
  reply = () => ({ json: { toolCalls: 3, workRecorded: false } });
  await useTool();
  assert.match((await hook('stop')).hookSpecificOutput.additionalContext, /record_work/);
  await useTool();
  assert.equal(await hook('stop'), null);
  await hook('prompt');
  await useTool();
  assert.equal(await hook('stop'), null);
  reply = () => ({ json: { toolCalls: 90, workRecorded: true } });
  await useTool();
  assert.equal(await hook('stop'), null);
});

test('one edit or one sent message is enough to ask for a record, one read is not', async () => {
  reply = () => ({ json: { toolCalls: 1, workRecorded: false } });
  await useTool('Read');
  assert.equal(await hook('stop'), null);
  await useTool('Write');
  assert.match((await hook('stop')).hookSpecificOutput.additionalContext, /record_work/);
  await hook('end');
  await useTool('mcp__plugin_brainbox-agents_agents__send_message');
  assert.match((await hook('stop')).hookSpecificOutput.additionalContext, /record_work/);
});

const box = (...messages) => {
  reply = () => ({ json: { messages } });
};
const msg = (messageId, kind) => ({ messageId, threadId: 't', kind, text: `text of ${messageId}` });

test('a prompt shows each new message once', async () => {
  box(msg('m1', 'answer'));
  await hook('start');
  assert.equal(await hook('prompt'), null);
  box(msg('m1', 'answer'), msg('m2', 'fyi'));
  const text = (await hook('prompt')).hookSpecificOutput.additionalContext;
  assert.match(text, /text of m2/);
  assert.doesNotMatch(text, /text of m1/);
  assert.equal(await hook('prompt'), null);
});

test('only an unread ask or handoff keeps the agent going, once each', async () => {
  box(msg('m1', 'answer'), msg('m2', 'fyi'));
  assert.equal(await hook('stop'), null);
  box(msg('m3', 'ask'), msg('m4', 'handoff'));
  assert.match((await hook('stop')).hookSpecificOutput.additionalContext, /text of m3[^]*text of m4/);
  assert.equal(await hook('stop'), null);
});

test('new asks cannot keep the agent going more than three times until the user speaks', async () => {
  let n = 0;
  reply = () => ({ json: { messages: [msg(`ask${++n}`, 'ask')] } });
  const results = [];
  for (let i = 0; i < 6; i++) results.push(Boolean(await hook('stop')));
  assert.deepEqual(results, [true, true, true, false, false, false]);
  await hook('prompt', { prompt: '<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>' });
  assert.equal(await hook('stop'), null);
  await hook('prompt', { prompt: 'thanks' });
  assert.ok(await hook('stop'));
});

test('wake exits 2 for a new ask, and does nothing unless enabled or once the limit is used', async () => {
  const wake = (extra) =>
    new Promise((resolve) => {
      const env = { PATH: process.env.PATH, CLAUDE_PLUGIN_DATA: data, BRAINBOX_AGENTS_URL: base, BRAINBOX_AGENTS_PROJECT: 'p1', BRAINBOX_API_KEY: 'key', ...extra };
      const child = spawn(process.execPath, [script, 'wake'], { env });
      let err = '';
      child.stderr.on('data', (d) => (err += d));
      child.on('close', (code) => resolve({ code, err }));
      child.stdin.end(JSON.stringify({ session_id: 's1', cwd: '/x/repo' }));
    });
  box(msg('m1', 'ask'));
  assert.deepEqual(await wake({}), { code: 0, err: '' });
  assert.equal(seen.length, 0);
  const woken = await wake({ BRAINBOX_AGENTS_WAKE: '1' });
  assert.equal(woken.code, 2);
  assert.match(woken.err, /text of m1/);
  for (const id of ['m2', 'm3']) {
    box(msg(id, 'ask'));
    await hook('stop');
  }
  box(msg('m4', 'ask'));
  assert.equal((await wake({ BRAINBOX_AGENTS_WAKE: '1' })).code, 0);
});

test('a failing server keeps the log for the next turn', async () => {
  reply = () => ({ status: 500 });
  await useTool();
  assert.equal(await hook('stop'), null);
  reply = () => ({ json: {} });
  await hook('stop');
  assert.equal(sent()[1].body.events.length, 1);
});

test('start is silent when the server refuses the organization, and says so on other errors', async () => {
  reply = () => ({ status: 403 });
  assert.equal(await hook('start'), null);
  reply = () => ({ status: 403, json: { code: 'READ_ONLY_KEY' } });
  assert.match((await hook('start')).systemMessage, /read-only/);
  assert.equal(await hook('start'), null);
  reply = () => ({ status: 401 });
  assert.match((await hook('start')).systemMessage, /HTTP 401/);
});

test('a hanging server is cut off', async () => {
  reply = () => null;
  const t = Date.now();
  assert.match((await hook('start')).systemMessage, /could not read the inbox/);
  assert.ok(Date.now() - t < 4000);
});

test('end sends what is left and cleans up', async () => {
  await useTool();
  await hook('end');
  assert.equal(seen.length, 1);
  assert.deepEqual(fs.readdirSync(path.join(data, 'sessions')), []);
});

test('an address that drops packets does not hold the hook past its request timeout', async () => {
  const t = Date.now();
  const out = await hook('start', {}, { BRAINBOX_AGENTS_URL: 'https://10.255.255.1' });
  assert.match(out.systemMessage, /could not read the inbox/);
  assert.ok(Date.now() - t < 4000);
});

test('prompts cannot lift the hourly cap, and messages between sessions do not count as prompts', async () => {
  let n = 0;
  reply = () => ({ json: { messages: [msg(`ask${++n}`, 'ask')] } });
  let continued = 0;
  for (let i = 0; i < 5; i++) {
    await hook('prompt', { prompt: 'scheduled check' });
    for (let j = 0; j < 4; j++) if (await hook('stop')) continued++;
  }
  assert.equal(continued, 10);
  await hook('end');
  await hook('start');
  assert.equal(await hook('stop'), null);
  fs.rmSync(path.join(data, 'sessions/s1.json'));
  for (let j = 0; j < 3; j++) assert.ok(await hook('stop'));
  await hook('prompt', { prompt: '<teammate-message from="x">hi</teammate-message>' });
  assert.equal(await hook('stop'), null);
});

test('every field from another agent is shortened, and malformed messages are dropped', async () => {
  const big = 'x'.repeat(100_000);
  const bad = { ...msg(big, 'ask') };
  box({ messageId: 'm1', threadId: big, kind: 'ask', from: { agentId: big, name: big, person: { name: big } }, text: { a: big } }, bad, null);
  const text = (await hook('start')).hookSpecificOutput.additionalContext;
  assert.match(text, /Unread messages \(1\)/);
  assert.ok(text.length < 5000);
});

test('a long log goes out one batch per turn', async () => {
  fs.mkdirSync(path.join(data, 'sessions'));
  fs.writeFileSync(path.join(data, 'sessions/s1.log'), '{"tool":"Bash","status":"ok"}\n'.repeat(250));
  for (let i = 0; i < 4; i++) await hook('stop');
  assert.deepEqual(sent().map((r) => r.body.events.length), [100, 100, 50]);
});

test('address adds the session and keeps the arguments', async () => {
  const out = await hook('address', { tool_input: { text: 'hi', session: 'guess' } });
  assert.deepEqual(out.hookSpecificOutput.updatedInput, {
    text: 'hi',
    session: 's1',
    app: 'claude-code',
    agentName: 'repo',
  });
  assert.equal(out.hookSpecificOutput.permissionDecision, undefined);
});

test('no project means no requests', async () => {
  assert.equal(await hook('start', {}, { BRAINBOX_AGENTS_PROJECT: '' }), null);
  assert.equal(seen.length, 0);
});

test('the key is required and never sent over plain http', async () => {
  assert.match((await hook('start', {}, { BRAINBOX_API_KEY: '' })).systemMessage, /BRAINBOX_API_KEY is not set/);
  assert.match((await hook('start', {}, { BRAINBOX_AGENTS_URL: 'http://example.com' })).systemMessage, /must be https/);
  assert.equal(seen.length, 0);
});
