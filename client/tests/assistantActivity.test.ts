import assert from 'node:assert/strict';
import test from 'node:test';

import {
    assistantActivityMessage,
    assistantActivityProgress,
    formatTimeLeft,
} from '../src/components/assistantActivity.js';

void test('describes blocking synchronous workflows with their device', () => {
    assert.equal(
        assistantActivityMessage(
            {
                kind: 'workflow',
                label: 'SynthSeg',
                blocking: true,
                mode: 'synchronous',
                device: 'cpu',
            },
            true,
            'Assistant is thinking',
        ),
        'Running SynthSeg on CPU — assistant is waiting…',
    );
});

void test('distinguishes background handoff from a disconnected assistant stream', () => {
    assert.equal(
        assistantActivityMessage(
            { kind: 'workflow', label: 'FastSurfer', blocking: false, mode: 'background' },
            false,
            'Assistant is thinking',
        ),
        'FastSurfer is continuing in the background…',
    );
    assert.equal(
        assistantActivityMessage(null, false, 'Assistant is thinking'),
        'Live updates disconnected — assistant is still working…',
    );
});

void test('describes image download progress and exposes a bounded fraction', () => {
    const activity = {
        kind: 'image' as const,
        label: 'vnmd/freesurfer_8.2.0:20260818',
        blocking: true,
        phase: 'downloading' as const,
        progress: 0.625,
        current_bytes: 5 * 1024 ** 3,
        total_bytes: 8 * 1024 ** 3,
    };
    assert.equal(
        assistantActivityMessage(activity, true, 'Assistant is thinking'),
        'Downloading vnmd/freesurfer_8.2.0:20260818 — 5.0 GiB / 8.0 GiB (63%)…',
    );
    assert.equal(assistantActivityProgress(activity), 0.625);
    assert.equal(assistantActivityProgress({ ...activity, progress: 2 }), 1);
});

void test('uses indeterminate progress for preparation and reports a live heartbeat', () => {
    const activity = {
        kind: 'image' as const,
        label: 'vnmd/freesurfer:8.2',
        blocking: true,
        phase: 'preparing' as const,
        progress: 0.9,
        stalled_seconds: 45,
        process_active: true,
    };
    assert.equal(
        assistantActivityMessage(activity, true, 'Assistant is thinking'),
        'Preparing vnmd/freesurfer:8.2… No progress update for 45s; the container runtime is still active.',
    );
    assert.equal(assistantActivityProgress(activity), null);
});


void test('describes platform resolution without claiming a download percentage', () => {
    const activity = { kind: 'image' as const, label: 'FreeSurfer', blocking: true, phase: 'resolving_platform' as const };
    assert.equal(assistantActivityMessage(activity, true, ''), 'Checking available image platforms for FreeSurfer…');
    assert.equal(assistantActivityProgress(activity), null);
});

void test('adds transfer speed and time left to download progress', () => {
    const activity = {
        kind: 'image' as const,
        label: 'FastSurfer',
        blocking: true,
        phase: 'downloading' as const,
        progress: 0.5,
        current_bytes: 1024 ** 3,
        total_bytes: 2 * 1024 ** 3,
        bytes_per_second: 12 * 1024 ** 2,
        eta_seconds: 85,
    };
    assert.equal(
        assistantActivityMessage(activity, true, ''),
        'Downloading FastSurfer — 1.0 GiB / 2.0 GiB (50%) · 12 MiB/s · 1 min left…',
    );
    assert.equal(
        assistantActivityMessage({ ...activity, eta_seconds: null }, true, ''),
        'Downloading FastSurfer — 1.0 GiB / 2.0 GiB (50%) · 12 MiB/s…',
    );
});

void test('explains an interrupted download that continues from received bytes', () => {
    assert.equal(
        assistantActivityMessage(
            {
                kind: 'image',
                label: 'FastSurfer',
                blocking: true,
                phase: 'retrying',
                current_bytes: 512 * 1024 ** 2,
                attempt: 2,
                attempts: 4,
            },
            true,
            '',
        ),
        'Download of FastSurfer was interrupted; continuing from 512 MiB (attempt 2 of 4)…',
    );
});

void test('formats time left in seconds, minutes and hours', () => {
    assert.equal(formatTimeLeft(0.2), '1 s left');
    assert.equal(formatTimeLeft(42), '42 s left');
    assert.equal(formatTimeLeft(150), '3 min left');
    assert.equal(formatTimeLeft(3600), '1 h left');
    assert.equal(formatTimeLeft(5400), '1 h 30 min left');
});

void test('shows received bytes when the total size is not known yet', () => {
    assert.equal(
        assistantActivityMessage(
            {
                kind: 'image',
                label: 'FastSurfer',
                blocking: true,
                phase: 'downloading',
                current_bytes: 300 * 1024 ** 2,
                bytes_per_second: 5 * 1024 ** 2,
            },
            true,
            '',
        ),
        'Downloading FastSurfer — 300 MiB · 5.0 MiB/s…',
    );
    assert.equal(
        assistantActivityMessage({ kind: 'image', label: 'FastSurfer', blocking: true, phase: 'converting' }, true, ''),
        'Converting FastSurfer for Apptainer…',
    );
});
