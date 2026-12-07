import { lazy, Suspense, useEffect, useRef, type MouseEventHandler } from 'react';
import { Check, LoaderCircle, MessageSquare, TerminalSquare, X } from 'lucide-react';

import { isRunActive, isRunDone, isRunFailed } from '../constants';
import { useTerminalImages } from '../hooks/useTerminalImages';
import type { ChatMessage, LocationInfo, MriSnapshots, TerminalImage } from '../types';
import { ErrorBoundary } from './ErrorBoundary';
import { TerminalCommandLine } from './TerminalCommandLine';
import type { WorkspaceRightPanel } from './CaseWorkspaceToolbar';

const Chat = lazy(() => import('./Chat').then((module) => ({ default: module.Chat })));

function AnalysisStatusIndicator({ status }: { status: string }) {
  if (isRunDone(status)) return <span className="analysis-status-indicator is-done" title="Analysis finished" aria-label="Analysis finished"><Check size={13} /></span>;
  if (isRunFailed(status)) return <span className="analysis-status-indicator is-failed" title="Analysis failed" aria-label="Analysis failed"><X size={13} /></span>;
  if (status === 'queued') return <span className="analysis-status-indicator is-queued" title="Analysis queued" aria-label="Analysis queued"><span aria-hidden="true">...</span></span>;
  if (isRunActive(status)) return <span className="analysis-status-indicator is-running" title="Analysis running" aria-label="Analysis running"><LoaderCircle size={13} className="animate-spin" /></span>;
  return null;
}

interface CaseWorkspaceRightPanelProps {
  panel: Exclude<WorkspaceRightPanel, null>;
  width: number;
  onStartResize: MouseEventHandler<HTMLDivElement>;
  runStatus: string;
  terminalOutput: string;
  terminalStatusMessage: string | null;
  onRunCommand: (imageId: string, command: string, gpu: boolean) => Promise<void>;
  onStopCommand: () => void;
  isSubmittingCommand: boolean;
  isTerminalCommand: boolean;
  chatMessages: ChatMessage[];
  currentLocation: LocationInfo | null;
  getMriSnapshots: () => MriSnapshots | null;
  workspaceId: string | null;
  caseId: string | null;
  guiSessionId: string;
  chatClearRequestToken: number;
  isChatClearing: boolean;
  onRequestChatClear: () => void;
  onChatClearStateChange: (isClearing: boolean) => void;
  onAssistantTurnComplete: () => void;
}

function imageLabel(image: TerminalImage): string {
  return image.image.split('/').at(-1) ?? image.image;
}

// Pixels from the bottom within which new output keeps the view pinned to it.
const STICK_TO_BOTTOM_PX = 24;

export function CaseWorkspaceRightPanel(props: CaseWorkspaceRightPanelProps) {
  const outputRef = useRef<HTMLDivElement>(null);
  const followOutput = useRef(true);
  const terminalImages = useTerminalImages(props.panel === 'results');

  useEffect(() => {
    const output = outputRef.current;
    if (output && followOutput.current) output.scrollTop = output.scrollHeight;
  }, [props.terminalOutput, props.terminalStatusMessage, props.panel]);

  return (
    <aside className="nc-panel relative flex shrink-0 flex-col overflow-hidden border-l" style={{ width: props.width }}>
      <div className="nc-pane-header">
        {props.panel === 'chat' ? <MessageSquare size={12} /> : <TerminalSquare size={12} />}
        <span>{props.panel === 'chat' ? 'Case Assistant' : 'Terminal'}</span>
        {props.panel === 'chat' ? (
          <button type="button" className="chat-clear-button ml-auto" onClick={props.onRequestChatClear} disabled={props.isChatClearing} title="Clear chat context" aria-label="Clear chat context"><span aria-hidden="true">+</span></button>
        ) : (
          <>
            <select
              aria-label="Tool image for commands"
              title="Tool image terminal commands run in"
              data-testid="terminal-image-select"
              className="nc-select terminal-image-select ml-auto"
              value={terminalImages.imageId}
              disabled={terminalImages.images.length === 0}
              onChange={(event) => terminalImages.setImageId(event.target.value)}
            >
              {terminalImages.images.map((image) => <option key={image.id} value={image.id}>{imageLabel(image)}</option>)}
            </select>
            <label className="terminal-gpu-toggle" title="Give commands a GPU, when this host has one">
              <input
                type="checkbox"
                data-testid="terminal-gpu"
                checked={terminalImages.gpu}
                onChange={(event) => terminalImages.setGpu(event.target.checked)}
              />
              <span>GPU</span>
            </label>
            <AnalysisStatusIndicator status={props.runStatus} />
          </>
        )}
      </div>
      {props.panel === 'chat' ? (
        <ErrorBoundary label="Chat">
          <Suspense fallback={<div className="p-4 text-sm text-[var(--nc-tx-muted)]">Loading chat...</div>}>
            <Chat externalMessages={props.chatMessages} style={{ flex: 1, minHeight: 0, marginTop: 0, borderRadius: 0 }} hideHeader currentLocation={props.currentLocation} getMriSnapshots={props.getMriSnapshots} workspaceId={props.workspaceId} caseId={props.caseId} guiSessionId={props.guiSessionId} clearRequestToken={props.chatClearRequestToken} onClearStateChange={props.onChatClearStateChange} onAssistantTurnComplete={props.onAssistantTurnComplete} />
          </Suspense>
        </ErrorBoundary>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col bg-[var(--nc-bg-deep)]">
          <div
            ref={outputRef}
            data-testid="terminal-content"
            className="nc-mono min-h-0 flex-1 overflow-y-auto whitespace-pre-wrap p-3 text-[11px] leading-[1.45]"
            onScroll={(event) => {
              const element = event.currentTarget;
              followOutput.current = element.scrollHeight - element.scrollTop - element.clientHeight <= STICK_TO_BOTTOM_PX;
            }}
          >
            <pre className="whitespace-pre-wrap text-[var(--nc-tx-muted)]">{props.terminalOutput || (isRunActive(props.runStatus) ? 'Waiting for analysis output…' : isRunDone(props.runStatus) || isRunFailed(props.runStatus) ? 'This run produced no terminal output.' : 'Nothing has run yet. Launch an analysis, or type a command below.')}</pre>
            {props.terminalStatusMessage && <div data-testid="terminal-job-status" role="status" className={`mt-3 border-t border-[var(--nc-border)] pt-2 font-semibold ${isRunDone(props.runStatus) ? 'text-green-500' : 'text-red-500'}`}>{props.terminalStatusMessage}</div>}
          </div>
          <TerminalCommandLine
            caseId={props.caseId}
            runStatus={props.runStatus}
            isSubmitting={props.isSubmittingCommand}
            isTerminalCommand={props.isTerminalCommand}
            imageId={terminalImages.imageId}
            hasImages={terminalImages.images.length > 0}
            loadError={terminalImages.loadError}
            onRun={(imageId, command) => props.onRunCommand(imageId, command, terminalImages.gpu)}
            onStop={props.onStopCommand}
          />
        </div>
      )}
      <div role="separator" aria-orientation="vertical" className="nc-resize-handle nc-resize-handle-left" onMouseDown={props.onStartResize} />
    </aside>
  );
}
