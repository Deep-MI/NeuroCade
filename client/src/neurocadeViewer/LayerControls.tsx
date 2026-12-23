import React, { useCallback, useEffect, useRef, useState } from 'react';

import type { Volume } from '../types';
import type { DrawingLabelOption } from './useNativeDrawingSession';
import { clampOpacity, parseEditableSliderValue } from './layerDisplay';
import { resolveDrawingLabel } from './nativeDrawingHelpers';

function formatRoundedSliderValue(value: number): string {
  return String(Math.round(value));
}

interface EditableSliderValueProps {
  value: number;
  min: number;
  max: number;
  step: number;
  ariaLabel: string;
  disabled?: boolean;
  constrainToSliderRange?: boolean;
  onCommit: (value: number) => void;
  format?: (value: number) => string;
}

export const EditableSliderValue = React.memo(function EditableSliderValue({
  value,
  min,
  max,
  step,
  ariaLabel,
  disabled = false,
  constrainToSliderRange = true,
  onCommit,
  format = String,
}: EditableSliderValueProps) {
  const editingRef = useRef(false);
  const [draft, setDraft] = useState(() => format(value));

  useEffect(() => {
    if (!editingRef.current) setDraft(format(value));
  }, [format, value]);

  const commit = (text: string) => {
    editingRef.current = false;
    const next = parseEditableSliderValue(text, min, max, constrainToSliderRange);
    if (next === null) {
      setDraft(format(value));
      return;
    }
    setDraft(format(next));
    onCommit(next);
  };

  return (
    <input
      type="number"
      min={constrainToSliderRange ? min : undefined}
      max={constrainToSliderRange ? max : undefined}
      step={step}
      value={draft}
      disabled={disabled}
      onChange={(event) => setDraft(event.currentTarget.value)}
      onFocus={(event) => {
        editingRef.current = true;
        event.currentTarget.select();
      }}
      onBlur={(event) => commit(event.currentTarget.value)}
      onKeyDown={(event) => {
        if (event.key === 'Enter') event.currentTarget.blur();
      }}
      className="nc-viewer-slider-value nc-mono"
      aria-label={ariaLabel}
      title={constrainToSliderRange
        ? 'Click to type a value'
        : 'Click to type any finite value; the slider range stays unchanged'}
    />
  );
});

interface LayerOpacityControlProps {
  volume: Volume;
  defaultOpacity: number;
  onPreview: (id: string, opacity: number) => void;
  onCommit: (id: string, opacity: number) => void;
}

export const LayerOpacityControl = React.memo(function LayerOpacityControl({
  volume,
  defaultOpacity,
  onPreview,
  onCommit,
}: LayerOpacityControlProps) {
  const committedOpacity = clampOpacity(volume.opacity, defaultOpacity);
  const [draftOpacity, setDraftOpacity] = useState(committedOpacity);
  const draftOpacityRef = useRef(committedOpacity);
  const committedOpacityRef = useRef(committedOpacity);

  useEffect(() => {
    committedOpacityRef.current = committedOpacity;
    draftOpacityRef.current = committedOpacity;
    setDraftOpacity(committedOpacity);
  }, [committedOpacity]);

  const preview = useCallback((value: number) => {
    const next = clampOpacity(value, defaultOpacity);
    draftOpacityRef.current = next;
    setDraftOpacity(next);
    onPreview(volume.id, next);
  }, [defaultOpacity, onPreview, volume.id]);

  const commit = useCallback(() => {
    const next = draftOpacityRef.current;
    if (Math.abs(next - committedOpacityRef.current) < 0.0001) return;
    committedOpacityRef.current = next;
    onCommit(volume.id, next);
  }, [onCommit, volume.id]);

  return (
    <>
      <input
        type="range"
        min="0"
        max="1"
        step="0.01"
        value={draftOpacity}
        onChange={(event) => preview(Number(event.currentTarget.value))}
        onPointerUp={commit}
        onKeyUp={commit}
        onBlur={commit}
        className="nc-viewer-layer-slider"
        aria-label={`${volume.name} opacity`}
        data-testid="viewer-layer-opacity"
      />
      <EditableSliderValue
        value={Math.round(draftOpacity * 100)}
        min={0}
        max={100}
        step={1}
        ariaLabel={`${volume.name} opacity value`}
        onCommit={(percent) => {
          preview(percent / 100);
          commit();
        }}
        format={formatRoundedSliderValue}
      />
    </>
  );
});

