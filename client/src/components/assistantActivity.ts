import type { AssistantActivity } from '../types';

function readableToolName(name: string): string {
    return name.replace(/^tool_/, '').replaceAll('_', ' ');
}

const TOOL_ACTIVITY_MESSAGES: Record<string, string> = {
    tool_call: 'Assistant is preparing the workflow…',
    tool_search: 'Assistant is searching the workflow catalog…',
    tool_inspect: 'Assistant is inspecting workflow details…',
    tool_probe: 'Assistant is checking workflow documentation…',
    case_file_tree: 'Assistant is inspecting case files…',
    workspace_file_tree: 'Assistant is inspecting workspace files…',
    read: 'Assistant is reading a file…',
    search_text: 'Assistant is searching file contents…',
};

function formatBytes(value: number): string {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let amount = value;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
        amount /= 1024;
        unit += 1;
    }
    return `${amount >= 10 || unit === 0 ? amount.toFixed(0) : amount.toFixed(1)} ${units[unit]}`;
}

// Whole minutes once the estimate passes a minute: second-level precision
// would only flicker as the measured speed changes.
export function formatTimeLeft(seconds: number): string {
    if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s left`;
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes} min left`;
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return rest ? `${hours} h ${rest} min left` : `${hours} h left`;
}

function transferDetail(activity: AssistantActivity): string {
    const parts: string[] = [];
    if (activity.bytes_per_second) parts.push(`${formatBytes(activity.bytes_per_second)}/s`);
    if (activity.eta_seconds != null) parts.push(formatTimeLeft(activity.eta_seconds));
    return parts.length ? ` · ${parts.join(' · ')}` : '';
}

export function assistantActivityMessage(
    activity: AssistantActivity | null,
    streamConnected: boolean,
    modelFallback: string,
): string {
    if (activity?.kind === 'image') {
        const percent = activity.progress == null ? null : Math.round(activity.progress * 100);
        let bytes = '';
        if (activity.current_bytes != null && activity.total_bytes) {
            bytes = ` — ${formatBytes(activity.current_bytes)} / ${formatBytes(activity.total_bytes)}`;
        } else if (activity.current_bytes) {
            bytes = ` — ${formatBytes(activity.current_bytes)}`;
        }
        let message = `Downloading ${activity.label}${bytes}${percent == null ? '' : ` (${percent}%)`}${transferDetail(activity)}…`;
        if (activity.phase === 'retrying') {
            const attempt = activity.attempt && activity.attempts ? ` (attempt ${activity.attempt} of ${activity.attempts})` : '';
            const kept = activity.current_bytes ? `; continuing from ${formatBytes(activity.current_bytes)}` : '';
            message = `Download of ${activity.label} was interrupted${kept}${attempt}…`;
        }
        if (activity.phase === 'converting') message = `Converting ${activity.label} for Apptainer…`;
        if (activity.phase === 'waiting') message = `Waiting to prepare ${activity.label}…`;
        if (activity.phase === 'resolving_platform') message = `Checking available image platforms for ${activity.label}…`;
        if (activity.phase === 'preparing') message = `Preparing ${activity.label}…`;
        if (activity.phase === 'verifying') message = `Verifying ${activity.label}…`;
        if (activity.phase === 'extracting') {
            message = `Extracting ${activity.label}${bytes}${percent == null ? '' : ` (${percent}%)`}…`;
        }
        if (activity.phase === 'ready') message = `Prepared ${activity.label}`;
        if ((activity.stalled_seconds ?? 0) >= 30 && activity.process_active) {
            message += ` No progress update for ${activity.stalled_seconds}s; the container runtime is still active.`;
        }
        return message;
    }
    if (activity?.kind === 'workflow') {
        const device = activity.device ? ` on ${activity.device.toUpperCase()}` : '';
        return activity.blocking
            ? `Running ${activity.label}${device} — assistant is waiting…`
            : `${activity.label} is continuing in the background…`;
    }
    if (activity?.kind === 'tool') {
        return TOOL_ACTIVITY_MESSAGES[activity.label]
            ?? `Assistant is using ${readableToolName(activity.label)}…`;
    }
    return streamConnected
        ? modelFallback
        : 'Live updates disconnected — assistant is still working…';
}

export function assistantActivityProgress(activity: AssistantActivity | null): number | null {
    if (
        activity?.kind !== 'image'
        || activity.progress == null
        || !['downloading', 'extracting'].includes(activity.phase ?? '')
    ) return null;
    return Math.max(0, Math.min(1, activity.progress));
}
