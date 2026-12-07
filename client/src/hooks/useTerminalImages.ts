import { useEffect, useState } from 'react';

import type { TerminalImage } from '../types';
import * as api from '../utils/api';

const IMAGE_STORAGE_KEY = 'neurocade.terminal.image';
const GPU_STORAGE_KEY = 'neurocade.terminal.gpu';

function stored(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Remembering the choice is a convenience only.
  }
}

/** The tool images terminal commands can run in, and the remembered choice. */
export function useTerminalImages(enabled: boolean) {
  const [images, setImages] = useState<TerminalImage[]>([]);
  const [imageId, setImageIdState] = useState('');
  const [loadError, setLoadError] = useState<string | null>(null);
  // Commands run without a GPU unless asked, so short commands never wait on one.
  const [gpu, setGpuState] = useState(() => stored(GPU_STORAGE_KEY) === 'true');

  useEffect(() => {
    if (!enabled || images.length > 0) return;
    let cancelled = false;
    api.fetchTerminalImages()
      .then((available) => {
        if (cancelled) return;
        setImages(available);
        const remembered = stored(IMAGE_STORAGE_KEY);
        setImageIdState(available.some((image) => image.id === remembered) ? remembered ?? '' : available[0]?.id ?? '');
      })
      .catch((error: unknown) => {
        if (!cancelled) setLoadError(error instanceof Error ? error.message : String(error));
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, images.length]);

  const setImageId = (next: string) => {
    setImageIdState(next);
    store(IMAGE_STORAGE_KEY, next);
  };

  const setGpu = (next: boolean) => {
    setGpuState(next);
    store(GPU_STORAGE_KEY, String(next));
  };

  return { images, imageId, setImageId, gpu, setGpu, loadError };
}
