import { type Capabilities, type Options, type Receipt, baseUrl, richCapabilities, receipt, permissionPattern, DATA_TYPES, fail, uuid, byteLength } from './contracts.js';
import { YOUTUBE_MONITORING } from './monitoring.js';
import { captureCompatibility, compatibilityNotice, type CaptureCompatibility } from './compatibility.js';
export class ApiError extends Error {
    constructor(message: string, public status = 0, public retryAfter = 0, public code?: string) { super(message); }
}
export class CompatibilityError extends ApiError {
    constructor(public compatibility: CaptureCompatibility, status = 409) {
        super(compatibilityNotice(compatibility) || 'This pending submission uses an incompatible capture contract. Check its status before creating a new capture.', status, 0, 'capture_contract_mismatch');
    }
}
export function retryDelay(header: string | null, now = Date.now()): number { if (!header)
    return 0; const t = /^\d+$/.test(header) ? Number(header) * 1000 : Date.parse(header) - now; return Number.isFinite(t) ? Math.max(0, t) : 0; }
export async function checkPermissions(base: string) { const p = await browser.permissions.getAll(); if (!Array.isArray(p.data_collection) || DATA_TYPES.some(d => !p.data_collection!.includes(d)))
    fail('Required Firefox data consent is missing or revoked. Review permissions for Docsrc in Firefox Add-ons.'); if (!await browser.permissions.contains({ origins: [permissionPattern(base)] }))
    fail('Server host permission is missing or revoked. Reconnect in settings.'); }
