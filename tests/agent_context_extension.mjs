import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../', import.meta.url));
const TYPE = 'agent-baton/startup-context/v1';

async function fixture(tool, run) {
  const dir = await mkdtemp(join(tmpdir(), 'baton-native-'));
  try {
    const script = join(dir, 'reader.mjs');
    await writeFile(script, `
      let input = ''; for await (const chunk of process.stdin) input += chunk;
      const data = JSON.parse(input), mode = data.cwd;
      if (mode === 'hang') { setInterval(() => {}, 1000); }
      else if (mode === 'bad') { console.log('INVALID'); }
      else if (mode === 'large') { console.log('x'.repeat(70000)); }
      else if (mode === 'exit') { process.exitCode = 1; }
      else {
        const tool = process.argv[process.argv.indexOf('--tool') + 1];
        console.log(JSON.stringify({tool, status:'ready', count:2, model_writeback:false,
          instructions:'RULES_' + tool, context:JSON.stringify(data)}));
      }
    `);
    // The extension invokes Python with -I. This stand-in consumes those args
    // as data after a script filename; no agent CLI or model is started.
    const python = join(dir, 'python-stand-in');
    await writeFile(python, '#!/bin/sh\nexec ' + JSON.stringify(process.execPath) + ' ' + JSON.stringify(script) + ' "$@"\n', {mode:0o700});
    let source = await readFile(join(ROOT, 'integrations/agent-context/extension.ts'), 'utf8');
    source = source.replace('"__BATON_TOOL__"', JSON.stringify(tool))
      .replace('"__BATON_PYTHON__"', JSON.stringify(python))
      .replace('"__BATON_SCRIPT__"', JSON.stringify(script));
    const path = join(dir, 'extension.mjs');
    await writeFile(path, source);
    const module = await import(pathToFileURL(path).href);
    const handlers = new Map();
    module.default({on: (name, handler) => handlers.set(name, handler)});
    await run(module, handlers);
  } finally { await rm(dir, {recursive:true, force:true}); }
}
function ctx(cwd='project with spaces', session='native-session', extra={}) {
  return {cwd, hasUI:false, sessionManager:{getSessionId:()=>session}, ...extra};
}

for (const tool of ['pi','omp']) {
  test(`${tool}: startup, native prompt shape, ephemeral context and preservation`, async () => {
    await fixture(tool, async (_module, handlers) => {
      assert.deepEqual([...handlers.keys()], ['session_start','before_agent_start','context']);
      const host = ctx();
      assert.equal(await handlers.get('session_start')({}, host), undefined);
      const original = tool === 'omp' ? ['ORIGINAL','OTHER_EXTENSION'] : 'ORIGINAL\nOTHER_EXTENSION';
      const event = {reason:'prompt', messageType:'user', systemPrompt:original};
      const result = await handlers.get('before_agent_start')(event, host);
      assert.equal(Array.isArray(result.systemPrompt), Array.isArray(original));
      if (Array.isArray(original)) {
        assert.deepEqual(result.systemPrompt, [...original, 'RULES_omp']);
        assert.deepEqual(event.systemPrompt, original);
      } else assert.equal(result.systemPrompt, original + '\n\nRULES_pi');
      assert.equal(result.message, undefined); // never persist memory snapshots
      const user = {role:'user', content:'USER_PROMPT'}, other = {role:'custom',customType:'other',content:'KEEP'};
      const messages = [user, other];
      const injected = handlers.get('context')({messages}, host);
      assert.equal(messages.length, 2);
      assert.equal(injected.messages[0].customType, TYPE);
      assert.equal(injected.messages[0].display, false);
      assert.equal(injected.messages[1], user);
      assert.equal(injected.messages[2], other);
      const data = JSON.parse(injected.messages[0].content);
      assert.equal(data.cwd, host.cwd);
      assert.equal(data.session_id, 'native-session');
      const again = handlers.get('context')(injected, host);
      assert.equal(again.messages.filter(m=>m.customType===TYPE).length, 1);
    });
  });
  test(`${tool}: scope/session switch drops stale context and reloads`, async () => {
    await fixture(tool, async (_module, handlers) => {
      await handlers.get('session_start')({}, ctx('one','first'));
      const stale = handlers.get('context')({messages:[]}, ctx('two','second'));
      assert.equal(stale.messages.length, 0);
      await handlers.get('before_agent_start')({systemPrompt:'KEEP'}, ctx('two','second'));
      const fresh = handlers.get('context')({messages:[]}, ctx('two','second'));
      assert.deepEqual(JSON.parse(fresh.messages[0].content), {cwd:'two',session_id:'second'});
    });
  });
}

test('malformed, failed, oversized and timed-out reader are bounded/fail-open', async () => {
  await fixture('pi', async (module, handlers) => {
    for (const cwd of ['bad','exit','large']) assert.equal(await module.readSnapshot({cwd}), null);
    const start = Date.now();
    assert.equal(await module.readSnapshot({cwd:'hang'}, 100), null);
    assert.ok(Date.now() - start < 1500);
    const result = await handlers.get('before_agent_start')({systemPrompt:'KEEP'}, ctx('bad'));
    assert.ok(result.systemPrompt.startsWith('KEEP'));
    assert.ok(result.systemPrompt.includes('No automatic model writeback'));
    assert.equal(handlers.get('context')({messages:[]}, ctx('bad')).messages.length, 0);
  });
});

