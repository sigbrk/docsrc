import { videoResults, type VideoResult } from './video-results.js';
import { monitorProfile } from './author-profile.js';
import { ARTICLE_IMAGES_MAX, articleImageUrls } from './article-media.js';
/* Browser-facing contract boundary. v1 is the inspected API; v2 follows Unisink CaptureRequest/v2 and CaptureStatus/v2. */
export const LIMITS = { url: 2048, title: 512, note: 2000, selection: 65536, snapshot: 1048576, request: 2097152, text: 16384 } as const;
export const DATA_TYPES = ['authenticationInfo', 'browsingActivity', 'websiteContent', 'personallyIdentifyingInfo', 'personalCommunications', 'financialAndPaymentInfo', 'healthInfo', 'locationInfo', 'searchTerms'];
export const ID = /^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$/;
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const MODES = ['auto', 'url', 'bookmark', 'page', 'selection', 'content', 'paired'] as const;
export type Mode = typeof MODES[number];
export type Sensitivity = 'unknown' | 'restricted' | 'public';
export type Acquisition = 'none' | 'server_if_allowed';
export type Profile = 'article' | 'tweet' | 'youtube' | 'pdf' | 'community' | 'generic' | 'content';
export type Intent = 'auto' | 'link_only' | 'page' | 'selection' | 'content_only';
export type Scope = 'article_extract' | 'visible_post' | 'selection' | 'content_only';
export type Confidence = 'unassessed' | 'low' | 'medium' | 'high';
export type Handling = 'retain' | 'stage' | 'forward' | 'save_and_forward';
export const sharesUserContext = (handling: Handling) => handling === 'forward' || handling === 'save_and_forward';
export type Snapshot = {
    scope: Scope;
    format: 'text' | 'markdown';
    content: string;
    extractor: string;
    extractor_version: string;
    truncated: boolean;
    warnings: string[];
};
export type Metadata = {
    title?: string;
    language?: string;
    author?: string;
    published_at?: string;
    source_id?: string;
    canonical_url?: string;
};
export type VisiblePost = {
    status_id:string; handle:string; display_name?:string; published_at:string;
    text:string;
    attachments:Array<{status_id:string; kind:'photo'|'video'|'gif'; url?:string; alt?:string}>;
};
export type QuotePost = VisiblePost|{handle:string;text:string;status_id?:string};
export type ThreadPost = VisiblePost & {quote?:QuotePost;nested_quotes?:QuotePost[]};
export function needsQuoteChains(post:FocalPost){
    return [...post.parents??[],post,...post.replies??[]].some(p=>
        p.nested_quotes?.length || p.quote?.status_id && !('published_at' in p.quote));
}
export type FocalPost = ThreadPost & {
    privacy:'public'|'protected'|'uncertain';
    parents?:ThreadPost[]; replies?:ThreadPost[];
};
export type Observation = {
    locator?: string;
    observed_at: string;
    profile_hint: Profile;
    metadata: Metadata;
    snapshot?: Snapshot;
    warnings: string[];
    privateSignals: boolean;
};
export type Target = {
    tabId?: number;
    url?: string;
    title?: string;
    mode: Mode;
    error?: string;
    privateSignals?: boolean;
    substackPost?: boolean;
    observation?: Observation;
    linkTarget?: boolean;
    selectionAvailable?: boolean;
    xArticle?: 'ready' | 'open_required';
};
export type Options = {
    base: string;
    development: boolean;
    dashboardPath: string;
    destination: string;
    publicDefault: boolean;
    installationId?: string;
    principalId?: string;
    authentication?: 'trusted' | 'required';
};
export type Destination = {
    id: string;
    label: string;
    profiles: Profile[];
    intents: Intent[];
    acquisition: Acquisition[];
    assessment: boolean;
    handling: Handling[];
    sensitivity: Sensitivity[];
    mechanisms?: string[];
    suppliedText?: boolean;
};
export type Bounds = {
    url: number;
    title: number;
    note: number;
    selection: number;
    snapshot: number;
    request: number;
    text: number;
    metadataFields?: number;
};
export type Capabilities = {
    compatibility?: import('./compatibility.js').CaptureCompatibility;
    captureTags?: boolean;
    captureLookup?: boolean;
    suppliedTweet?: boolean;
    suppliedTweetThread?: boolean;
    suppliedTweetNestedQuotes?: boolean;
    version: 2;
    destinations: Destination[];
    limits: Bounds;
    dashboardPath?: string;
    installationId: string;
    principalId: string;
    authentication: 'trusted' | 'required';
    authorMonitoring?: boolean;
    youtubeMonitoring?: boolean;
    tweetCaptions?: boolean;
    xArticleCapture?: boolean;
    xArticleImages?: boolean;
    tweetSnapshotFallback?: boolean;
    captureUserContext?: boolean;
    captureBookmarkOnSave?: boolean;
    captureProgress?: boolean;
    captureLargeMedia?: boolean;
    manualMedia?: {packetMiB:number; fileMiB:number; downloadMiB:number; minutes:number};
    youtubeAudioFallback?: boolean;
};
export type CaptureMatch = {
    tweetSaved?:boolean; saved: boolean; forwarding: 'none' | 'waiting' | 'queued' | 'forwarded';
    seen?: boolean; seenAt?: string; status?: 'staged' | 'filtered' | 'set_aside';
    assessment?: { at: string; lines: string[]; rationale?: string };
};

