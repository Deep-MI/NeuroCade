import { useState } from 'react';
import { Brush, Download, Eraser, MousePointer2, Pencil, Plus, Undo2, X } from 'lucide-react';

import { isSegmentationLayer, type SegmentationVolumeLayer, type Volume } from '../types';
import type { DrawingOptions, DrawingSession } from './nativeDrawing';
import { DrawingLabelControl, EditableSliderValue } from './LayerControls';
import type { DrawingLabelOption } from './useNativeDrawingSession';

interface DrawingToolsPanelProps {
  intensityLayers: Volume[];
  segmentationLayers: Volume[];
  canAddLayers: boolean;
  drawingSession: DrawingSession;
  drawingLabels: DrawingLabelOption[];
  canUndo: boolean;
  onUpdateDrawingOptions: (updates: Partial<DrawingOptions>) => void;
  onBeginBlankDrawing: () => void;
  onBeginDrawingFromSegmentation: (source: SegmentationVolumeLayer) => void;
  onDrawUndo: () => void;
  onSaveDrawing: () => void;
  onCloseDrawing: () => void;
  unsavedStrokes: number;
}

const LUT_NAMES: Record<DrawingOptions['lut'], string> = { binary: 'Binary', freesurfer: 'FreeSurfer' };

function formatRoundedSliderValue(value: number): string {
  return String(Math.round(value));
}

