import { useEffect, useRef, useState, type KeyboardEvent } from 'react';

import { stepHistory, terminalInputState } from '../utils/terminalInput';

const MAX_HISTORY = 50;

interface TerminalCommandLineProps {
  caseId: string | null;
  runStatus: string;
  isSubmitting: boolean;
  isTerminalCommand: boolean;
  imageId: string;
  hasImages: boolean;
  loadError: string | null;
  onRun: (imageId: string, command: string) => Promise<void>;
  onStop: () => void;
}

/** The terminal's command field, laid out like the chat's message field. */
export function TerminalCommandLine(props: TerminalCommandLineProps) {
  const [command, setCommand] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<string[]>([]);
  const [historyIndex, setHistoryIndex] = useState<number | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const refocusWhenReady = useRef(false);

  const state = terminalInputState({
    caseId: props.caseId,
    runStatus: props.runStatus,
    isSubmitting: props.isSubmitting,
    hasImages: props.hasImages,
    isTerminalCommand: props.isTerminalCommand,
  });

  // The field is disabled while a command runs; hand focus back when it ends.
  useEffect(() => {
    if (state.enabled && refocusWhenReady.current) {
      refocusWhenReady.current = false;
      inputRef.current?.focus();
    }
  }, [state.enabled]);

  const submit = async () => {
    const trimmed = command.trim();
    if (!state.enabled || !trimmed || !props.imageId) return;
    setError(null);
    try {
      await props.onRun(props.imageId, trimmed);
      refocusWhenReady.current = true;
      setHistory((previous) => [...previous.filter((item) => item !== trimmed), trimmed].slice(-MAX_HISTORY));
      setHistoryIndex(null);
      setCommand('');
    } catch (runError: unknown) {
      setError(runError instanceof Error ? runError.message : String(runError));
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      void submit();
      return;
    }
    // Arrows recall history only from a single-line field, so multi-line
    // commands can still be edited with them.
    if ((event.key === 'ArrowUp' || event.key === 'ArrowDown') && !command.includes('\n')) {
      const next = stepHistory(history, historyIndex, event.key === 'ArrowUp' ? 'up' : 'down');
      if (next === historyIndex) return;
      event.preventDefault();
      setHistoryIndex(next);
      setCommand(next === null ? '' : history[next] ?? '');
    }
  };

  const message = error ?? props.loadError;
  return (
    <div data-testid="terminal-command-line" className="shrink-0 border-t border-[var(--nc-border)]">
      {message && <div role="alert" className="px-[10px] pt-2 text-[var(--nc-fs-2xs)] text-red-500">{message}</div>}
      <div className="chat-input-container">
        <textarea
          ref={inputRef}
          data-testid="terminal-command-input"
          aria-label="Command"
          title="Enter runs the command, Shift+Enter adds a line"
          rows={Math.min(6, Math.max(1, command.split('\n').length))}
          value={state.enabled ? command : ''}
          disabled={!state.enabled}
          placeholder={state.placeholder}
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          onChange={(event) => {
            setCommand(event.target.value);
            setHistoryIndex(null);
          }}
          onKeyDown={onKeyDown}
          className="chat-input terminal-command-input nc-mono"
        />
        {state.canStop ? (
          <button type="button" className="nc-btn nc-btn-danger px-4" data-testid="terminal-command-stop" onClick={props.onStop}>
            Stop
          </button>
        ) : (
          <button
            type="button"
            className="nc-btn nc-btn-active px-4"
            data-testid="terminal-command-run"
            disabled={!state.enabled || !command.trim()}
            onClick={() => void submit()}
          >
            Run
          </button>
        )}
      </div>
    </div>
  );
}