export function captureMatch(value: unknown, destination: string): CaptureMatch {
    const r=obj(value), {saved,forwarding,seen,status}=r;
    if(r.collection!==destination || typeof saved!=='boolean' ||
        (forwarding!=='none'&&forwarding!=='waiting'&&forwarding!=='queued'&&forwarding!=='forwarded') ||
        (seen!==undefined && typeof seen!=='boolean') ||
        (status!==undefined && status!=='staged' && status!=='filtered' && status!=='set_aside'))
        fail('Invalid or mismatched capture status.');
    const date=(v:unknown)=>{
        if(typeof v!=='string'||v.length>64||!Number.isFinite(Date.parse(v)))fail('Invalid capture date.');
        return v;
    };
    const match:CaptureMatch={saved,forwarding,seen,status};
    if(r.tweet_saved!==undefined) match.tweetSaved=bool(r.tweet_saved);
    if(r.seen_at!==undefined)match.seenAt=date(r.seen_at);
    if(r.assessment!==undefined){
        const a=obj(r.assessment), proposed=obj(a.proposed), effective=obj(a.effective);
        const lines:string[]=[];
        for(const [key,title,positive,negative] of [
            ['relevance','Relevance','relevant','irrelevant'],
            ['archival_value','Archival value','durable','ephemeral'],
            ['time_sensitivity','Time sensitivity','time_sensitive','not_time_sensitive']
        ] as const){
            if(key!=='relevance' && effective[key]===undefined)continue;
            const {label,horizon}=obj(effective[key]), raw=obj(proposed[key]), confidence=raw.confidence;
            if(typeof raw.label!=='string'||(raw.label!==positive && raw.label!==negative && raw.label!=='uncertain') ||
                (label!==raw.label && label!=='uncertain') ||
                typeof confidence!=='number'||!Number.isFinite(confidence)||confidence<0||confidence>1)
                fail('Invalid classifier judgment.');
            const duration=horizon==='hours'||horizon==='days'||horizon==='weeks'?' · '+horizon:'';
            const score=Math.round(100*confidence)+'% confidence';
            const description=raw.label.replaceAll('_',' ')+' ('+score+')';
            lines.push(title+' · '+(label===raw.label?description:'uncertain · proposed '+description)+duration);
        }
        const rationale=a.rationale??undefined;
        if(rationale!==undefined&&(typeof rationale!=='string'||[...rationale].length>512))fail('Invalid classifier rationale.');
        match.assessment={at:date(a.assessed_at),lines,rationale};
    }
    return match;
}
export type Draft = {
    destination: string;
    mode: Mode;
    sensitivity: Sensitivity;
    acquisition: Acquisition;
    note: string;
    tags: string[];
    confidence: Confidence;
    rationale: string;
    handling: Handling;
    bookmarkOnSave?: boolean;
    largeMediaOverride?: boolean;
    observation: Observation;
    tweetMedia?: 'all' | 'none';
    tweetCaptionLanguage?: string;
    articleImages?: Record<string, string>;
    tweetSnapshotFallback?: boolean;
    youtubeAudioFallback?: boolean;
    confirmed: boolean;
};
export type Envelope = {
    schema_version: 2;
    capture_id: string;
    source_channel: 'firefox';
    submitted_at: string;
    requested_destination: string;
    sensitivity: Sensitivity;
    context: {
        user_note?: string;
        user_context?: string;
        tags: string[];
    };
    items: Record<string, unknown>[];
};
export type Receipt = {
    id: string;
    destination: string;
    request_key: string;
    received_at?: string;
    items: {
        id: string;
        client_id: string;
        state: string;
        reason?: string | null;
        version_id?: string | null;
        handling_intent?: Handling;
        user_assessment?: {
            confidence: Confidence;
            rationale?: string;
        };
        coverage?: string | null;
        video_results?: VideoResult[];
        retrieval_state?: string;
        delivery_state?: string;
        reference_state?: string;
        disposition?: string;
        retention?: string;
        native_commit_verified?: boolean;
        already_saved?: boolean;
        retryable?: boolean;
        payload_available?: boolean;
        accepted_scope?: string;
        tweet_status_id?:string;
        missing_attachments?:string[];
        updated_at?: string;
        revision?: number | null;
        publication_state?: string;
    }[];
};
export function fail(message: string): never { throw new Error(message); }
export const byteLength = (s: string) => new TextEncoder().encode(s).length;
export function utf8Cut(s: string, n: number): string { let size = 0, out = ''; for (const ch of s) {
    size += byteLength(ch);
    if (size > n)
        break;
    out += ch;
} return out; }
export function obj(v: unknown): Record<string, unknown> { if (!v || typeof v !== 'object' || Array.isArray(v))
    fail('Invalid structured data.'); return v as Record<string, unknown>; }
export function str(v: unknown, max: number, allowEmpty = false): string { if (typeof v !== 'string' || (!allowEmpty && !v.trim()) || byteLength(v) > max || /\u0000|[\uD800-\uDFFF]/u.test(v))
    fail('Invalid or oversized text field.'); return v; }
function enumValue<T extends string>(v: unknown, allowed: readonly T[]): T { if (typeof v !== 'string' || !allowed.includes(v as T))
    fail('Unsupported value.'); return v as T; }
function enumList<T extends string>(v: unknown, allowed: readonly T[]): T[] { if (!Array.isArray(v) || v.length > allowed.length || new Set(v).size !== v.length)
    fail('Invalid advertised capabilities.'); return v.map(x => enumValue(x, allowed)); }
