import type { SegmentationVolumeLayer, Volume } from '../types.js';
import type { NiivueColorMap } from '../utils/niivueInterop.js';

type DrawingTool = 'navigate' | 'paint' | 'erase';
export type DrawingLut = 'binary' | 'freesurfer';

export interface DrawingOptions {
  tool: DrawingTool;
  lut: DrawingLut;
  penValue: number;
  brushSize: number;
  fillOutline: boolean;
  overwrite: boolean;
  opacity: number;
  filename: string;
}

interface DrawingSource {
  layerId?: string;
  artifactId?: string;
  name: string;
  filename: string;
  url?: string;
  lut?: DrawingLut;
  colormap?: string;
}

export interface DrawingSession extends DrawingOptions {
  active: boolean;
  dirty: boolean;
  source?: DrawingSource;
  error?: string | null;
}

export const DEFAULT_DRAWING_OPTIONS: DrawingOptions = {
  tool: 'navigate',
  lut: 'binary',
  penValue: 1,
  brushSize: 1,
  fillOutline: false,
  overwrite: true,
  opacity: 0.8,
  filename: 'drawing.nii',
};

export function makeDrawingFilename(base: string): string {
  const trimmed = base.trim() || 'drawing';
  if (trimmed.toLowerCase().endsWith('.nii')) return trimmed;
  if (trimmed.toLowerCase().endsWith('.nii.gz')) return trimmed.slice(0, -3);
  return `${trimmed.replace(/\.(mgz|mgh)$/i, '')}.nii`;
}

export function filenameForSegmentationDrawing(source: Volume): string {
  return makeDrawingFilename(`drawing-${source.filename}`);
}

export function drawingSourceFromSegmentation(source: SegmentationVolumeLayer): DrawingSource {
  return {
    layerId: source.id,
    artifactId: source.artifactId,
    name: source.name,
    filename: source.filename,
    url: source.url,
    lut: source.lut,
    colormap: source.colormap,
  };
}

function volumeStem(name: string): string {
  return name.trim().replace(/\.(nii\.gz|nii|mgz|mgh)$/i, '');
}

/** Default name for a new label volume drawn over ``referenceName`` (the server keeps names unique). */
export function filenameForBlankDrawing(referenceName: string | undefined): string {
  const stem = referenceName ? volumeStem(referenceName) : '';
  return makeDrawingFilename(stem ? `labels-${stem}` : 'labels');
}

/**
 * NiiVue stores a drawing in 8 bits and accepts a drawing colour table only
 * when every label ID is within 0..255. FreeSurfer's table also lists the
 * cortical parcellation IDs (1000s, 2000s), so drop those for drawing.
 */
export function drawableColorMap(colorMap: NiivueColorMap): NiivueColorMap {
  const indices = colorMap.I ?? colorMap.R.map((_, index) => index);
  const keep = indices.flatMap((value, index) => (value >= 0 && value <= 255 ? [index] : []));
  if (keep.length === indices.length) return colorMap;
  const pick = <T,>(values: readonly T[] | undefined) => (values ? keep.map((index) => values[index]) : undefined);
  return {
    ...colorMap,
    R: keep.map((index) => colorMap.R[index]),
    G: keep.map((index) => colorMap.G[index]),
    B: keep.map((index) => colorMap.B[index]),
    A: pick(colorMap.A),
    I: keep.map((index) => indices[index]),
    labels: pick(colorMap.labels),
  } as NiivueColorMap;
}

export interface DrawingLabelChoice {
  value: number;
  name: string;
}

/**
 * Resolve what was typed into the label field: a number, "number · name", or
 * a label name (exact, else the only name starting with the text). Only
 * labels in the current colour table can be painted visibly. Text that starts
 * several names asks for more; empty text resolves to nothing (null).
 */
export function resolveDrawingLabel(
  text: string,
  labels: readonly DrawingLabelChoice[],
  tableName: string,
): { value: number } | { error: string } | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const numeric = /^(\d+)\b/.exec(trimmed);
  if (numeric) {
    const value = Number(numeric[1]);
    if (labels.some((label) => label.value === value)) return { value };
    return { error: `Label ${value} is not in the ${tableName} colour table.` };
  }
  const lowered = trimmed.toLowerCase();
  const exact = labels.find((label) => label.name.toLowerCase() === lowered);
  if (exact) return { value: exact.value };
  const prefixed = labels.filter((label) => label.name.toLowerCase().startsWith(lowered));
  if (prefixed.length === 1) return { value: prefixed[0].value };
  if (prefixed.length === 0) return { error: `No label named "${trimmed}" in the ${tableName} colour table.` };
  const shown = prefixed.slice(0, 2).map((label) => label.name).join(', ');
  return { error: `Matches ${prefixed.length} labels (${shown}${prefixed.length > 2 ? ', …' : ''}); type more.` };
}

/** Confirmation text before unsaved strokes are discarded. */
export function discardDrawingPrompt(strokes: number, filename: string): string {
  return `Discard ${strokes} unsaved ${strokes === 1 ? 'stroke' : 'strokes'} in ${filename}?`;
}
