import assert from 'node:assert/strict';
import test from 'node:test';

import { stepHistory, terminalInputState } from '../src/utils/terminalInput.js';

const ready = { caseId: 'case-1', runStatus: 'completed', isSubmitting: false, hasImages: true, isTerminalCommand: false };

void test('accepts a command only when the case is idle', () => {
  assert.deepEqual(terminalInputState(ready), { enabled: true, placeholder: 'Run a terminal command…', canStop: false });
  assert.equal(terminalInputState({ ...ready, runStatus: 'idle' }).enabled, true);
  assert.equal(terminalInputState({ ...ready, runStatus: 'failed' }).enabled, true);
});

void test('says in the field what is running, and only a running command can be stopped here', () => {
  for (const runStatus of ['queued', 'running']) {
    assert.deepEqual(terminalInputState({ ...ready, runStatus }), {
      enabled: false, placeholder: 'Analysis running…', canStop: false,
    });
    assert.deepEqual(terminalInputState({ ...ready, runStatus, isTerminalCommand: true }), {
      enabled: false, placeholder: 'Command running…', canStop: true,
    });
  }
});

void test('explains every other reason the field is unavailable', () => {
  assert.equal(terminalInputState({ ...ready, caseId: null }).placeholder, 'Open a case to run commands');
  assert.equal(terminalInputState({ ...ready, isSubmitting: true }).placeholder, 'Starting command…');
  assert.equal(terminalInputState({ ...ready, hasImages: false }).placeholder, 'No tool images are installed');
});

void test('arrow keys walk the command history and return to an empty line', () => {
  const history = ['ls', 'pwd', 'mri_info orig.mgz'];
  assert.equal(stepHistory(history, null, 'up'), 2);
  assert.equal(stepHistory(history, 2, 'up'), 1);
  assert.equal(stepHistory(history, 0, 'up'), 0);
  assert.equal(stepHistory(history, 1, 'down'), 2);
  assert.equal(stepHistory(history, 2, 'down'), null);
  assert.equal(stepHistory(history, null, 'down'), null);
  assert.equal(stepHistory([], null, 'up'), null);
});
