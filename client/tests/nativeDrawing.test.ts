import assert from 'node:assert/strict';
import test from 'node:test';

import type { SegmentationVolumeLayer } from '../src/types.js';
import {
  discardDrawingPrompt,
  drawableColorMap,
  drawingSourceFromSegmentation,
  filenameForBlankDrawing,
  filenameForSegmentationDrawing,
  makeDrawingFilename,
  resolveDrawingLabel,
} from '../src/neurocadeViewer/nativeDrawingHelpers.js';

void test('makeDrawingFilename keeps .nii and normalizes other extensions', () => {
  assert.equal(makeDrawingFilename('seg.nii'), 'seg.nii');
  assert.equal(makeDrawingFilename('SEG.NII'), 'SEG.NII');
  assert.equal(makeDrawingFilename('seg.nii.gz'), 'seg.nii');
  assert.equal(makeDrawingFilename('seg.mgz'), 'seg.nii');
  assert.equal(makeDrawingFilename('seg.mgh'), 'seg.nii');
  assert.equal(makeDrawingFilename('seg'), 'seg.nii');
  assert.equal(makeDrawingFilename('  '), 'drawing.nii');
  assert.equal(makeDrawingFilename('  trimmed  '), 'trimmed.nii');
});

void test('filenameForSegmentationDrawing derives a drawing- prefixed .nii name', () => {
  const source = { filename: 'aseg.mgz', name: 'aseg' } as SegmentationVolumeLayer;
  assert.equal(filenameForSegmentationDrawing(source), 'drawing-aseg.nii');
});

void test('drawingSourceFromSegmentation carries colormap and identity fields', () => {
  const layer = {
    id: 'layer-1',
    artifactId: 'art-1',
    name: 'aseg',
    filename: 'aseg.mgz',
    url: '/aseg.mgz',
    lut: 'freesurfer',
    colormap: 'freesurfer',
  } as SegmentationVolumeLayer;
  assert.deepEqual(drawingSourceFromSegmentation(layer), {
    layerId: 'layer-1',
    artifactId: 'art-1',
    name: 'aseg',
    filename: 'aseg.mgz',
    url: '/aseg.mgz',
    lut: 'freesurfer',
    colormap: 'freesurfer',
  });
});

void test('new label volumes are named after the volume they are drawn on', () => {
  assert.equal(filenameForBlankDrawing('t1-rms.nii.gz'), 'labels-t1-rms.nii');
  assert.equal(filenameForBlankDrawing('orig.mgz'), 'labels-orig.nii');
  assert.equal(filenameForBlankDrawing(undefined), 'labels.nii');
  assert.equal(filenameForBlankDrawing('  '), 'labels.nii');
});

void test('drawing colour tables keep only the 0..255 labels NiiVue can draw', () => {
  const freesurferLike = {
    R: [0, 245, 220, 25], G: [0, 245, 20, 5], B: [0, 245, 10, 25], A: [0, 255, 255, 255],
    I: [0, 2, 1028, 2035], labels: ['Unknown', 'Left-Cerebral-White-Matter', 'ctx-lh-precentral', 'ctx-rh-insula'],
  };
  const drawable = drawableColorMap(freesurferLike);
  assert.deepEqual(drawable.I, [0, 2]);
  assert.deepEqual(drawable.labels, ['Unknown', 'Left-Cerebral-White-Matter']);
  assert.deepEqual(drawable.R, [0, 245]);
  assert.deepEqual(drawable.A, [0, 255]);
  const binary = { R: [0, 255], G: [0, 120], B: [0, 0], A: [0, 255], I: [0, 1], labels: ['Background', 'Structure'] };
  assert.equal(drawableColorMap(binary), binary, 'tables already in range are used as they are');
});

void test('typed labels must exist in the colour table', () => {
  const labels = [{ value: 1, name: 'Structure' }];
  assert.deepEqual(resolveDrawingLabel('1', labels, 'Binary'), { value: 1 });
  assert.deepEqual(resolveDrawingLabel('1 · Structure', labels, 'Binary'), { value: 1 });
  assert.deepEqual(resolveDrawingLabel('struct', labels, 'Binary'), { value: 1 });
  assert.deepEqual(resolveDrawingLabel('2', labels, 'Binary'), { error: 'Label 2 is not in the Binary colour table.' });
  assert.deepEqual(resolveDrawingLabel('300', labels, 'Binary'), { error: 'Label 300 is not in the Binary colour table.' });
  assert.deepEqual(resolveDrawingLabel('cortex', labels, 'Binary'), { error: 'No label named "cortex" in the Binary colour table.' });
  assert.equal(resolveDrawingLabel('  ', labels, 'Binary'), null);
  const freesurfer = [
    { value: 2, name: 'Left-Cerebral-White-Matter' },
    { value: 3, name: 'Left-Cerebral-Cortex' },
    { value: 41, name: 'Right-Cerebral-White-Matter' },
  ];
  assert.deepEqual(resolveDrawingLabel('right', freesurfer, 'FreeSurfer'), { value: 41 });
  assert.deepEqual(resolveDrawingLabel('left-cerebral-cortex', freesurfer, 'FreeSurfer'), { value: 3 });
  assert.deepEqual(resolveDrawingLabel('left', freesurfer, 'FreeSurfer'), {
    error: 'Matches 2 labels (Left-Cerebral-White-Matter, Left-Cerebral-Cortex); type more.',
  });
});

void test('discarding unsaved strokes asks with a count and the file name', () => {
  assert.equal(discardDrawingPrompt(1, 'labels-t1.nii'), 'Discard 1 unsaved stroke in labels-t1.nii?');
  assert.equal(discardDrawingPrompt(3, 'labels-t1.nii'), 'Discard 3 unsaved strokes in labels-t1.nii?');
});
