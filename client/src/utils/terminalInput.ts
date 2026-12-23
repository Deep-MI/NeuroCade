import { isRunActive } from '../constants.js';

export interface TerminalInputState {
  enabled: boolean;
  /** Shown inside the empty command field, so the state needs no extra line. */
  placeholder: string;
  /** Whether the active run is the user's own command, which they may stop. */
  canStop: boolean;
}

/**
 * Whether the case terminal accepts a command right now. A case runs one
 * thing at a time, so a command waits until any analysis or earlier command
 * has finished.
 */
export function terminalInputState({
  caseId,
  runStatus,
  isSubmitting,
  hasImages,
  isTerminalCommand,
}: {
  caseId: string | null;
  runStatus: string;
  isSubmitting: boolean;
  hasImages: boolean;
  isTerminalCommand: boolean;
}): TerminalInputState {
  if (!caseId) return { enabled: false, placeholder: 'Open a case to run commands', canStop: false };
  if (isSubmitting) return { enabled: false, placeholder: 'Starting command…', canStop: false };
  if (isRunActive(runStatus)) {
    return isTerminalCommand
      ? { enabled: false, placeholder: 'Command running…', canStop: true }
      : { enabled: false, placeholder: 'Analysis running…', canStop: false };
  }
  if (!hasImages) return { enabled: false, placeholder: 'No tool images are installed', canStop: false };
  return { enabled: true, placeholder: 'Run a terminal command…', canStop: false };
}

/** Step through earlier commands with the arrow keys, newest last. */
export function stepHistory(history: readonly string[], index: number | null, direction: 'up' | 'down'): number | null {
  if (history.length === 0) return null;
  if (direction === 'up') return index === null ? history.length - 1 : Math.max(0, index - 1);
  if (index === null) return null;
  return index + 1 >= history.length ? null : index + 1;
}
