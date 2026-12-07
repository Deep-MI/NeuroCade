import { useEffect, useState } from 'react';

import type { TerminalImage } from '../types';
import * as api from '../utils/api';

const IMAGE_STORAGE_KEY = 'neurocade.terminal.image';

function storedImageId(): string | null {
  try {
    return window.localStorage.getItem(IMAGE_STORAGE_KEY);
  } catch {
    return null;
  }
}

function storeImageId(imageId: string): void {
  try {
    window.localStorage.setItem(IMAGE_STORAGE_KEY, imageId);
  } catch {
    // Remembering the choice is a convenience only.
  }
}

/** The tool images terminal commands can run in, and the remembered choice. */
export function useTerminalImages(enabled: boolean) {
  const [images, setImages] = useState<TerminalImage[]>([]);
  const [imageId, setImageIdState] = useState('');
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled || images.length > 0) return;
    let cancelled = false;
    api.fetchTerminalImages()
      .then((available) => {
        if (cancelled) return;
        setImages(available);
        const remembered = storedImageId();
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
    storeImageId(next);
  };

  return { images, imageId, setImageId, loadError };
}
