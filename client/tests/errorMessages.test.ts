import assert from 'node:assert/strict';
import { test } from 'node:test';
import { analysisFailureMessage, condenseFailureDetail, decodeApiError, pacsErrorMessage } from '../src/utils/errorMessages.js';

void test('analysis guidance is selected by code, not English wording', () => {
  assert.match(analysisFailureMessage('Different wording', 'pacs_sequence_incompatible'), /Choose a native, noncontrast/);
  assert.doesNotMatch(analysisFailureMessage('PACS input sequence mentioned in another error'), /Choose a native/);
  assert.match(analysisFailureMessage('Changed file', 'pacs_provenance_invalid'), /Re-import/);
  assert.match(analysisFailureMessage(), /No further details/);
});

void test('PACS errors have actionable messages and a safe fallback', () => {
  assert.match(pacsErrorMessage('connection_failed'), /Check the connection/);
  assert.match(pacsErrorMessage('cleanup_failed'), /before retrying/);
  assert.doesNotMatch(pacsErrorMessage('arbitrary_internal_secret'), /arbitrary_internal_secret/);
});

void test('structured API errors preserve codes; legacy and validation responses remain readable', () => {
  assert.equal(decodeApiError({ detail: { code: 'pacs_sequence_incompatible', message: 'Unsupported input' } }, 'Fallback').code, 'pacs_sequence_incompatible');
  assert.equal(decodeApiError({ detail: 'Legacy message' }, 'Fallback').message, 'Legacy message');
  assert.equal(decodeApiError({ detail: [{ msg: 'Invalid input' }] }, 'Fallback').message, 'Fallback');
  assert.equal(decodeApiError(null, 'Fallback').message, 'Fallback');
});

void test('a failed run is summarized by its last meaningful line, not its whole error stream', () => {
  const warning = '[W1207 14:32:47.191894635 NNPACK.cpp:57] Could not initialize NNPACK! Reason: Unsupported hardware.';
  const stderr = [
    `\r  0%|          | 0/320 [00:00<?, ?batch/s]${warning}`,
    warning,
    'RuntimeError: CUDA out of memory',
    `\r 97%|█████████▋| 310/320 [09:17<00:20,  2.00s/batch]${warning}`,
    '...[truncated log of 143625 bytes]...',
  ].join('\n');

  assert.equal(condenseFailureDetail(stderr), 'RuntimeError: CUDA out of memory (full output above)');
  assert.equal(condenseFailureDetail(`${warning}\n 50%|#####| 160/320 [04:00<04:00,  1.50s/batch]`),
    'the tool stopped without an error message (see the output above)');
  assert.equal(condenseFailureDetail('Input file not found'), 'Input file not found');
  assert.equal(condenseFailureDetail('x'.repeat(400)).length, 300);
  assert.equal(analysisFailureMessage(stderr), 'Analysis could not complete: RuntimeError: CUDA out of memory (full output above)');
});
