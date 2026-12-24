// Within CaptureCapabilities/v2, change this only for incompatible capture requests.
export const CAPTURE_CONTRACT_REVISION = 2;

export type CaptureCompatibility = {
    serverVersion?: string;
    serverRevision?: number;
    update?: 'server' | 'extension';
};

export function captureCompatibility(value: unknown): CaptureCompatibility {
    const raw = value as {server_version?: unknown; capture_contract_revision?: unknown; protocol_versions?: unknown} | null;
    const version = raw?.server_version;
    const revision = raw?.capture_contract_revision;
    const serverVersion = typeof version === 'string' && version.length <= 256 && version.trim() &&
        !/[\u0000-\u001f\u007f]/.test(version) ? version : undefined;
    const serverRevision = typeof revision === 'number' && Number.isSafeInteger(revision) && revision > 0 ? revision : undefined;
    const protocols = Array.isArray(raw?.protocol_versions) ? raw.protocol_versions : [];
    let update: CaptureCompatibility['update'];
    if (protocols.length === 1 && Number.isSafeInteger(protocols[0]) && protocols[0] !== 2)
        update = protocols[0] < 2 ? 'server' : 'extension';
    else if (serverRevision !== undefined && serverRevision !== CAPTURE_CONTRACT_REVISION)
        update = serverRevision < CAPTURE_CONTRACT_REVISION ? 'server' : 'extension';
    return {serverVersion,serverRevision,update};
}

export function compatibilityNotice(info: CaptureCompatibility, canForwardContext = true): string {
    if (info.update === 'extension') return 'Capture version mismatch. Update the Docsrc Firefox add-on in Firefox Add-ons, then reopen the popup.';
    if (info.update === 'server') return 'Capture version mismatch. Update and restart the Docsrc server, then reopen the popup.';
    if (!canForwardContext) return 'This server cannot forward User context. Update and restart Docsrc to forward with context.';
    if (info.serverRevision === undefined) return 'This server does not report capture compatibility. Update and restart Docsrc to enable the version check.';
    return '';
}

export function compatibilityVersions(info: CaptureCompatibility): string {
    return 'Firefox add-on ' + browser.runtime.getManifest().version + ' · Server ' + (info.serverVersion ?? 'version unavailable');
}
