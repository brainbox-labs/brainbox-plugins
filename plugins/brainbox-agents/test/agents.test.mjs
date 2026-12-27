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
  assert.equal(seen[0].url, '/api/agents/projects/p1/inbox?session=s1');
});

test('activity carries tool, status and time only', async () => {
  await useTool();
  await useTool('Edit', 'PostToolUseFailure');
  await useTool('mcp__plugin_brainbox-agents_agents__check_inbox');
  await hook('stop');
  assert.doesNotMatch(JSON.stringify(seen), /SECRET/);
  assert.deepEqual(seen[0].body.events.map(({ at, ...e }) => e), [
    { tool: 'Bash', status: 'ok' },
    { tool: 'Edit', status: 'error' },
  ]);
  assert.equal(seen[0].body.session, 's1');
});

test('stop asks for record_work once, and not when recorded or already continuing', async () => {
  reply = () => ({ json: { toolCalls: 3, workRecorded: false } });
  await useTool();
  assert.equal(await hook('stop', { stop_hook_active: true }), null);
  await useTool();
  assert.match((await hook('stop')).hookSpecificOutput.additionalContext, /record_work/);
  await useTool();
  assert.equal(await hook('stop'), null);
  reply = () => ({ json: { toolCalls: 90, workRecorded: true } });
  await useTool();
  assert.equal(await hook('stop'), null);
});

test('a failing server keeps the log for the next turn', async () => {
  reply = () => ({ status: 500 });
  await useTool();
  assert.equal(await hook('stop'), null);
  reply = () => ({ json: {} });
  await hook('stop');
  assert.equal(seen[1].body.events.length, 1);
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

test('the login token goes only to the server that issued it', async () => {
  fs.mkdirSync(path.join(data, '.brainbox'));
  const login = (apiUrl) =>
    fs.writeFileSync(path.join(data, '.brainbox/credentials.json'), JSON.stringify({ apiUrl, accessToken: 'tok' }));
  login('https://example.com');
  assert.deepEqual(await hook('headers', {}, { BRAINBOX_API_KEY: '' }), {});
  login(base);
  assert.deepEqual(await hook('headers', {}, { BRAINBOX_API_KEY: '' }), { Authorization: 'Bearer tok' });
  assert.deepEqual(await hook('headers', {}, { BRAINBOX_AGENTS_URL: 'http://example.com' }), {});
});