export function DrawingToolsPanel({
  intensityLayers,
  segmentationLayers,
  canAddLayers,
  drawingSession,
  drawingLabels,
  canUndo,
  onUpdateDrawingOptions,
  onBeginBlankDrawing,
  onBeginDrawingFromSegmentation,
  onDrawUndo,
  onSaveDrawing,
  onCloseDrawing,
  unsavedStrokes,
}: DrawingToolsPanelProps) {
  const [drawingMenuOpen, setDrawingMenuOpen] = useState(false);
  const segmentationSources = segmentationLayers.filter(isSegmentationLayer);

  return (
    <section className="nc-viewer-layer-section">
      <div className="nc-viewer-layer-section-header">
        <span>Voxel edit</span>
        <div className="relative">
          <button
            type="button"
            className="nc-btn nc-icon-btn !border-0"
            onClick={() => setDrawingMenuOpen((open) => !open)}
            title="Start voxel editing"
            aria-label="Start voxel editing"
            aria-expanded={drawingMenuOpen}
            disabled={!canAddLayers}
          >
            <Plus size={13} />
          </button>
          {drawingMenuOpen && (
            <button
              type="button"
              aria-hidden="true"
              tabIndex={-1}
              className="fixed inset-0 z-10 cursor-default"
              onClick={() => setDrawingMenuOpen(false)}
            />
          )}
          {drawingMenuOpen && (
            <div className="nc-viewer-drawing-menu" role="menu">
              <button
                type="button"
                role="menuitem"
                className="nc-viewer-drawing-menu-item"
                onClick={() => { setDrawingMenuOpen(false); onBeginBlankDrawing(); }}
                disabled={intensityLayers.length === 0}
                title={intensityLayers.length === 0 ? 'Load an intensity volume first' : 'Empty drawing matching the active volume'}
              >
                New label volume
              </button>
              <div className="nc-viewer-drawing-menu-label">Edit segmentation</div>
              {segmentationSources.length === 0 ? (
                <div className="nc-viewer-drawing-menu-empty">No segmentations loaded</div>
              ) : (
                segmentationSources.map((segmentation) => (
                  <button
                    key={segmentation.id}
                    type="button"
                    role="menuitem"
                    className="nc-viewer-drawing-menu-item truncate"
                    onClick={() => { setDrawingMenuOpen(false); onBeginDrawingFromSegmentation(segmentation); }}
                    title={`Edit a copy of ${segmentation.name}`}
                  >
                    {segmentation.name}
                  </button>
                ))
              )}
            </div>
          )}
        </div>
      </div>

      {drawingSession.error && (
        <div role="alert" className="nc-viewer-drawing-error">{drawingSession.error}</div>
      )}

      {!drawingSession.active ? (
        <div className="nc-viewer-empty-layer">No active label edit</div>
      ) : (
        <div className="nc-viewer-layer-list">
          <div className="nc-viewer-layer-row">
            <span className="nc-viewer-layer-visibility text-[var(--nc-accent)]" aria-hidden="true">
              <Pencil size={13} />
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-[var(--nc-tx)]" title={drawingSession.source?.name ?? 'New label volume'}>
                {drawingSession.source?.name ?? 'New label volume'}
              </div>
              <div className="nc-mono truncate text-[11px] text-[var(--nc-tx-dim)]">
                {unsavedStrokes > 0 ? `${unsavedStrokes} unsaved ${unsavedStrokes === 1 ? 'stroke' : 'strokes'}` : 'No unsaved changes'}
              </div>
            </div>
          </div>

          <div className="nc-viewer-drawing-controls px-2 pb-2 pt-1 space-y-1.5">
            <div className="nc-viewer-drawing-button-row grid-cols-3" role="group" aria-label="Drawing tool">
              {([
                ['navigate', MousePointer2, 'Navigate', 'Navigate without painting'],
                ['paint', Brush, 'Paint', 'Paint the selected label'],
                ['erase', Eraser, 'Erase', 'Erase labels with the current brush'],
              ] as const).map(([tool, Icon, label, title]) => (
                <button
                  key={tool}
                  type="button"
                  className={`nc-btn nc-viewer-drawing-button ${drawingSession.tool === tool ? 'nc-btn-active' : ''}`}
                  onClick={() => onUpdateDrawingOptions({ tool })}
                  title={title}
                  aria-label={label}
                  aria-pressed={drawingSession.tool === tool}
                  data-testid={tool === 'paint' ? 'viewer-drawing-paint' : undefined}
                >
                  <Icon size={11} className="shrink-0" />
                  <span className="nc-viewer-drawing-button-label">{label}</span>
                </button>
              ))}
            </div>

            <div className="flex items-center gap-2">
              <span className="nc-mono w-12 shrink-0 text-[11px] text-[var(--nc-tx-dim)]">File</span>
              <input
                type="text"
                value={drawingSession.filename}
                onChange={(event) => onUpdateDrawingOptions({ filename: event.currentTarget.value })}
                className="nc-viewer-layer-select nc-mono min-w-0 flex-1"
                aria-label="Drawing filename"
                title="Saved under this name; a number is added if it is taken"
              />
            </div>

            <div className="flex items-center gap-2">
              <span className="nc-mono w-12 shrink-0 text-[11px] text-[var(--nc-tx-dim)]">Opacity</span>
              <input
                type="range"
                min="0"
                max="1"
                step="0.01"
                value={drawingSession.opacity}
                onChange={(event) => onUpdateDrawingOptions({ opacity: Number(event.currentTarget.value) })}
                className="nc-viewer-layer-slider"
                aria-label="Drawing opacity"
              />
              <EditableSliderValue
                value={Math.round(drawingSession.opacity * 100)}
                min={0}
                max={100}
                step={1}
                ariaLabel="Drawing opacity value"
                onCommit={(percent) => onUpdateDrawingOptions({ opacity: percent / 100 })}
                format={formatRoundedSliderValue}
              />
            </div>

            {drawingSession.tool !== 'navigate' && (
              <div className="flex items-center gap-2">
                <span className="nc-mono w-12 shrink-0 text-[11px] text-[var(--nc-tx-dim)]">Brush</span>
                <input
                  type="range"
                  min={1}
                  max={10}
                  step={1}
                  value={drawingSession.brushSize}
                  onChange={(event) => onUpdateDrawingOptions({ brushSize: Number(event.currentTarget.value) })}
                  className="nc-viewer-layer-slider"
                  aria-label="Drawing brush size"
                />
                <EditableSliderValue
                  value={drawingSession.brushSize}
                  min={1}
                  max={10}
                  step={1}
                  ariaLabel="Drawing brush size value"
                  onCommit={(brushSize) => onUpdateDrawingOptions({ brushSize: Math.round(brushSize) })}
                  format={formatRoundedSliderValue}
                />
              </div>
            )}

            {drawingSession.tool === 'paint' && (
              <>
                <div className="flex items-center gap-2">
                  <span className="nc-mono w-12 shrink-0 text-[11px] text-[var(--nc-tx-dim)]">LUT</span>
                  <select
                    className="nc-viewer-layer-select nc-mono min-w-0 flex-1"
                    value={drawingSession.lut}
                    onChange={(event) => onUpdateDrawingOptions({
                      lut: event.currentTarget.value as DrawingOptions['lut'],
                      penValue: 1,
                    })}
                    aria-label="Drawing color table"
                  >
                    <option value="binary">{LUT_NAMES.binary}</option>
                    <option value="freesurfer">{LUT_NAMES.freesurfer}</option>
                  </select>
                </div>
                {drawingSession.lut === 'freesurfer' && (
                  <div className="nc-mono pl-14 text-[10px] text-[var(--nc-tx-dim)]">
                    Labels 1–255 only; cortical parcellation labels (1000+) cannot be drawn.
                  </div>
                )}
                <div className="flex items-start gap-2">
                  <span className="nc-mono w-12 shrink-0 pt-[3px] text-[11px] text-[var(--nc-tx-dim)]">Label</span>
                  <DrawingLabelControl
                    labels={drawingLabels}
                    value={drawingSession.penValue}
                    tableName={LUT_NAMES[drawingSession.lut]}
                    onChange={(penValue) => onUpdateDrawingOptions({ penValue })}
                  />
                </div>
                <div className="flex flex-wrap gap-x-3 gap-y-1 pl-14">
                  <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--nc-tx-dim)]">
                    <input
                      type="checkbox"
                      checked={drawingSession.fillOutline}
                      onChange={(event) => onUpdateDrawingOptions({ fillOutline: event.currentTarget.checked })}
                    />
                    <span>Fill outline</span>
                  </label>
                  <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--nc-tx-dim)]">
                    <input
                      type="checkbox"
                      checked={drawingSession.overwrite}
                      onChange={(event) => onUpdateDrawingOptions({ overwrite: event.currentTarget.checked })}
                    />
                    <span>Replace labels</span>
                  </label>
                </div>
              </>
            )}

            <div className="nc-viewer-drawing-button-row grid-cols-3 pt-0.5">
              <button type="button" className="nc-btn nc-viewer-drawing-button" onClick={onDrawUndo} disabled={!canUndo} title="Undo last drawing change" aria-label="Undo">
                <Undo2 size={11} className="shrink-0" />
                <span className="nc-viewer-drawing-button-label">Undo</span>
              </button>
              <button type="button" className="nc-btn nc-viewer-drawing-button" onClick={onSaveDrawing} title="Save as a segmentation in this case" aria-label="Save">
                <Download size={11} className="shrink-0" />
                <span className="nc-viewer-drawing-button-label">Save</span>
              </button>
              <button
                type="button"
                className="nc-btn nc-viewer-drawing-button"
                onClick={onCloseDrawing}
                title={unsavedStrokes > 0 ? 'Close; asks before discarding unsaved strokes' : 'Close the label edit'}
                aria-label="Close"
              >
                <X size={11} className="shrink-0" />
                <span className="nc-viewer-drawing-button-label">Close</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