export function safeCaptureTag(v: unknown): string {
    if(typeof v!=='string'||byteLength(v)>512||! /^[^\s,#/\x00-\x1f\x7f]+(?:\/[^\s,#/\x00-\x1f\x7f]+)*$/u.test(v))
        fail('Enter valid tag paths, separated by commas (up to 512 UTF-8 bytes each).');
    return v;
}
export function safeId(v: unknown): string { if (typeof v !== 'string' || !ID.test(v))
    fail('Invalid identifier.'); return v; }
export function uuid(v: unknown): string { if (typeof v !== 'string' || !UUID.test(v))
    fail('Invalid receipt identifier.'); return v; }
export function iso(v: unknown): string { const s = str(v, 64); if (!/^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(s) || !Number.isFinite(Date.parse(s)))
    fail('Invalid observation time.'); return s; }
function localHttpHost(host: string): boolean {
    if (host === 'localhost' || host === '127.0.0.1') return true;
    if (!/^\d{1,3}(?:\.\d{1,3}){3}$/.test(host)) return false;
    const octets=host.split('.').map(Number);
    if (octets.some(v=>v>255)) return false;
    const [first=-1,second=-1]=octets;
    return first===10 || (first===172 && second>=16 && second<=31) || (first===192 && second===168);
}
export function baseUrl(raw: string, development: boolean): string {
    if (typeof raw !== 'string' || !raw || raw !== raw.trim() || !/^https?:\/\//i.test(raw) || /[\s\\?#%]/u.test(raw))
        fail('Enter a clean server base URL without query, fragment or escapes.');
    let u: URL;
    try {
        u = new URL(raw);
    }
    catch {
        fail('Invalid server URL.');
    }
    if (u.username || u.password || !u.hostname || !(u.protocol === 'https:' || development && u.protocol === 'http:' && localHttpHost(u.hostname)))
        fail('HTTP requires explicit local/LAN consent and a loopback or private IPv4 server address.');
    if (/\/\.{1,2}(?:\/|$)/.test(raw) || !/^\/[A-Za-z0-9_./~-]*$/.test(u.pathname))
        fail('Invalid API base path.');
    return u.origin + u.pathname.replace(/\/+$/, '');
}
export function permissionPattern(base: string): string { const u = new URL(base); return `${u.protocol}//${u.hostname}/*`; }
export function dashboardUrl(base: string, path: string): string | undefined { if (!path)
    return undefined; if (!/^\/[A-Za-z0-9_./~-]*$/.test(path) || path.startsWith('//') || path.split('/').some(s => s === '.' || s === '..'))
    fail('Dashboard must be a same-origin absolute path without query or fragment.'); return new URL(base).origin + path; }
export function validateOptions(v: unknown): Options { const o = obj(v); if (typeof o.development !== 'boolean' || typeof o.publicDefault !== 'boolean')
    fail('Invalid settings.'); const base = baseUrl(str(o.base, 2048), o.development); const path = str(o.dashboardPath, 1024, true); dashboardUrl(base, path); const installationId = o.installationId === undefined ? undefined : installationIdentity(o.installationId);
    const principalId = o.principalId === undefined ? undefined : safeId(o.principalId);
    if (principalId && !installationId) fail('Incomplete destination identity.');
    const authentication = o.authentication === undefined ? undefined : enumValue(o.authentication,['trusted','required'] as const);
    return { base, development: o.development, dashboardPath: path, destination: o.destination === '' ? '' : safeId(o.destination), publicDefault: o.publicDefault,
      ...(installationId ? { installationId } : {}), ...(principalId ? { principalId } : {}), ...(authentication ? { authentication } : {}) }; }
function installationIdentity(v: unknown): string {
    if (typeof v !== 'string' || !/^[a-f0-9]{32}$/.test(v)) fail('Invalid installation identity.');
    return v;
}
export function validateToken(v: unknown): string { if (typeof v !== 'string' || !/^[!-~]{32,256}$/.test(v))
    fail('Expected a 32–256 character bearer credential.'); return v; }
const privateKeys = new Set(['accesskey', 'apikey', 'auth', 'authorization', 'code', 'credential', 'key', 'password', 'passwd', 'secret', 'session', 'sessionid', 'sig', 'signature', 'token', 'jwt', 'state', 'ticket', 'sso', 'assertion', 'xamzcredential', 'xamzsignature', 'xamzsecuritytoken', 'xgoogsignature', 'xgoogcredential', 'policy', 'keypairid']);
export function locator(raw: unknown): string {
    const value = str(raw, LIMITS.url);
    if (/[\s\\\u0000-\u001f\u007f]/u.test(value))
        fail('Unsafe source URL.');
    let u: URL;
    try {
        u = new URL(value);
    }
    catch {
        fail('Source locator is not a valid URL.');
    }
    const host = u.hostname.toLowerCase().replace(/\.$/, '');
    // Deliberately reject all IP literals, local names and private paths. The server must still validate DNS/redirects.
    if (!['http:', 'https:'].includes(u.protocol) || u.username || u.password || !host.includes('.') || /^[\d.]+$/.test(host) || host.includes(':') || /\.(?:local|localhost|internal|lan|home|test|invalid|onion)$/.test(host))
        fail('Internal, credentialed or non-HTTP(S) source URL is unavailable. Use authorized content-only input.');
    for (const component of [u.search, u.hash])
        for (const pair of component.split(/[?&#;]/)) {
            const key = pair.split('=')[0] || '';
            let k: string;
            try {
                k = decodeURIComponent(key.replace(/\+/g, ' ')).toLowerCase().replace(/[^a-z0-9]/g, '');
            }
            catch {
                fail('Malformed source URL.');
            }
            if (privateKeys.has(k) || /(token|signature|credential|secret)$/.test(k))
                fail('Credential-bearing source URL is unavailable.');
        }
    let path: string;
    try {
        path = decodeURIComponent(u.pathname);
    }
    catch {
        fail('Malformed source URL.');
    }
    if (/(?:^|\/)(?:login|log-in|signin|sign-in|oauth|sso|account|accounts|settings|inbox|messages|dm|direct|private|patient|patients|medical-records|checkout|reset-password|password-reset)(?:\/|$)/i.test(path) || /\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b/.test(value))
        fail('Potentially private source locator is blocked. Use a permitted, redacted content-only input.');
    if (byteLength(u.href) > LIMITS.url)
        fail('Source URL exceeds the size limit.');
    return u.href;
}
export const PROFILES = ['article', 'tweet', 'youtube', 'pdf', 'community', 'generic', 'content'] as const;
export const INTENTS = ['auto', 'link_only', 'page', 'selection', 'content_only'] as const;
export const ACQUISITIONS = ['none', 'server_if_allowed'] as const;
export const SENSITIVITIES = ['unknown', 'restricted', 'public'] as const;
export const CONFIDENCES = ['unassessed', 'low', 'medium', 'high'] as const;
export const HANDLINGS = ['retain', 'stage', 'forward', 'save_and_forward'] as const;
export const X_HOSTS = ['x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'];
export function xArticleId(raw: string): string | undefined {
    const url = new URL(raw);
    if (url.protocol === 'https:' && !url.port && !url.username && !url.password && X_HOSTS.includes(url.hostname))
        return url.pathname.match(/^\/[A-Za-z0-9_]{1,15}\/article\/([0-9]{1,25})\/?$/)?.[1];
}
export function captureLocator(raw: unknown): string {
    const url = locator(raw), id = xArticleId(url);
    // The named route can use a different ID namespace than /i/article/.
    return id ? `https://x.com${new URL(url).pathname.replace(/\/$/, '')}` : url;
}
export function recognize(url: string): {
    profile: Profile;
    id?: string;
} {
    const u = new URL(url), host = u.hostname.toLowerCase();
    if (X_HOSTS.includes(host)) {
        const articleId = xArticleId(url);
        if (articleId) return { profile: 'article', id: articleId };
        const m = u.pathname.match(/^\/(?:[A-Za-z0-9_]{1,15}|i\/web)\/status\/([0-9]{1,25})(?:\/.*)?$/);
        return m?.[1] ? { profile: 'tweet', id: m[1] } : { profile: 'community' };
    }
    if (['youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'www.youtube-nocookie.com', 'youtu.be'].includes(host)) {
        const id = host === 'youtu.be' ? u.pathname.slice(1) : u.pathname === '/watch' ? u.searchParams.getAll('v').find(v => v !== '') : /^\/(?:shorts|embed|live)\//.test(u.pathname) ? u.pathname.split('/').at(-1) : undefined;
        return id && /^[\w-]{11}$/.test(id) ? { profile: 'youtube', id } : { profile: 'community' };
    }
    if (/\.pdf$/i.test(u.pathname))
        return { profile: 'pdf' };
    if (/(?:^|\.)(?:reddit\.com|discord\.com|discordapp\.com|discourse\.org|stackoverflow\.com)$/.test(host) || /\/(?:forum|forums|thread|threads|discussion|discussions)\//i.test(u.pathname))
        return { profile: 'community' };
    return { profile: 'generic' };
}
function referenceId(v: unknown): string { const id = safeId(v); if (/(?:^|[.:-])clinical(?:$|[.:-])/i.test(id))
    fail('Clinical intake is disabled.'); return id; }
const MECHANISMS = ['explicit_bookmark', 'browser_snapshot', 'https_plain_text', 'https_html', 'https_pdf', 'public_focal_post', 'public_caption_track'] as const;
const INPUTS = ['text', 'utf8_text_file', 'explicit_bookmark', 'browser_snapshot'] as const;
function manualMediaLimits(value:unknown):Capabilities['manualMedia'] {
    if(value===undefined)return undefined;
    const limits=obj(value);
    function positive(key:string){
        const n=limits[key];
        if(typeof n!=='number'||!Number.isSafeInteger(n)||n<1)fail('Invalid manual media limit.');
        return n;
    }
    const packetMiB=positive('packet_bytes')/1048576,fileMiB=positive('artifact_bytes')/1048576;
    const downloadMiB=positive('download_bytes')/1048576,minutes=positive('audio_minutes');
    if(downloadMiB>fileMiB||fileMiB>packetMiB)fail('Inconsistent manual media limits.');
    return {packetMiB,fileMiB,downloadMiB,minutes};
}
export function richCapabilities(v: unknown): Capabilities {
    const o = obj(v);
    if (o.schema !== 'CaptureCapabilities/v2' || o.status !== 'CaptureStatus/v2' || !Array.isArray(o.protocol_versions) || o.protocol_versions.length !== 1 || o.protocol_versions[0] !== 2 || !Array.isArray(o.destinations) || o.destinations.length > 100 || !Array.isArray(o.destination_profiles))
        fail('Unsupported capability protocol. No fallback attempted.');
    // The server must positively assert that this credential is capture-only; missing is not safe.
    if (o.capture_only !== true) fail('Server has not confirmed a capture-only credential. Use a scoped capture token or a trusted listener.');
    const inputs = enumList(o.inputs, INPUTS), globalPolicies = enumList(o.acquisition_policies, ACQUISITIONS);
    const retrieval = enumList(o.retrieval_profiles, MECHANISMS.slice(2));
    enumList(o.processing_states, STATES);
    if (typeof o.stage !== 'boolean' || o.assessment !== 'SourceAssessment/v1') fail('Invalid assessment/staging capability.');
    const ids = o.destinations.map(referenceId);
    if (new Set(ids).size !== ids.length || ids.length !== o.destination_profiles.length) fail('Contradictory destinations.');
    const l = obj(o.limits), limits: Bounds = { ...LIMITS };
    for (const [key, wire] of [['selection','selection_bytes'],['snapshot','snapshot_bytes'],['request','request_bytes']] as const) {
        const n = l[wire]; if (typeof n !== 'number' || !Number.isSafeInteger(n) || n <= 0) fail('Missing or invalid server size limit.');
        limits[key] = Math.min(n, LIMITS[key]);
    }
    if (typeof l.metadata_fields !== 'number' || !Number.isSafeInteger(l.metadata_fields) || l.metadata_fields < 0) fail('Invalid metadata field limit.');
    limits.metadataFields = Math.min(20, l.metadata_fields);
    const destinations: Destination[] = o.destination_profiles.map(v => {
        const d = obj(v), id = referenceId(d.id);
        if (!ids.includes(id) || d.kind !== 'reference') fail('Unauthorized or non-reference destination.');
        const mechanisms = enumList(d.profiles, MECHANISMS), acquisition = enumList(d.acquisition_policies, ACQUISITIONS), sensitivity = enumList(d.sensitivity, SENSITIVITIES);
        if (acquisition.some(p => !globalPolicies.includes(p)) || mechanisms.slice().some(p => p !== 'explicit_bookmark' && p !== 'browser_snapshot' && !retrieval.includes(p))) fail('Contradictory acquisition capabilities.');
        const bookmark = mechanisms.includes('explicit_bookmark') && inputs.includes('explicit_bookmark');
        const snapshot = mechanisms.includes('browser_snapshot') && inputs.includes('browser_snapshot');
        const suppliedText = inputs.includes('text');
        const intents: Intent[] = [];
        if (bookmark || acquisition.includes('server_if_allowed')) intents.push('link_only');
        if (snapshot) intents.push('page','selection');
        if (snapshot || suppliedText || acquisition.includes('server_if_allowed')) intents.push('auto');
        if (suppliedText) intents.push('content_only');
        const handling: Handling[] = ['retain'];
        if (o.stage === true) handling.push('stage');
        if (o.forward === true) handling.push('forward');
        if (o.save_and_forward === true) handling.push('save_and_forward');
        const label = d.display_name === undefined ? id : str(d.display_name,512);
        return { id, label, profiles: [...PROFILES], intents, acquisition, assessment: true, handling, sensitivity, mechanisms: mechanisms.filter(p => p !== 'explicit_bookmark' || bookmark).filter(p => p !== 'browser_snapshot' || snapshot), suppliedText };
    });
    if (new Set(destinations.map(d => d.id)).size !== ids.length) fail('Duplicate destinations.');
    const advertised = new Set(destinations.flatMap(d => d.mechanisms || []).filter(p => p !== 'explicit_bookmark' && p !== 'browser_snapshot'));
    if (retrieval.some(p => !advertised.has(p))) fail('Contradictory retrieval profiles.');
    const dashboardPath = o.dashboard_path === undefined || o.dashboard_path === null ? undefined : str(o.dashboard_path,1024);
    if (dashboardPath) dashboardUrl('https://example.org', dashboardPath);
    const installationId = installationIdentity(o.installation_id);
    const principalId = safeId(o.principal_id);
    const authentication = enumValue(o.authentication,['trusted','required'] as const);
    return { version: 2, destinations, limits, dashboardPath, installationId, principalId, authentication,
        captureTags: o.capture_tags === true, captureLookup: o.capture_lookup === true, suppliedTweet:o.supplied_tweet===true,
        suppliedTweetNestedQuotes:o.supplied_tweet_nested_quotes===true,
        suppliedTweetThread:o.supplied_tweet_thread===true,
        youtubeMonitoring: o.youtube_monitoring === true && authentication === 'trusted',
        authorMonitoring: o.author_monitoring === true && authentication === 'trusted', tweetCaptions: o.tweet_captions === true,
        xArticleCapture: o.x_article_capture === true, xArticleImages: o.x_article_images === true,
        captureUserContext: o.capture_user_context === true, captureBookmarkOnSave: o.capture_bookmark_on_save === true,
        captureProgress: o.capture_progress === true,
        youtubeAudioFallback: o.youtube_audio_fallback === true,
        captureLargeMedia: o.capture_large_media === true,
        manualMedia: manualMediaLimits(o.manual_media_limits),
        tweetSnapshotFallback: o.tweet_snapshot_fallback === true };
}
export function retrievalAvailable(target: Destination, raw?: string): boolean {
    if (!target.acquisition.includes('server_if_allowed') || !raw || monitorProfile(raw)) return false;
    let url: URL; try { url = new URL(locator(raw)); } catch { return false; }
    return ['http:', 'https:'].includes(url.protocol) && !url.port;
}
export function validateObservation(value: unknown, limits: Bounds): Observation {
    const o = obj(value), meta = obj(o.metadata);
    const profile = enumValue(o.profile_hint, PROFILES);
    const metadata: Metadata = {};
    for (const key of ['title', 'language', 'author', 'published_at', 'source_id', 'canonical_url'] as const) {
        if (meta[key] !== undefined)
            metadata[key] = key === 'canonical_url' ? locator(meta[key]) : str(meta[key], key === 'title' ? limits.title : 128);
    }
    if (o.locator !== undefined) {
        const u = locator(o.locator);
        if (byteLength(u) > limits.url)
            fail('URL exceeds server limit.');
        const recognized = recognize(u);
        if (recognized.id && (profile !== recognized.profile || metadata.source_id !== recognized.id))
            fail('Focal source identity mismatch.');
        if ((profile === 'tweet' || profile === 'youtube') && recognized.profile !== profile)
            fail('Invalid profile hint.');
    }
    else if (profile !== 'content')
        fail('A web observation needs a safe locator.');
    if (typeof o.privateSignals !== 'boolean' || !Array.isArray(o.warnings) || o.warnings.length > 20)
        fail('Invalid observation warnings.');
    let snapshot: Snapshot | undefined;
    if (o.snapshot !== undefined) {
        const s = obj(o.snapshot), scope = enumValue(s.scope, ['article_extract', 'visible_post', 'selection', 'content_only'] as const);
        const format = enumValue(s.format, ['text', 'markdown'] as const);
        if (typeof s.truncated !== 'boolean' || !Array.isArray(s.warnings) || s.warnings.length > 20)
            fail('Invalid snapshot.');
        if (scope === 'selection' && (format !== 'text' || s.truncated))
            fail('Selection must be exact, untruncated text.');
        snapshot = { scope, format, content: str(s.content, scope === 'selection' ? limits.selection : limits.snapshot), extractor: str(s.extractor, 80), extractor_version: str(s.extractor_version, 64), truncated: s.truncated, warnings: s.warnings.map(w => safeId(w)) };
    }
    return { ...(o.locator !== undefined ? { locator: locator(o.locator) } : {}), observed_at: iso(o.observed_at), profile_hint: profile, metadata, ...(snapshot ? { snapshot } : {}), warnings: o.warnings.map(w => safeId(w)), privateSignals: o.privateSignals };
}
export function envelope(input: unknown, caps: Capabilities, captureId: string, now: string): Envelope {
    const d = obj(input);
    if (d.confirmed !== true)
        fail('Explicit confirmation is required.');
    const destination = referenceId(d.destination), target = caps.destinations.find(x => x.id === destination);
    if (!target)
        fail('Destination is not authorized.');
    const mode = enumValue(d.mode, MODES), sensitivity = enumValue(d.sensitivity, SENSITIVITIES), acquisition = enumValue(d.acquisition, ACQUISITIONS), confidence = enumValue(d.confidence, CONFIDENCES), handling = enumValue(d.handling, HANDLINGS);
    if (typeof d.note === 'string' && (Array.from(d.note).length > LIMITS.note || byteLength(d.note) > caps.limits.note))
        fail(`Capture reason exceeds 2000 characters or the server limit of ${caps.limits.note} UTF-8 bytes.`);
    const note = str(d.note, caps.limits.note, true), rationale = str(d.rationale, caps.limits.note, true);
    if (!Array.isArray(d.tags) || d.tags.length > 20)
        fail('Use at most 20 valid tags.');
    const tags = [...new Set(d.tags.map(safeCaptureTag))];
    const obs = validateObservation(d.observation, caps.limits);
    if (obs.snapshot?.extractor === 'x_article_dom' && !caps.xArticleCapture)
        fail('Update the Docsrc server to capture X Articles.');
    if (monitorProfile(obs.locator) && mode !== 'bookmark' && mode !== 'paired')
        fail('Author profiles are monitored through the popup. Open an individual post or video to capture it.');
    const post=d.suppliedTweet as FocalPost|undefined;
    if(post && (post.privacy==='public'||!caps.suppliedTweet || mode!=='page'||obs.snapshot||obs.profile_hint!=='tweet'||
        sensitivity==='public'||acquisition!=='none'||post.status_id!==obs.metadata.source_id||
        sharesUserContext(handling))) fail('Restricted posts require an updated server and Save or Stage.');
    if(post && (post.parents||post.replies||post.quote) && !caps.suppliedTweetThread)
        fail('Update Docsrc to save visible X threads and quotes.');
    if(post && needsQuoteChains(post) && !caps.suppliedTweetNestedQuotes)
        fail('Update Docsrc to save X quote chains and their status IDs.');
    const hasSnapshot = !!obs.snapshot;
    if (!target.sensitivity.includes(sensitivity))
        fail('Sensitivity is not permitted.');
    if (obs.privateSignals && (sensitivity === 'public' || acquisition !== 'none'))
        fail('Potential private page: use restricted/unknown and snapshot-only.');
    if (sensitivity !== 'public' && acquisition !== 'none' && mode !== 'url')
        fail('Restricted/unknown captures default to snapshot-only. Use explicit URL-only if appropriate.');
    if (mode === 'content' && (!hasSnapshot || obs.locator || obs.snapshot?.scope !== 'content_only' || acquisition !== 'none'))
        fail('Content-only requires supplied text, no locator or retrieval.');
    if (mode !== 'content' && !obs.locator)
        fail('This mode needs a meaningful locator.');
    if (mode === 'selection' && obs.snapshot?.scope !== 'selection')
        fail('Select nonempty text first.');
    if ((mode === 'page' || mode === 'paired') && !hasSnapshot && !post)
        fail('No snapshot prepared.');
    if (mode === 'page' && obs.snapshot?.scope === 'content_only') fail('Page requires an observed snapshot.');
    if (mode === 'paired' && obs.snapshot?.scope !== 'content_only')
        fail('Paired manual input needs supplied text.');
    if ((mode === 'url' || mode === 'bookmark') && hasSnapshot)
        fail('Locator-only mode cannot include content.');
    if (mode === 'bookmark' && acquisition !== 'none')
        fail('Bookmark never retrieves.');
    if (mode === 'url' && acquisition !== 'server_if_allowed')
        fail('URL-only requests retrieval; use Bookmark to save just a locator.');
    if (mode === 'url' && obs.locator && xArticleId(obs.locator))
        fail('Open the X Article and use the page capture to save its full body.');
    if (mode === 'auto' && sensitivity !== 'public')
        fail('Unknown or restricted page: choose explicit previewed snapshot, selection or URL-only.');
    if (mode === 'auto' && !hasSnapshot && acquisition === 'none')
        fail('Auto has no snapshot; explicitly choose Bookmark or URL-only.');
    if ((confidence !== 'unassessed' || rationale) && !target.assessment)
        fail('Server cannot preserve human assessment.');
    if (!target.handling.includes(handling))
        fail('Server cannot preserve staging/handling intent.');
    const intent: Intent = mode === 'bookmark' || mode === 'url' ? 'link_only' : mode === 'content' ? 'content_only' : mode === 'paired' ? 'auto' : mode;
    if (!target.intents.includes(intent) || !target.acquisition.includes(acquisition) || !target.profiles.includes(obs.profile_hint))
        fail('Requested capture/retrieval is not supported by this destination. No downgrade.');
    if (acquisition === 'server_if_allowed' && !retrievalAvailable(target, obs.locator)) fail('Requested retrieval mechanism unavailable for this locator. Choose explicit snapshot or bookmark instead.');
    if (mode === 'bookmark' && !target.mechanisms?.includes('explicit_bookmark')) fail('Bookmark unavailable.');
    if ((mode === 'content' || mode === 'paired') && !target.suppliedText) fail('Supplied text unavailable.');
    if (hasSnapshot && obs.snapshot?.scope !== 'content_only' && !target.mechanisms?.includes('browser_snapshot')) fail('Browser snapshot unavailable.');
    const { source_id, ...metadata } = obs.metadata;
    const wireMetadata: Record<string,string> = { ...metadata };
    // A status tab caption is browser chrome. Only an actual article has a title.
    if ((obs.profile_hint === 'tweet' && obs.snapshot?.extractor !== 'x_article_dom') ||
        !metadata.title?.trim() || metadata.title === obs.locator) delete wireMetadata.title;
    if (source_id && obs.profile_hint === 'tweet') wireMetadata.status_id = source_id;
    if (source_id && obs.profile_hint === 'youtube') wireMetadata.video_id = source_id;
    if (source_id && obs.locator && xArticleId(obs.locator)) wireMetadata.article_id = source_id;
    if (d.tweetMedia !== undefined) {
        if (obs.profile_hint !== 'tweet' || sensitivity !== 'public' || acquisition !== 'server_if_allowed' || !['auto','url'].includes(mode))
            fail('The media choice requires retrieval of an individual public X post.');
        wireMetadata.tweet_media = enumValue(d.tweetMedia, ['all','none'] as const);
    }
    if (Object.keys(wireMetadata).length > (caps.limits.metadataFields ?? 20) || Object.values(wireMetadata).some(v => byteLength(v) > 512)) fail('Metadata exceeds server limit.');
    const supplied = mode === 'content' || mode === 'paired';
    const content = supplied ? { text: str(obs.snapshot?.content, caps.limits.text) } : obs.snapshot ? { snapshot: { ...obs.snapshot, extractor: safeId(obs.snapshot.extractor), warnings: [...new Set([...obs.snapshot.warnings, ...obs.warnings])].slice(0,20) } } : {};
    if (!supplied && obs.snapshot && new Set([...obs.snapshot.warnings,...obs.warnings]).size > 20) fail('Too many provenance warnings.');
    const item: Record<string, unknown> = { item_id: '1', kind: 'web_capture', capture_intent: intent, acquisition_policy: acquisition, profile_hint: ['community','content'].includes(obs.profile_hint) ? 'generic' : obs.profile_hint, user_assessment: { confidence, ...(rationale ? { rationale } : {}) }, handling_intent: handling, ...(obs.locator ? { locator: obs.locator } : {}), observed_at: obs.observed_at, metadata: wireMetadata, ...content };
    if (post) {
        item.supplied_tweet=post;
        item.download_attachments=bool(d.downloadAttachments);
    }
    if (d.reprocess && caps.suppliedTweet && obs.profile_hint==='tweet') item.reprocess=true;
    if (d.bookmarkOnSave !== undefined && bool(d.bookmarkOnSave) && handling !== 'forward') {
        if (!caps.captureBookmarkOnSave) fail('Update the Docsrc server to bookmark on Save.');
        item.bookmark_on_save = true;
    }
    if (d.articleImages !== undefined) {
        if (!caps.xArticleImages || obs.snapshot?.extractor !== 'x_article_dom' || mode !== 'page' ||
            sensitivity !== 'public' || acquisition !== 'server_if_allowed') fail('Browser images require a public X Article capture.');
        const urls = articleImageUrls(obs.snapshot.content);
        const images = Object.entries(obj(d.articleImages));
        if (images.length > ARTICLE_IMAGES_MAX || images.some(([url, data]) => !urls.has(url) ||
            typeof data !== 'string' || !data.length || data.length > caps.limits.request || data.length % 4 ||
            !/^[A-Za-z0-9+/]+={0,2}$/.test(data))) fail('Invalid X Article image data.');
        if (images.length) item.x_article_images = Object.fromEntries(images);
    }
    if (d.tweetSnapshotFallback !== undefined) {
        if (d.tweetSnapshotFallback !== true || !caps.tweetSnapshotFallback || mode !== 'auto' ||
            sensitivity !== 'public' || acquisition !== 'server_if_allowed' || obs.profile_hint !== 'tweet' ||
            !source_id || obs.snapshot?.scope !== 'visible_post' || obs.snapshot.format !== 'text' ||
            obs.snapshot.extractor !== 'bounded_semantic_dom') fail('Fallback requires a matched visible post and public X retrieval.');
        item.tweet_snapshot_fallback = true;
    }
    if (d.tweetCaptionLanguage !== undefined) {
        if (!caps.tweetCaptions || !target.mechanisms?.includes('public_focal_post'))
            fail('Video captions are unavailable on this server.');
        if (obs.profile_hint !== 'tweet' || sensitivity !== 'public' || acquisition !== 'server_if_allowed' || !['auto','url'].includes(mode))
            fail('Video captions require retrieval of an individual public X post.');
        const language = str(d.tweetCaptionLanguage, 32);
        if (!/^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(language))
            fail('Enter a caption language code such as en or pt-BR.');
        item.tweet_caption_language = language;
    }
    if (d.youtubeAudioFallback !== undefined) {
        if (d.youtubeAudioFallback !== true || !caps.youtubeAudioFallback || obs.profile_hint !== 'youtube' ||
            mode !== 'url' || sensitivity !== 'public' || acquisition !== 'server_if_allowed')
            fail('Audio fallback requires a supported public YouTube URL capture.');
        item.youtube_audio_fallback = true;
    }
    if (d.largeMediaOverride !== undefined) {
        const mediaCapture = obs.profile_hint === 'tweet' && d.tweetMedia !== 'none' && ['auto','url'].includes(mode) ||
            obs.profile_hint === 'youtube' && mode === 'url';
        if (d.largeMediaOverride !== true || !caps.captureLargeMedia || !mediaCapture ||
            sensitivity !== 'public' || acquisition !== 'server_if_allowed')
            fail('The media size override requires retrieval of public X media or a public YouTube video.');
        item.large_media_override = true;
    }
    if (!target.assessment || (confidence === 'unassessed' && !rationale))
        delete item.user_assessment;

    const context: Envelope['context'] = {tags};
    if (note.trim()) {
        if (sharesUserContext(handling)) {
            if (!caps.captureUserContext) fail('Update Docsrc to forward User context, or clear the note to forward the capture.');
            context.user_context = note;
        } else {
            context.user_note = note;
        }
    }
    const result: Envelope = { schema_version: caps.version, capture_id: uuid(captureId), source_channel: 'firefox', submitted_at: iso(now), requested_destination: destination, sensitivity, context, items: [item] };
    if (byteLength(JSON.stringify(result)) > caps.limits.request)
        fail('Serialized request exceeds server limit.');
    return result;
}
const STATES = ['queued','leased','registered','needs_review','needs_reconciliation','failed','dismissed','blocked_clinical'] as const;
function bool(v: unknown): boolean { if (typeof v !== 'boolean') fail('Invalid status flag.'); return v; }
function nullable<T>(v: unknown, parse: (v: unknown) => T): T | null { return v === null ? null : parse(v); }
export function receipt(value: unknown, destination: string, expectedId?: string, expectedKey?: string, expectedItem = '1'): Receipt {
    const o = obj(value), id = uuid(o.capture_id);
    if (expectedId && id !== expectedId) fail('Receipt ID mismatch.');
    if (o.destination !== destination || !Array.isArray(o.items) || o.items.length !== 1) fail('Receipt does not match submission.');
    if (o.schema !== 'CaptureStatus/v2') fail('Unsupported status schema.');
    const key = safeId(o.request_key);
    if (expectedKey && key !== expectedKey) fail('Receipt request key mismatch.');
    const items = o.items.map(v => {
        const i = obj(v); if (i.client_item_id !== expectedItem) fail('Unexpected receipt item.');
        const revision = nullable(i.revision, v => { if (typeof v !== 'number' || !Number.isSafeInteger(v) || v < 0) fail('Invalid revision.'); return v; });
        return {
            id: uuid(i.item_id), client_id: expectedItem, state: enumValue(i.processing_state, STATES),
            reason: nullable(i.reason_code, safeId), version_id: nullable(i.source_version_id, uuid),
            handling_intent: enumValue(i.handling_intent, HANDLINGS),
            user_assessment: { confidence: enumValue(obj(i.assessment).confidence, CONFIDENCES) },
            coverage: nullable(i.coverage, v => safeId(v)), accepted_scope: safeId(i.accepted_scope),
            tweet_status_id:i.tweet_status_id===undefined?undefined:str(i.tweet_status_id,25),
            missing_attachments:i.missing_attachments===undefined?undefined:Array.isArray(i.missing_attachments)
                ?i.missing_attachments.map(k=>enumValue(k,['photo','gif','video','unknown'] as const)):fail('Invalid attachment result.'),
            video_results: videoResults(i.video_results),
            retrieval_state: enumValue(i.retrieval_state, ['requested','complete','failed','blocked','not_requested'] as const),
            delivery_state: enumValue(i.delivery_state, ['not_released','not_configured','pending','waiting','quarantined','acknowledged','revoked','unavailable'] as const),
            reference_state: enumValue(i.reference_state, ['saved','partially_saved','unknown','not_saved','staged','withdrawn','unavailable','vault_not_applicable'] as const),
            disposition: enumValue(i.disposition, ['retained','staged','filtered','forwarded'] as const),
            retention: enumValue(i.retention, ['available','deleted','unavailable'] as const),
            native_commit_verified: bool(i.native_commit_verified), already_saved: bool(i.already_saved), retryable: bool(i.retryable), payload_available: bool(i.payload_available),
            updated_at: iso(i.updated_at), revision, publication_state: enumValue(i.publication_state, ['unknown'] as const),
        };
    });
    return { id, destination, request_key: key, received_at: iso(o.received_at), items };
}