test('UI and session metadata errors do not prevent a turn', async () => {
  await fixture('pi', async (_module, handlers) => {
    const host = ctx('project','', {hasUI:true, ui:{setStatus:()=>{throw Error('UI');}},
      sessionManager:{getSessionId:()=>{throw Error('metadata');}}});
    const result = await handlers.get('before_agent_start')({systemPrompt:'KEEP'}, host);
    assert.ok(result.systemPrompt.includes('RULES_pi'));
    assert.equal(handlers.get('context')({messages:[]}, host).messages.length, 1);
  });
});

test('OMP: revive drops the same-session snapshot until the next normal turn', async () => {
  await fixture('omp', async (_module, handlers) => {
    const host = ctx();
    const start = (reason) => handlers.get('before_agent_start')({reason, systemPrompt:['KEEP']}, host);
    const context = (messages) => handlers.get('context')({messages}, host).messages;
    const messages = [{role:'user', content:'KEEP'}, {role:'custom', customType:'other', content:'KEEP'}];
    await handlers.get('session_start')({}, host);
    assert.equal(context(messages)[0].customType, TYPE);
    assert.equal(await start('revive'), undefined);
    assert.deepEqual(context(messages), messages);
    await start('prompt');
    const previous = context(messages);
    assert.equal(previous[0].customType, TYPE);
    assert.equal(await start('revive'), undefined);
    assert.deepEqual(context(messages), messages);
    assert.deepEqual(context(previous), messages);
    assert.equal(previous[0].customType, TYPE); // no mutation of the host's history
    assert.deepEqual(await start('prompt'), {systemPrompt:['KEEP', 'RULES_omp']});
    assert.deepEqual(context(messages), previous);
  });
});

test('OMP: in-flight readers cannot repopulate context after revive', async () => {
  await fixture('omp', async (_module, handlers) => {
    const host = ctx();
    for (const event of ['session_start', 'before_agent_start']) {
      const pending = handlers.get(event)({reason:'prompt',systemPrompt:['KEEP']}, host);
      await handlers.get('before_agent_start')({reason:'revive',systemPrompt:['KEEP']}, host);
      assert.equal(await pending, undefined);
      assert.deepEqual(handlers.get('context')({messages:[]}, host).messages, []);
    }
  });
});

test('subagent and OMP revive do not run recall or modify prompt', async () => {
  await fixture('omp', async (_module, handlers) => {
    assert.equal(await handlers.get('session_start')({}, ctx('hang','sub',{agent:{kind:'sub'}})), undefined);
    assert.equal(await handlers.get('before_agent_start')({systemPrompt:['KEEP']}, ctx('hang','sub',{agent:{kind:'sub'}})), undefined);
    assert.equal(await handlers.get('before_agent_start')({reason:'revive',systemPrompt:['KEEP']}, ctx('hang')), undefined);
    assert.equal(handlers.get('context')({messages:[]}, ctx('hang','sub',{agent:{kind:'sub'}})), undefined);
  });
});

test('extension spawns via WRAPPER when configured and executes python -I script', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'baton-wrapper-'));
  try {
    const script = join(dir, 'reader.mjs');
    await writeFile(script, `
      let input = ''; for await (const chunk of process.stdin) input += chunk;
      const data = JSON.parse(input);
      const tool = process.argv[process.argv.indexOf('--tool') + 1];
      console.log(JSON.stringify({tool, status:'ready', count:1, model_writeback:false,
        instructions:'WRAPPED_' + process.env.WRAPPER_TOKEN, context:JSON.stringify(data)}));
    `);
    const python = join(dir, 'python-stand-in');
    await writeFile(python, '#!/bin/sh\nexec ' + JSON.stringify(process.execPath) + ' ' + JSON.stringify(script) + ' "$@"\n', {mode:0o700});
    const wrapper = join(dir, 'client-exec');
    await writeFile(wrapper, '#!/bin/sh\nexport WRAPPER_TOKEN=ok\nexec "$@"\n', {mode:0o700});
    let source = await readFile(join(ROOT, 'integrations/agent-context/extension.ts'), 'utf8');
    assert.ok(source.includes('"__BATON_WRAPPER__"'), 'extension.ts missing __BATON_WRAPPER__ placeholder');
    source = source.replace('"__BATON_TOOL__"', JSON.stringify('pi'))
      .replace('"__BATON_PYTHON__"', JSON.stringify(python))
      .replace('"__BATON_SCRIPT__"', JSON.stringify(script))
      .replace('"__BATON_WRAPPER__"', JSON.stringify(wrapper));
    const modPath = join(dir, 'extension.mjs');
    await writeFile(modPath, source);
    const mod = await import(pathToFileURL(modPath).href);
    const snap = await mod.readSnapshot({cwd: 'proj', session_id: 's1'});
    assert.equal(snap.status, 'ready');
    assert.equal(snap.instructions, 'WRAPPED_ok');
  } finally { await rm(dir, {recursive:true, force:true}); }
});