interface DrawingLabelControlProps {
  labels: DrawingLabelOption[];
  value: number;
  tableName: string;
  disabled?: boolean;
  onChange: (value: number) => void;
}

function drawingLabelText(label: DrawingLabelOption | undefined, value: number): string {
  return label ? `${label.value} · ${label.name}` : String(value);
}

export const DrawingLabelControl = React.memo(function DrawingLabelControl({
  labels,
  value,
  tableName,
  disabled = false,
  onChange,
}: DrawingLabelControlProps) {
  const selected = labels.find((label) => label.value === value);
  const selectedText = drawingLabelText(selected, value);
  const [draft, setDraft] = useState(selectedText);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    setDraft(selectedText);
    setProblem(null);
  }, [selectedText]);

  // Typing only edits the text, so multi-digit numbers and whole names can be
  // entered. The label is applied on Enter, on leaving the field, or when a
  // suggestion is picked; one missing from the colour table is reported, since
  // it would paint nothing visible, and text matching several names asks for
  // more. Empty text reverts to the current label.
  const commit = (text: string) => {
    const resolved = resolveDrawingLabel(text, labels, tableName);
    if (resolved === null) {
      setDraft(selectedText);
      setProblem(null);
    } else if ('error' in resolved) {
      setProblem(resolved.error);
    } else {
      setProblem(null);
      if (resolved.value === value) setDraft(selectedText);
      else onChange(resolved.value);
    }
  };

  const optionTexts = labels.map((label) => drawingLabelText(label, label.value));

  return (
    <div className="min-w-0 flex-1">
      <div className="flex min-w-0 items-center gap-2">
        <span
          className="h-3 w-3 shrink-0 rounded-sm border border-[var(--nc-border)]"
          style={{ backgroundColor: selected?.color ?? 'transparent' }}
          aria-hidden="true"
        />
        <input
          type="text"
          list="viewer-drawing-label-options"
          value={draft}
          disabled={disabled}
          onChange={(event) => {
            const text = event.currentTarget.value;
            setDraft(text);
            setProblem(null);
            // A suggestion picked from the list arrives as its full text.
            if (optionTexts.includes(text)) commit(text);
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commit(draft);
            } else if (event.key === 'Escape') {
              setDraft(selectedText);
              setProblem(null);
            }
          }}
          onFocus={(event) => event.currentTarget.select()}
          onBlur={() => {
            if (draft !== selectedText) commit(draft);
          }}
          className={`nc-viewer-layer-select nc-mono min-w-0 flex-1 ${problem ? '!border-[var(--nc-danger)]' : ''}`}
          aria-label="Drawing label"
          aria-invalid={problem ? true : undefined}
          placeholder="Label name or number"
        />
        <datalist id="viewer-drawing-label-options">
          {labels.map((label) => (
            <option key={label.value} value={drawingLabelText(label, label.value)} />
          ))}
        </datalist>
      </div>
      {problem && <div role="alert" className="mt-1 text-[10px] text-[var(--nc-danger)]">{problem}</div>}
    </div>
  );
});

interface CurvatureThresholdControlProps {
  label: 'Green' | 'Red';
  ariaLabel: string;
  value: number;
  onCommit: (value: number) => void;
}

export const CurvatureThresholdControl = React.memo(function CurvatureThresholdControl({
  label,
  ariaLabel,
  value,
  onCommit,
}: CurvatureThresholdControlProps) {
  const [draft, setDraft] = useState(String(value));

  useEffect(() => {
    setDraft(String(value));
  }, [value]);

  const commit = () => {
    const parsed = Number(draft);
    const valid = Number.isFinite(parsed) && (label === 'Green' ? parsed < 0 : parsed > 0);
    if (!valid) {
      setDraft(String(value));
      return;
    }
    onCommit(parsed);
  };

  return (
    <div className="flex items-center gap-2">
      <span className={`nc-mono w-12 shrink-0 text-[11px] ${label === 'Green' ? 'text-green-400' : 'text-red-400'}`}>{label}</span>
      <input
        type="number"
        step={0.01}
        value={draft}
        onChange={(event) => setDraft(event.currentTarget.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            commit();
            event.currentTarget.blur();
          }
        }}
        className="nc-viewer-layer-select nc-mono min-w-0 flex-1"
        aria-label={ariaLabel}
      />
    </div>
  );
});