export const ROUTES = { capabilities: '/api/v2/capabilities', captures: '/api/v2/captures', captureLookup: '/api/v2/capture-lookup' } as const;
const CAPTURE_ERRORS=new Set(['already_saved_for_staging','capture_rejected','capture_state_conflict','capture_id_conflict','capture_destination_changed','capture_contract_mismatch']);
export const CAPTURE_RETRY_ERRORS=new Map([
    ['staging_capacity_exceeded',422],['waiting_capacity_exceeded',429],['capture_source_unavailable',422],
]);
// Give media acquisition time to settle before offering receipt reconciliation.
export const LOOKUP_WAIT_MS=4000;
const MEDIA_CAPTURE_WAIT_MS = 120_000;
export const CAPTURE_PHASES = {
    preparing: 'Preparing capture on Docsrc…',
    acquiring: 'Retrieving source…',
    media: 'Downloading media…',
    video_detected: 'Video detected',
    caption_track: 'Captions detected · downloading…',
    caption_warning: 'Captions unavailable',
    captions: 'Looking for captions…',
    preparing_audio: 'Preparing audio for Whisper…',
    transcribing: 'Transcribing with Whisper…',
    saving: 'Saving to library…',
    forwarding: 'Queuing for forwarding…',
    staging: 'Sending to staging…',
} as const;
export type CapturePhase = keyof typeof CAPTURE_PHASES;
export const MAX_CAPTURE_PHASES = 16;
function isCapturePhase(value: unknown): value is CapturePhase {
    return typeof value==='string'&&Object.hasOwn(CAPTURE_PHASES,value);
}
export async function request(options: Options, token: string, path: string, body?: string, binding?: string,
                              timeout = path === ROUTES.captureLookup ? LOOKUP_WAIT_MS : path === YOUTUBE_MONITORING ? MEDIA_CAPTURE_WAIT_MS : 20000,
                              timing?: { active?: () => boolean; signal?: AbortSignal; captureRevision?: number }): Promise<{
    status: number;
    data: unknown;
}> {
    const monitoring = (path===YOUTUBE_MONITORING && body!==undefined) || /^\/api\/v2\/monitoring\/twitter\/[A-Za-z0-9_]{1,15}$/.test(path);
    const lookup = path === ROUTES.captureLookup;
    const route = path.endsWith('?progress=1') && binding ? path.slice(0, -'?progress=1'.length) : path;
    if (!monitoring && !lookup && path !== ROUTES.capabilities && path !== ROUTES.captures && path !== '/api/v2/capture-tags' && !/^\/api\/v2\/captures\/(?:by-request\/)?[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(route))
        fail('Disallowed API route.');
    if (body !== undefined && (!monitoring && !lookup && path !== ROUTES.captures || byteLength(body) > (lookup ? 8192 : monitoring ? 131072 : 2097152)))
        fail('Disallowed submission route or body limit.');
    if(binding!==undefined&&(!path.startsWith(ROUTES.captures+'/by-request/')||!/^[0-9a-f]{64}$/.test(binding)))
        fail('Invalid capture status binding.');
    if (path !== ROUTES.capabilities && (!options.installationId || !options.principalId || !options.destination))
        fail('Missing verified collection binding.');
    if (baseUrl(options.base,options.development)!==options.base)
        fail("Invalid configured server origin.");
    await checkPermissions(options.base);
    const base = new URL(options.base);
    const boundPath = path === ROUTES.capabilities ? path :
        '/api/v2/collections/' + encodeURIComponent(options.destination) + path.slice('/api/v2'.length);
    const url = new URL(options.base + boundPath);
    if (url.origin !== base.origin || url.href !== options.base + boundPath)
        fail('API origin or base path mismatch.');
    const controller = new AbortController();
    const signal = timing?.signal ? AbortSignal.any([timing.signal, controller.signal]) : controller.signal;
    function onTimeout() {
        if (timing?.active?.()) timer = setTimeout(onTimeout, 5000);
        else controller.abort();
    }
    let timer = setTimeout(onTimeout, timeout);
    try {
        let r: Response;
        try {
            r = await fetch(url.href, { method: body === undefined ? 'GET' : 'POST', headers: { ...(token ? {Authorization: 'Bearer ' + token} : {'X-Docsrc-Client':'1'}), ...(options.installationId ? {'X-Docsrc-Installation': options.installationId} : {}), ...(options.principalId ? {'X-Docsrc-Principal': options.principalId} : {}), ...(binding ? {'X-Docsrc-Capture-Binding':binding} : {}), ...(path === ROUTES.captures && body !== undefined && timing?.captureRevision !== undefined ? {'X-Docsrc-Capture-Contract':String(timing.captureRevision)} : {}), Accept: 'application/json', ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) }, body, credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer', signal });
        }
        catch {
            throw new ApiError(body===undefined?'Firefox could not get a response from this server. Check its address and connection.':
                'Firefox could not confirm a server response. Check the server and the original submission before sending it again.');
        }
        const errorCode=r.headers.get('X-Docsrc-Error');
        const specific=errorCode&&(r.status===409 &&
            (path.startsWith(ROUTES.captures)&&CAPTURE_ERRORS.has(errorCode)||monitoring&&errorCode==='action_conflict') ||
            path===YOUTUBE_MONITORING&&r.status===422&&errorCode==='channel_lookup_failed'||
            body!==undefined&&path===ROUTES.captures&&CAPTURE_RETRY_ERRORS.get(errorCode)===r.status);
        if (!r.ok && !specific) {
            if (r.status===422 && path===ROUTES.captures && r.headers.get('X-Docsrc-Error')==='capture_contract_rejected')
                throw new ApiError('Docsrc could not read the capture fields. Check the capture options and the add-on and server versions.',422,0,'capture_contract_rejected');
            const messages: Record<number,string>={401:'The server rejected or expired the credential. Reconnect in Settings.',
                403:'The server denied access. Check the selected collection and its capture token in Settings.',
                404:'The server could not find this item or route. Verify the server version and collection.',
                409:monitoring?'The monitoring settings changed. Reopen the popup to reload them.':
                    'Docsrc detected a conflict. Check the original submission’s status before retrying.',
                413:'The submission exceeds the server size limit. Reduce the selected content or attachments.',
                422:path===YOUTUBE_MONITORING?'Check the channel URL, caption language and polling interval. Reopen the channel if its handle changed.':monitoring?'Docsrc rejected the author settings. Review the polling limits, priority and reply settings.':
                    'Docsrc rejected the submission. Review the capture mode and fields before retrying.',
                429:'The server is rate-limiting requests. Wait before retrying.',
                503:'Docsrc is unavailable. Check the server and the original submission before retrying.'};
            throw new ApiError(messages[r.status]||`Docsrc returned HTTP ${r.status}. Check the server and the current item before retrying.`,r.status,retryDelay(r.headers.get('Retry-After')));
        }
        if(r.ok&&binding&&r.headers.get('X-Docsrc-Capture-Binding')!==binding)
            throw new ApiError('The server did not verify the exact request. Update Docsrc before checking again.',409);
        if (!r.headers.get('Content-Type')?.toLowerCase().includes('application/json'))
            throw new ApiError('Unexpected server response; receipt not confirmed.');
        const reader = r.body?.getReader();
        if (!reader)
            throw new ApiError('Missing response body.');
        let size = 0;
        const decoder = new TextDecoder('utf-8', { fatal: true });
        let text = '';
        let data: unknown;
        try {
            while (true) {
                const { value, done } = await reader.read();
                if (done)
                    break;
                size += value.byteLength;
                if (size > 262144) {
                    await reader.cancel();
                    throw Error();
                }
                text += decoder.decode(value, { stream: true });
            }
            text += decoder.decode();
            data=JSON.parse(text);
        }
        catch {
            throw new ApiError('Invalid or oversized server response; receipt not confirmed.');
        }
        if(!r.ok){
            if(errorCode==='capture_contract_mismatch') throw new CompatibilityError(captureCompatibility(data));
            const detail=(data as {detail?:unknown}|null)?.detail;
            if(typeof detail!=='string'||!detail||detail.length>512||/[\u0000-\u001f\u007f]/.test(detail))
                throw new ApiError('Docsrc reported a conflict. Check the status of this attempt.',r.status);
            throw new ApiError(detail,r.status,retryDelay(r.headers.get('Retry-After')),errorCode!);
        }
        return {status:r.status,data};
    }
    finally {
        clearTimeout(timer);
    }
}
export async function discover(options: Options, token: string): Promise<Capabilities> {
    const {data}=await request(options, token, ROUTES.capabilities);
    const compatibility=captureCompatibility(data);
    if(compatibility.update) throw new CompatibilityError(compatibility);
    return {...richCapabilities(data),compatibility};
}
export async function send(options: Options, token: string, body: string, dest: string, active?: () => boolean, captureRevision?: number): Promise<Receipt> {
    if (options.destination !== dest) fail('Submission collection binding conflict.');
    const capture = JSON.parse(body);
    const id = uuid(capture.capture_id);
    const item = capture.items?.[0];
    const archivesArticleImages = item?.snapshot?.extractor === 'x_article_dom' && item.acquisition_policy === 'server_if_allowed';
    const retrievesYoutube = item?.profile_hint === 'youtube' && item.acquisition_policy === 'server_if_allowed';
    const r = await request(options, token, ROUTES.captures, body, undefined,
        archivesArticleImages || item?.download_attachments || retrievesYoutube || item?.tweet_caption_language || item?.large_media_override ? MEDIA_CAPTURE_WAIT_MS : undefined, {active,captureRevision});
    if (r.status !== 202) throw new ApiError('No durable HTTP 202 receipt; reconcile before retry.');
    return receipt(r.data,dest,id,id);
}
export async function captureProgress(options: Options, token: string, id: string, binding: string,
                                      signal: AbortSignal): Promise<{phase:CapturePhase|null; phases?:CapturePhase[]}> {
    const r = await request(options, token, ROUTES.captures+'/by-request/'+uuid(id)+'?progress=1',
        undefined, binding, 4000, {signal});
    const {phase,phases}=(r.data as {phase?:unknown;phases?:unknown}|null)??{};
    if (phase!==null&&!isCapturePhase(phase))
        throw new ApiError('Invalid capture progress.');
    if (phases!==undefined&&(!Array.isArray(phases)||phases.length>MAX_CAPTURE_PHASES||
        !phases.every(isCapturePhase)||(phases.at(-1)??null)!==phase))
        throw new ApiError('Invalid capture progress history.');
    return {phase,phases};
}
export async function status(options: Options, token: string, id: string, dest: string, key: string): Promise<Receipt> {
    if (options.destination !== dest) fail('Receipt collection binding conflict.');
    const r = await request(options, token, ROUTES.captures + '/' + uuid(id));
    return receipt(r.data, dest, id, key);
}
export async function byRequest(options: Options, token: string, key: string, dest: string, binding: string): Promise<Receipt | undefined> {
    if (options.destination !== dest) fail('Receipt collection binding conflict.');
    try { const r = await request(options, token, ROUTES.captures + '/by-request/' + uuid(key),undefined,binding); return receipt(r.data,dest,key,key); }
    catch (e) { if (e instanceof ApiError && e.status === 404) return undefined; throw e; }
}
