import { identify, observedMedia, postIdentity, siteAccess, scopes, unchanged, matchesOriginal, inspectPost, type BatchRow, type Work, type Preview } from './batch.js';
import { videoSteps } from './video-results.js';
import { needsQuoteChains, type Options, type Capabilities, captureMatch, type Receipt, type Target, type Mode, type Observation, type Handling, validateOptions, validateToken, permissionPattern, dashboardUrl, uuid, obj, envelope, safeId, safeCaptureTag, fail, LIMITS, byteLength, locator } from './contracts.js';
import { discover, send, status, byRequest, captureProgress, CAPTURE_RETRY_ERRORS, CAPTURE_PHASES, MAX_CAPTURE_PHASES, type CapturePhase, ApiError, CompatibilityError, checkPermissions, request, ROUTES } from './api.js';
import { CAPTURE_CONTRACT_REVISION, compatibilityNotice, compatibilityVersions, type CaptureCompatibility } from './compatibility.js';
import { inspectTab, extract, locatorObservation } from './extraction.js';
import { attachArticleImages, captureDraft } from './capture-draft.js';
import { monitorProfile, monitoringPath, monitoringResult } from './monitoring.js';
import { RECENT_LIMIT, outcome, redactReceipt, type ReceiptEntry } from './receipt-status.js';
import { setToolbarProgress } from './toolbar-progress.js';
import type { CaptureProgress, PopupRoute, ContainerDefault } from './ui.js';

type Pin = { collection: string; principalId: string };
type Server = {
    id: string; label: string; options: Options; installationId: string;
    access: 'trusted' | 'token'; pins: Pin[]; lastCollection: string; locked: boolean;
};
type Grant = { principalId: string; token: string; base?: string };
type Connection = { opts: Options; token: string; capabilities: Capabilities; binding: string };
type Discovery = { live: Connection[]; error?: string; compatibility?: CaptureCompatibility };
type Pending = {
    profileId: string; base: string; binding: string; destination: string; id: string;
    body: string; requestDigest: string; attempts: number; nextAt: number; blocked: boolean; message: string;
    captureRevision?: number; failureDetail?: string;
};
type PendingSummary = Omit<Pending,'body'|'requestDigest'|'failureDetail'> & {label:string;submittedAt:string;operation:string};
const session = browser.storage.session, local = browser.storage.local;
// Only the compact index stays in memory. Each exact submission is stored
// separately, subject to Firefox storage and the server's per-request limit.
const outbox=new Map<string,PendingSummary>(), sending=new Map<string,CaptureProgress & {message:string}>();
const outboxKey=(id:string)=>'pending:'+id;
const awaitingReceipt='Sending; no durable receipt yet.';
const forwardInProgress='Docsrc is still processing this forward. Check status again when it finishes.';
let serial: Promise<unknown> = Promise.resolve();
function locked<T>(f: () => Promise<T>): Promise<T> { const next=serial.then(f,f); serial=next.catch(()=>{}); return next; }
const init=Promise.all([session.setAccessLevel?.({accessLevel:'TRUSTED_CONTEXTS'}),loadOutbox()]);
let connectionRevision=0, popupDiscovery=0;
const shortcutTabs=new Set<number>();
async function get<T>(area: StorageArea,key: string): Promise<T|undefined> { return (await area.get(key))[key] as T|undefined; }
async function servers(): Promise<Server[]> { return await get<Server[]>(local,'servers')??[]; }
async function activeId(): Promise<string|undefined> { return get<string>(local,'activeServer'); }
async function mappings():Promise<ContainerDefault[]> {
    return await get<ContainerDefault[]>(local,'containerDefaults')??[];
}
async function routeFor(tab?:Tab):Promise<PopupRoute> {
    const store=tab?.cookieStoreId;
    const defaults=await mappings();
    if(!store&&defaults.length) fail('Firefox could not identify this container. Reopen capture from the original tab.');
    const mapping=defaults.find(m=>m.store===store);
    return {store,tabId:tab?.id,mapping};
}
async function verifyRoute(route?:PopupRoute) {
    if(!route?.store)return;
    const current=(await mappings()).find(m=>m.store===route.store);
    if(current?.revision!==route.mapping?.revision)
        fail('Container default changed. Reopen the popup or retry the shortcut.');
}
async function active(route?:PopupRoute):Promise<Server|undefined> {
    const id=route?.profileId??route?.mapping?.profileId??await activeId();
    const server=(await servers()).find(s=>s.id===id);
    const destination=route?.profileId?route.destination:route?.mapping?.destination;
    return server&&destination?{...server,lastCollection:destination}:server;
}

function indexPending(p:Pending) {
    const {body,requestDigest,failureDetail,...summary}=p;
    let label='Captured content',submittedAt='',operation='Capture';
    try{
        const value=JSON.parse(body) as {submitted_at:string;items:{locator?:string;metadata?:{title?:string};
            handling_intent?:Handling; bookmark_on_save?:boolean}[]};
        const item=value.items[0];
        label=item?.metadata?.title||item?.locator||label;
        operation=item?.handling_intent==='forward'?'Forward':item?.handling_intent==='stage'?'Stage':
            item?.handling_intent==='save_and_forward'?'Save & forward':item?.bookmark_on_save?'Save and bookmark':'Save';
        submittedAt=value.submitted_at||'';
    }catch{/* An unreadable envelope remains visible for explicit discard. */}
    outbox.set(p.id,{...summary,label,submittedAt,operation});
}
async function loadOutbox() {
    const saved=await local.get(null);
    // Move the previous single entry without changing its bytes or destination.
    const prior=saved.pending as Pending|undefined;
    if(prior){
        const key=outboxKey(prior.id);
        if(!saved[key]){
            await local.set({[key]:prior});
            saved[key]=prior;
        }
        await local.remove('pending');
    }
    for(const [key,value] of Object.entries(saved)){
        if(key.startsWith('pending:'))indexPending(value as Pending);
    }
}
async function savePending(p:Pending) {
    await local.set({[outboxKey(p.id)]:p});
    indexPending(p);
}
async function removePending(id:string, completed=false) {
    await local.remove(outboxKey(id));
    outbox.delete(id);
    outboxChanged(completed);
}
function pending(id:string) {return get<Pending>(local,outboxKey(id));}
function outboxChanged(completed=false) {
    setToolbarProgress(sending.size>0);
    void browser.runtime.sendMessage({type:'outboxChanged',completed}).catch(()=>{});
}
function pendingCaptures() {
    return [...outbox.values()].sort((a,b)=>b.submittedAt.localeCompare(a.submittedAt)).map(p=>{
        const progress=sending.get(p.id);
        return {id:p.id,label:p.label,base:p.base,destination:p.destination,attempts:p.attempts,nextAt:p.nextAt,
            operation:p.operation,
            progress:progress&&{startedAt:progress.startedAt,phase:progress.phase,phases:progress.phases},
            blocked:p.blocked,working:!!progress,message:progress?.message??
                (p.message===awaitingReceipt?'No receipt confirmed. Check this attempt or retry it.':p.message)};
    });
}
async function putServer(server: Server) {
    const all=await servers();
    await local.set({servers:all.some(s=>s.id===server.id)?all.map(s=>s.id===server.id?server:s):[...all,server]});
}
const tokenKey=(id:string)=>'tokens:'+id, liveKey=(id:string)=>'live:'+id;
const compatibilityKey=(id:string)=>'capture-compatibility:'+id;
const historyKey=(id:string,collection:string)=>'recent:'+id+':'+collection;
async function connections(server:Server): Promise<Connection[]> {
    const live=server.locked?[]:await get<Connection[]>(session,liveKey(server.id))??[];
    return live.filter(c=>c.opts.base===server.options.base&&c.opts.installationId===server.installationId);
}
async function clearConnection(id: string) {
    connectionRevision++;
    const server=(await servers()).find(s=>s.id===id);
    if(server) await putServer({...server,locked:true});
    const keys=Object.keys(await session.get(null)).filter(k=>k===tokenKey(id)||k===liveKey(id)||k===compatibilityKey(id)||k.startsWith('recent:'+id+':'));
    if(keys.length)await session.remove(keys);
}
function profileName(value:unknown):string {
    if(typeof value!=='string'||!/^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$/.test(value)||value!==value.trim())
        fail('Enter a server name (1–48 letters, digits, spaces, underscores or hyphens).');
    return value;
}
async function sha(value:string) {
    const hash=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(value));
    return Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,'0')).join('');
}
function destinationBinding(server:Server,principalId:string,collection:string) {
    return sha([server.id,server.options.base,server.installationId,principalId,collection,server.access].join('\n'));
}
function receiptHistoryBinding(server:Server,principalId:string,collection:string) {
    return sha([server.id,server.installationId,principalId,collection,server.access].join('\n'));
}
async function connection(server:Server,grant:Grant,caps:Capabilities,collection:string):Promise<Connection> {
    const opts:Options={...server.options,installationId:server.installationId,principalId:grant.principalId,
        authentication:server.access==='trusted'?'trusted':'required',destination:collection};
    const binding=await destinationBinding(server,grant.principalId,collection);
    return {opts,token:grant.token,capabilities:caps,binding};
}
function verifyGrant(server:Server,grant:Grant,caps:Capabilities) {
    if(caps.installationId!==server.installationId||caps.principalId!==grant.principalId)
        fail('Server installation or capture principal changed. Check the address and capture token.');
    if(server.access==='trusted') {
        if(grant.token||caps.authentication!=='trusted'||caps.principalId!=='trusted-capture')
            fail('Server no longer grants credential-free capture.');
    } else if(!grant.token||caps.destinations.length!==1) {
        fail('Token must grant exactly one collection.');
    }
}
async function savedGrants(server:Server) {
    return (await get<Grant[]>(session,tokenKey(server.id))??[])
        .filter(grant=>grant.base===undefined||grant.base===server.options.base);
}
async function discoverConnections(server:Server, configured?:Grant[], verified?:{grant:Grant; caps:Capabilities}):Promise<Discovery> {
    const grants=server.access==='trusted'?[{principalId:'trusted-capture',token:''}]:
        configured??await savedGrants(server);
    const results=await Promise.allSettled(grants.map(async grant=>{
        const caps=verified?.grant.token===grant.token&&verified.grant.principalId===grant.principalId
            ?verified.caps:await discover({...server.options,installationId:server.installationId,
                principalId:grant.principalId,destination:''},grant.token);
        verifyGrant(server,grant,caps);
        const allowed=caps.destinations.filter(d=>server.access==='trusted'||
            server.pins.some(p=>p.collection===d.id&&p.principalId===grant.principalId));
        if(!allowed.length) fail('No configured authorized collections.');
        return Promise.all(allowed.map(d=>connection(server,grant,caps,d.id)));
    }));
    for(const result of results) {
        if(result.status==='rejected'&&result.reason instanceof CompatibilityError)
            return {live:[],compatibility:result.reason.compatibility};
    }
    const live=results.flatMap(x=>x.status==='fulfilled'?x.value:[]);
    // No cross-principal collection collision. Never use a fallback grant.
    if(new Set(live.map(x=>x.opts.destination)).size!==live.length)
        fail('Conflicting collection grants.');
    live.sort((a,b)=>a.opts.destination.localeCompare(b.opts.destination));
    const failure=results.find(x=>x.status==='rejected');
    const error=live.length?undefined:failure?.status==='rejected'&&failure.reason instanceof Error
        ?failure.reason.message:'Reconnect this server with its capture token in Settings.';
    return {live,error};
}
async function publishConnections(server:Server,{live,compatibility}:Discovery) {
    connectionRevision++;
    await session.set({[liveKey(server.id)]:live,[compatibilityKey(server.id)]:compatibility??null});
    // Implicit singleton is only for first selection. If a previously chosen
    // collection becomes unavailable, require an explicit new choice.
    if(!server.lastCollection&&live.length===1)
        await putServer({...server,lastCollection:live[0]!.opts.destination});
}
async function refreshServer(server:Server):Promise<string|undefined> {
    if(server.locked) return 'Server locked. Reconnect in Settings.';
    const discovery=await discoverConnections(server);
    await publishConnections(server,discovery);
    return discovery.error;
}
async function refreshPopupConnection(profileId:unknown,route?:PopupRoute) {
    const server=await active(route);
    if(!server||server.id!==profileId) return state(undefined,route);
    if(server.locked) return state('Server locked. Reconnect in Settings.',route);
    const mark=++popupDiscovery, revision=connectionRevision;
    const discovery=await discoverConnections(server);
    return locked(async()=>{
        const current=await active(route);
        if(mark!==popupDiscovery||revision!==connectionRevision||current?.id!==server.id||current.locked) return state(undefined,route);
        await publishConnections(current,discovery);
        return state(discovery.error,route);
    });
}
async function reconnectActive() {
    const server=await active();
    const error=server?await refreshServer(server):undefined;
    return state(error);
}
async function requireConnection(route?:PopupRoute) {
    const server=await active(route);
    if(!server) fail('Connect to a server in Settings.');
    const a=(await connections(server)).find(c=>c.opts.destination===server.lastCollection);
    if(!a) fail('Choose an authorized collection or reconnect this server in Settings.');
    await checkPermissions(a.opts.base);
    return {server,opts:a.opts,a};
}
// A confirmed rejection has no receipt to refresh. Keep only its bounded
// diagnostic and operation in the same destination-scoped session history.
type Rejection = Pick<ReceiptEntry,'base'|'binding'|'historyBinding'|'clientKey'|'submittedAt'|'requestDigest'|'checkedAt'> &
    {destination:string; rejection:string; operation:string};
type HistoryEntry = ReceiptEntry | Rejection;
function publicReceipt(entry:HistoryEntry) {
    if('rejection' in entry)return {id:entry.clientKey,destination:entry.destination,checkedAt:entry.checkedAt,
        stale:false,rejected:true,outcome:{label:'Failed' as const,detail:entry.operation+' · '+entry.rejection},items:[]};
    const r=entry.receipt;
    return {id:r.id,destination:r.destination,checkedAt:entry.checkedAt,stale:entry.stale===true||!entry.checkedAt,
        outcome:outcome(r.items[0]!,entry.requestedRetrieval),
        items:r.items.map(i=>({id:i.id,client_id:i.client_id,state:i.state,reason:i.reason,version_id:i.version_id,
            handling_intent:i.handling_intent,confidence:i.user_assessment?.confidence,coverage:i.coverage,
            video_results:i.video_results,retrieval_state:i.retrieval_state,delivery_state:i.delivery_state,reference_state:i.reference_state,
            disposition:i.disposition,retention:i.retention,accepted_scope:i.accepted_scope,native_commit_verified:i.native_commit_verified,
            retryable:i.retryable,payload_available:i.payload_available}))};
}
async function recentFor(server:Server,a:Connection):Promise<HistoryEntry[]> {
    const recent=await get<HistoryEntry[]>(session,historyKey(server.id,a.opts.destination))??[];
    const historyBinding=recent.some(e=>e.historyBinding)
        ?await receiptHistoryBinding(server,a.capabilities.principalId,a.opts.destination):null;
    return recent.filter(e=>((e.base===a.opts.base&&e.binding===a.binding)||(historyBinding&&e.historyBinding===historyBinding))
        &&('rejection' in e?e.destination===a.opts.destination:
            e.receipt.request_key===e.clientKey&&e.receipt.destination===a.opts.destination))
        .slice(0,RECENT_LIMIT);
}
async function saveRecent(server:Server,a:Connection,entries:HistoryEntry[]) {
    await session.set({[historyKey(server.id,a.opts.destination)]:entries.slice(0,RECENT_LIMIT).map(e=>'rejection' in e?e:{...e,receipt:redactReceipt(e.receipt)})});
}
async function state(connectionError?:string,route?:PopupRoute) {
    const all=await servers(),server=await active(route);
    const live=server?await connections(server):[];
    const selected=live.find(c=>c.opts.destination===server?.lastCollection);
    const recent=server&&selected?(await recentFor(server,selected)).map(publicReceipt):[];
    const opts=server?{...server.options,installationId:server.installationId,destination:selected?.opts.destination??'',
        principalId:selected?.opts.principalId,authentication:server.access==='trusted'?'trusted' as const:'required' as const}:undefined;
    const cap=selected?.capabilities??live[0]?.capabilities;
    const capabilities=cap?{...cap,destinations:live.flatMap(c=>c.capabilities.destinations.filter(d=>d.id===c.opts.destination))}:undefined;
    const compatibility=cap?.compatibility??(server?await get<CaptureCompatibility|null>(session,compatibilityKey(server.id)):undefined)??undefined;
    const dashboard=opts&&dashboardUrl(opts.base,opts.dashboardPath);
    if(route?.mapping&&!route.profileId&&!selected&&!connectionError)
        connectionError='Container default unavailable. Reconnect in Settings or choose another destination.';
    return {route,mappings:route?undefined:await mappings(),options:opts,connected:live.length>0,connectionError,capabilities,compatibility,pendingCaptures:pendingCaptures(),last:recent[0],recent,
        profiles:all.map(s=>({id:s.id,label:s.label,base:s.options.base,destination:s.lastCollection,access:s.access})),
        activeProfile:server?.id,viewBinding:selected?.binding,
        dashboard:dashboard&&opts?.destination?dashboard+'#collection='+encodeURIComponent(opts.destination):dashboard};
}
async function preserveHistoryForAddressChange(server:Server) {
    const stored=await session.get(null), updates:Record<string,HistoryEntry[]>={};
    const prefix='recent:'+server.id+':';
    for(const [key,value] of Object.entries(stored)){
        if(!key.startsWith(prefix))continue;
        const collection=key.slice(prefix.length);
        const principalId=server.access==='trusted'?'trusted-capture':server.pins.find(p=>p.collection===collection)?.principalId;
        if(!principalId)continue;
        const binding=await destinationBinding(server,principalId,collection);
        const historyBinding=await receiptHistoryBinding(server,principalId,collection);
        updates[key]=(value as HistoryEntry[]).map(entry=>entry.base===server.options.base&&entry.binding===binding
            ?{...entry,historyBinding}:entry);
    }
    return updates;
}
async function saveServer(raw:unknown,rawToken:unknown,rawName:unknown,profileId:unknown) {
    const opts=validateOptions(raw),label=profileName(rawName),token=rawToken===''?'':validateToken(rawToken);
    const all=await servers(),existing=profileId===''?undefined:all.find(s=>s.id===profileId);
    if(profileId!==''&&!existing) fail('This server profile is no longer available. Reopen Settings.');
    if(all.some(s=>s.id!==existing?.id&&s.label===label)) fail('A server profile already uses this name.');
    if(!existing&&all.length>=32) fail('Server profile limit reached (32 per server).');
    delete opts.installationId;delete opts.principalId;delete opts.authentication;
    opts.destination='';
    const moved=!!existing&&existing.options.base!==opts.base;
    if(moved&&await outstanding(existing.id))
        fail('Resolve this server’s pending submissions before changing its address.');
    if(existing?.access==='trusted'&&token) fail('This profile uses trusted access. Set up a separate profile for token access.');
    if(moved&&existing?.access==='token'&&!token) fail('Enter a capture token to verify this server at its new address.');
    if(existing&&!moved&&!token){
        const server={...existing,label,options:{...opts,dashboardPath:opts.dashboardPath||existing.options.dashboardPath||'/'}};
        const live=(await connections(existing)).map(c=>({...c,opts:{...c.opts,dashboardPath:server.options.dashboardPath,
            publicDefault:opts.publicDefault,development:opts.development}}));
        await putServer(server);
        await local.set({activeServer:server.id});
        const compatibility=await get<CaptureCompatibility>(session,compatibilityKey(server.id));
        await publishConnections(server,{live,compatibility});
        // Save is also the explicit reconnect action for a locked trusted profile.
        if(server.locked&&server.access==='trusted'){
            const unlocked={...server,locked:false};
            const refreshed=await discoverConnections(unlocked);
            if(refreshed.live.length)await putServer(unlocked);
            await publishConnections(unlocked,refreshed);
            return {...await state(refreshed.error),statusMessage:'Server settings saved.'};
        }
        return {...await state(),statusMessage:'Server settings saved.'};
    }
    const caps=await discover(opts,token),access:Server['access']=token?'token':'trusted';
    if(!caps.destinations.length) fail('Server grants no collections.');
    if(existing&&existing.installationId!==caps.installationId)
        fail('This address belongs to a different Docsrc installation. Add it as a new server to keep this profile’s history.');
    if(all.some(s=>s.id!==existing?.id&&s.options.base===opts.base&&s.installationId===caps.installationId&&s.access===access))
        fail('This server is already configured. Select its existing entry.');
    const grant:Grant={principalId:caps.principalId,token,base:opts.base};
    const server:Server={id:existing?.id??crypto.randomUUID(),label,options:{...opts,dashboardPath:opts.dashboardPath||caps.dashboardPath||'/'},
        installationId:caps.installationId,access,pins:existing?.pins??[],lastCollection:existing?.lastCollection??'',locked:false};
    verifyGrant(server,grant,caps);
    if(access==='token') {
        const collection=caps.destinations[0]!.id;
        const prior=server.pins.find(x=>x.collection===collection);
        if(prior&&prior.principalId!==grant.principalId)
            fail('This token belongs to a different capture principal. Use a token for the original principal to keep its history and pending captures.');
        if(!prior&&server.pins.length>=32) fail('Capture credential limit reached (32 per server).');
        server.pins=[...server.pins.filter(x=>x.collection!==collection),{collection,principalId:grant.principalId}];
    }
    const previous=existing?await savedGrants(existing):[];
    const grants=access==='token'?[...(moved?[]:previous).filter(g=>g.principalId!==grant.principalId),grant]:[];
    const discovery=await discoverConnections(server,grants,{grant,caps});
    const history=moved&&existing?await preserveHistoryForAddressChange(existing):{};
    // Bind the old tokens before changing the recorded address. An
    // interrupted save cannot send either set of tokens to the other address.
    const transitioning=moved&&existing?[...previous.map(g=>({...g,base:existing.options.base})),...grants]:grants;
    await session.set({...history,[tokenKey(server.id)]:transitioning});
    await putServer(server);
    if(moved)await session.set({[tokenKey(server.id)]:grants});
    await local.set({activeServer:server.id});
    await publishConnections(server,discovery);
    if(existing&&permissionPattern(existing.options.base)!==permissionPattern(opts.base)&&
       !all.some(s=>s.id!==server.id&&permissionPattern(s.options.base)===permissionPattern(existing.options.base)))
        await browser.permissions.remove({origins:[permissionPattern(existing.options.base)]}).catch(()=>false);
    return {...await state(discovery.error),statusMessage:moved&&access==='token'&&server.pins.length>1?
        'Server address saved. Re-enter the other collection tokens for this address.':'Server settings saved.'};
}
async function switchServer(id:string,deferDiscovery=false,route?:PopupRoute) {
    const server=(await servers()).find(s=>s.id===id);
    if(!server) fail('Unknown server.');
    if(route?.mapping) route={...route,profileId:id,destination:id===route.mapping.profileId?route.mapping.destination:server.lastCollection};
    else await local.set({activeServer:id});
    return state(deferDiscovery?undefined:await refreshServer(server),route);
}
async function selectCollection(id:unknown,collection:unknown,route?:PopupRoute) {
    const server=await active(route),dest=safeId(collection);
    if(!server||server.id!==id) fail('Server selection changed. Reopen the popup.');
    if(!(await connections(server)).some(c=>c.opts.destination===dest)) fail('Collection is not authorized on this server.');
    if(route?.mapping) route={...route,profileId:server.id,destination:dest};
    else await putServer({...server,lastCollection:dest});
    return state(undefined,route);
}
async function pendingConnection(p:Pending) {
    const server=(await servers()).find(s=>s.id===p.profileId&&s.options.base===p.base);
    const a=server&&(await connections(server)).find(c=>c.opts.destination===p.destination&&c.binding===p.binding);
    if(!server||!a) fail('Reconnect this submission’s original server and collection in Settings.');
    if(p.requestDigest!==await sha(p.body)||byteLength(p.body)>LIMITS.request)
        fail('The stored request bytes have changed. Check the server receipt before discarding.');
    return {server,opts:a.opts,a};
}
async function acceptReceipt(server:Server,a:Connection,p:Pending,r:Receipt) {
    const request=JSON.parse(p.body) as {submitted_at:string;items:{handling_intent:string;acquisition_policy:string;snapshot?:{extractor:string}}[]};
    const submitted=request.items[0]!;
    if(r.request_key!==p.id||r.items[0]!.handling_intent!==submitted.handling_intent)
        fail('Receipt binding mismatch.');
    const last:ReceiptEntry={base:p.base,binding:p.binding,clientKey:p.id,submittedAt:request.submitted_at,
        requestDigest:p.requestDigest,receipt:r,checkedAt:Date.now(),
        requestedRetrieval:submitted.acquisition_policy==='server_if_allowed'&&submitted.snapshot?.extractor!=='x_article_dom'};
    const history=await recentFor(server,a);
    await saveRecent(server,a,[last,...history.filter(e=>e.clientKey!==p.id)]);
    await settleBatch(p.id,r);
    await removePending(p.id,true);
    return outcome(r.items[0]!,last.requestedRetrieval).message;
}
async function checkPending(id:string,route?:PopupRoute) {
    const p=await pending(id);
    if(!p||sending.has(id)) return state(undefined,route);
    const {opts,a}=await pendingConnection(p);
    const result=await byRequest(opts,a.token,p.id,p.destination,p.requestDigest);
    if(!result)return {...await state(undefined,route),statusMessage:'Docsrc has no receipt for this exact submission.'};
    const item=result.items[0]!;
    const forward=item.handling_intent==='forward'||item.handling_intent==='save_and_forward';
    return locked(async()=>{
        const current=await pending(id);
        if(!current||current.requestDigest!==p.requestDigest||current.attempts!==p.attempts||sending.has(id)) return state(undefined,route);
        const connection=await pendingConnection(current);
        if(item.state==='needs_reconciliation'){
            if(!forward)return {...await state(undefined,route),statusMessage:'Docsrc has the request, but it has no confirmed result yet.'};
            if(item.reason==='capture_in_progress'){
                if(!current.blocked){
                    await savePending({...current,blocked:true,message:forwardInProgress});
                    outboxChanged();
                }
                return {...await state(undefined,route),statusMessage:forwardInProgress};
            }
            const previous=current.failureDetail?current.failureDetail+' ':'';
            const serverRevision=connection.a.capabilities.compatibility?.serverRevision;
            const compatible=current.captureRevision===undefined||serverRevision===undefined||current.captureRevision===serverRevision;
            if(item.retryable&&item.reason==='not_finalized'&&current.attempts<5&&compatible){
                const message=previous+'No delivery was confirmed for this request. Use Retry same request to try again.';
                if(current.blocked){
                    await savePending({...current,blocked:false,message});
                    outboxChanged();
                }
                return {...await state(undefined,route),statusMessage:message};
            }
            return {...await state(undefined,route),statusMessage:previous+'Docsrc has no confirmed delivery for this request.'};
        }
        const statusMessage=await acceptReceipt(connection.server,connection.a,current,result);
        return {...await state(undefined,route),statusMessage};
    });
}
async function attempt(id:string,route?:PopupRoute) {
    const {p,server,opts,a}=await locked(async()=>{
        const p=await pending(id);
        if(!p) fail('This submission is no longer pending.');
        if(sending.has(id)) fail('This submission is already sending.');
        if(p.blocked||p.attempts>=5) fail('This submission needs a status check before you discard its local copy.');
        if(Date.now()<p.nextAt) fail('Retry after '+new Date(p.nextAt).toLocaleTimeString()+'.');
        const bound=await pendingConnection(p);
        p.attempts++;
        p.message=awaitingReceipt;
        delete p.failureDetail;
        await savePending(p);
        sending.set(id,{startedAt:Date.now(),message:p.attempts>1?'Checking for a receipt…':'Waiting for Docsrc…'});
        outboxChanged();
        return {p,...bound};
    });
    let receipt:Receipt|undefined,error:unknown;
    try {
        // Reconcile the original request before replay after a crash/lost reply.
        const prior=p.attempts>1?await byRequest(opts,a.token,p.id,p.destination,p.requestDigest):undefined;
        if(prior&&prior.items[0]?.state!=='needs_reconciliation')receipt=prior;
        else if(prior?.items[0]?.reason==='capture_in_progress')throw new ApiError(forwardInProgress,409);
        else {
            const response=await sendWithProgress(p,opts,a);
            if(response.items[0]?.state==='needs_reconciliation')
                throw new ApiError('Docsrc has no confirmed result for this request. Check its status before retrying.');
            receipt=response;
        }
    }catch(e){error=e;}
    return locked(async()=>{
        sending.delete(id);
        setToolbarProgress(sending.size>0);
        if(!outbox.has(id)) return state(undefined,route);
        if(receipt){
            try{
                // Settings may have been locked or changed while the network
                // request was in flight. Keep the outbox entry in that case.
                await pendingConnection(p);
                const statusMessage=await acceptReceipt(server,a,p,receipt);
                return {...await state(undefined,route),completedCapture:id,statusMessage};
            }catch(e){error=e;}
        }
        const e=error instanceof ApiError?error:new ApiError('Receipt not confirmed. Check this attempt before discarding.');
        if(e.code==='already_saved_for_staging'||e.code==='capture_rejected'){
            const summary=outbox.get(id)!;
            const failed:Rejection={base:p.base,binding:p.binding,clientKey:id,requestDigest:p.requestDigest,
                destination:p.destination,submittedAt:summary.submittedAt,checkedAt:Date.now(),
                operation:summary.operation,rejection:e.message};
            try{
                const bound=await pendingConnection(p);
                const history=await recentFor(bound.server,bound.a);
                await saveRecent(bound.server,bound.a,[failed,...history.filter(entry=>entry.clientKey!==id)]);
                await settleBatch(id,undefined,e.message);
                await removePending(id,true);
            }catch{
                // A lock or storage failure must not erase the only evidence of rejection.
                await savePending({...p,blocked:true,message:e.message});
                outboxChanged();
            }
            return {...await state(undefined,route),submissionError:e.message};
        }
        p.blocked=![0,401,403,429,500,502,503,504].includes(e.status)||p.attempts>=5;
        p.nextAt=Date.now()+Math.max(e.retryAfter,Math.min(60000,1000*2**p.attempts)+Math.floor(Math.random()*1000));
        let message=e.message;
        if(e.code&&CAPTURE_RETRY_ERRORS.has(e.code)) p.failureDetail=e.message;
        if(e instanceof CompatibilityError){
            message+=' '+compatibilityVersions(e.compatibility)+'.';
            if(e.compatibility.update) await publishConnections(server,{live:[],compatibility:e.compatibility});
        } else if(e.status===422&&!p.failureDetail&&a.capabilities.compatibility?.serverRevision===undefined){
            const compatibility=a.capabilities.compatibility??{};
            message='Docsrc rejected the capture. '+compatibilityNotice(compatibility)+' '+compatibilityVersions(compatibility)+'.';
        }
        p.message=message+(p.blocked?' Replay blocked.':' Retry sends identical bytes.');
        await savePending(p);
        outboxChanged();
        return {...await state(undefined,route),statusMessage:p.message};
    });
}

async function sendWithProgress(p:Pending,opts:Options,a:Connection):Promise<Receipt> {
    const waiting='Waiting for Docsrc…';
    let history:CapturePhase[]=[];
    function showProgress(message:string,phase?:CapturePhase) {
        const current=sending.get(p.id);
        if(!current || current.message===message && current.phase===phase && current.phases===history)return;
        sending.set(p.id,{...current,message,phase,phases:history});
        outboxChanged();
    }
    showProgress(waiting);
    if(!a.capabilities.captureProgress)return send(opts,a.token,p.body,p.destination,undefined,p.captureRevision);

    const controller=new AbortController();
    const interval=2500;
    let confirmedAt=-Infinity;
    let timer=setTimeout(()=>void refreshPhase(),550);
    async function refreshPhase() {
        try {
            const {phase,phases}=await captureProgress(opts,a.token,p.id,p.requestDigest,controller.signal);
            if(controller.signal.aborted)return;
            if(phase){
                confirmedAt=performance.now();
                // Older servers report only the current phase.
                if(phases){
                    if(phases.join()!==history.join())history=phases;
                }else if(phase!==history.at(-1)){
                    history=[...history,phase].slice(-MAX_CAPTURE_PHASES);
                }
                const savingBookmark=phase==='saving'&&outbox.get(p.id)?.operation==='Save and bookmark';
                showProgress(savingBookmark?'Saving and bookmarking…':CAPTURE_PHASES[phase],phase);
            } else if(confirmedAt!==-Infinity){
                showProgress('Confirming receipt…');
            }
        } catch {
            if(!controller.signal.aborted&&performance.now()-confirmedAt>3*interval)showProgress(waiting);
        } finally {
            if(!controller.signal.aborted)timer=setTimeout(()=>void refreshPhase(),interval);
        }
    }
    try {
        return await send(opts,a.token,p.body,p.destination,()=>performance.now()-confirmedAt<3*interval,p.captureRevision);
    } finally {
        controller.abort();
        clearTimeout(timer);
    }
}
async function submit(input:unknown,profileId:unknown,binding:unknown,route?:PopupRoute) {
    await verifyRoute(route);
    const {server,opts,a}=await requireConnection(route);
    if(profileId!==server.id||binding!==a.binding) fail('Destination changed. Reopen the capture before submitting.');
    const draft=obj(input);
    if(draft.destination!==opts.destination) fail('Collection selection changed. Reopen capture.');
    const key=uuid(draft.clientKey),previous=(await recentFor(server,a)).find(e=>e.clientKey===key);
    if(outbox.has(key)) fail('This capture already has a submission. Check it under Pending submissions.');
    const body=JSON.stringify(envelope(draft,a.capabilities,key,previous?.submittedAt??new Date().toISOString()));
    const requestDigest=await sha(body);
    if(previous) {
        if(previous.requestDigest!==requestDigest) fail('Request key conflict. Start a new capture to submit a different input.');
        if('rejection' in previous)return {...await state(undefined,route),submissionError:previous.rejection};
        return {...await state(undefined,route),completedCapture:key};
    }
    const p:Pending={profileId:server.id,base:opts.base,binding:a.binding,destination:opts.destination,
        id:key,body,requestDigest,captureRevision:CAPTURE_CONTRACT_REVISION,
        attempts:0,nextAt:0,blocked:false,message:'Ready to send.'};
    // Persist exact bytes before any POST. A failed disk write sends nothing.
    try{await savePending(p);}
    catch{fail('Firefox could not store this capture. Check browser storage or resolve entries under Pending submissions.');}
    return undefined;
}
async function targetForPopup(route?:PopupRoute): Promise<Target> {
    const [tab] = await browser.tabs.query({active:true,currentWindow:true});
    if(route&&(route.tabId!==tab?.id||route.store!==tab?.cookieStoreId)) fail('Active tab changed. Reopen the popup.');
    return tab ? inspectTab(tab,'auto') : {mode:'auto',error:'No active page.'};
}
async function shortcutConnection(route?:PopupRoute) {
    const server=await active(route);
    if(!server) fail('Connect to a server in Docsrc Settings.');
    if(server.locked) fail('Reconnect this server in Docsrc Settings.');
    const revision=connectionRevision;
    const discovery=await discoverConnections(server);
    return locked(async()=>{
        const current=await active(route);
        if(!current||current.locked||current.id!==server.id||current.options.base!==server.options.base||
            current.lastCollection!==server.lastCollection||current.installationId!==server.installationId)
            fail('Destination changed. Press the shortcut again.');
        if(revision===connectionRevision) await publishConnections(current,discovery);
        if(discovery.compatibility) throw new CompatibilityError(discovery.compatibility);
        if(discovery.error) fail(discovery.error);
        const bound=await requireConnection(route);
        if(!discovery.live.some(a=>a.binding===bound.a.binding&&a.token===bound.a.token))
            fail('Destination changed. Press the shortcut again.');
        return bound;
    });
}
function shortcutFeedback(tabId:number,badge:string,title:string) {
    const action=browser.action;
    if(!action) return;
    void action.setBadgeText({tabId,text:badge}).catch(()=>{});
    void action.setTitle({tabId,title:'Docsrc · '+title}).catch(()=>{});
}
async function captureShortcut(command: string, tab?: Tab) {
    const handling = command === 'save-article' ? 'retain' : command === 'forward-article' ? 'forward' : undefined;
    if (!handling || tab?.id === undefined || tab.incognito || shortcutTabs.has(tab.id)) return;
    const {id:tabId,url}=tab, clientKey=crypto.randomUUID();
    const operation=handling==='forward'?'Forward':'Save';
    let destination='';
    shortcutTabs.add(tabId);
    shortcutFeedback(tabId,'…',operation+' · Checking destination');
    try {
        await init;
        const current=await browser.tabs.get(tabId);
        if(!url||current.url!==url||current.incognito) fail('The article tab changed. Press the shortcut again.');
        const target=await inspectTab(tab,'auto');
        if(target.error||!target.url) fail(target.error||'Open an article tab first.');
        const profile=monitorProfile(target.url);
        if(profile) fail(profile.kind==='youtube'?'Open Docsrc to monitor this channel, or open a video to capture it.':'Author profiles are monitoring-only. Open an article or an individual post.');
        const subscriber=target.substackPost && target.privateSignals && handling==='retain';
        if(target.privateSignals && !subscriber) fail('This page may be private. Open the popup to review the capture.');
        if(tab.cookieStoreId&&current.cookieStoreId!==tab.cookieStoreId)
            fail('Tab container changed. Retry the shortcut.');
        const route=await routeFor(current);
        const {server,opts,a}=await shortcutConnection(route);
        const collection=a.capabilities.destinations.find(d=>d.id===opts.destination);
        if(!collection?.handling.includes(handling)) fail(operation+' is unavailable in the selected collection.');
        destination=' · '+server.label+' / '+collection.label;
        shortcutFeedback(tabId,'…',operation+destination);
        const mode=target.selectionAvailable?'selection':subscriber?'page':'auto';
        const sensitivity=subscriber?'restricted':'public';
        const observation=await extract(target,mode,sensitivity,a.capabilities.limits);
        const draft=captureDraft({destination:opts.destination, mode, sensitivity, handling,
            observation, note:'', tags:[]},a.capabilities,'auto');
        if (draft.observation.profile_hint==='tweet'&&draft.acquisition==='server_if_allowed'&&
            (draft.mode==='auto'||draft.mode==='url')) {
            draft.tweetMedia='all';
            if(a.capabilities.tweetCaptions&&collection.mechanisms?.includes('public_focal_post')) draft.tweetCaptionLanguage='en';
        }
        await attachArticleImages(draft,a.capabilities,clientKey);
        await locked(async()=>{
            const current=await browser.tabs.get(tabId);
            if(current.url!==url||current.incognito) fail('The article tab changed. Press the shortcut again.');
            if(current.cookieStoreId!==route.store) fail('Tab container changed. Retry the shortcut.');
            await submit({...draft,clientKey},server.id,a.binding,route);
        });
        const result=await attempt(clientKey,route);
        if('completedCapture' in result && result.completedCapture===clientKey) {
            const receipt=result.last?.id===clientKey?result.last:undefined;
            const label=receipt?.outcome.label??'Receipt received';
            const warning=videoSteps(receipt?.items[0]?.video_results).find(step=>step.tone==='warn');
            const badge=!warning&&['Saved','Already saved','Forward queued','Forwarded'].includes(label)?'✓':'!';
            shortcutFeedback(tabId,badge,label+destination+(warning?' · '+warning.text:''));
        } else {
            const message='submissionError' in result ? result.submissionError :
                ('statusMessage' in result?result.statusMessage+' ':'')+'Check Pending submissions in the popup.';
            shortcutFeedback(tabId,'!',operation+destination+' · '+message);
        }
    } catch(e) {
        const message=e instanceof CompatibilityError?e.message+' '+compatibilityVersions(e.compatibility)+'.':
            e instanceof Error?e.message:'Capture could not be confirmed.';
        shortcutFeedback(tabId,'!',operation+destination+' · '+message+(outbox.has(clientKey)?' Check Pending submissions in the popup.':''));
    } finally {
        shortcutTabs.delete(tabId);
    }
}
async function contextAction(info: MenuInfo, tab?: Tab) {
    if (!tab || tab.incognito)
        return;
    let t: Target;
    const mode: Mode = info.menuItemId === 'capture-link' ? 'url' : info.menuItemId === 'capture-selection' ? 'selection' : 'auto';
    if ((info.frameId ?? 0) !== 0)
        t = { mode, error: 'Subframe capture is unsupported.' };
    else if (mode === 'url') {
        try {
            if (!info.linkUrl)
                throw Error('No link target.');
            const o = locatorObservation(info.linkUrl);
            t = { mode, linkTarget: true, url: o.locator, observation: o };
        }
        catch (e) {
            t = { mode, error: (e as Error).message };
        }
    }
    else {
        t = await inspectTab(tab, mode);
        if (info.pageUrl && tab.url !== info.pageUrl)
            t = { mode, error: 'The selected tab navigated.' };
        if (t.url && mode === 'selection' && !monitorProfile(t.url)) {
            try {
                t.observation = await extract(t, mode, 'unknown');
            }
            catch (e) {
                t.error = (e as Error).message;
            }
        }
    }
    const id = crypto.randomUUID();
    await session.set({ context: { id, target: t, store:tab.cookieStoreId, expires: Date.now() + 10 * 60 * 1000 } });
    await browser.tabs.create({ url: browser.runtime.getURL('popup.html') + '#' + id });
}

type BatchState=import('./batch.js').Batch;
let running=false;
let batchError:string|undefined;
const batchKey='tweetBatch';
const readBatch=()=>get<BatchState>(local,batchKey);
async function outstanding(profile:string){
    return [...outbox.values()].some(p=>p.profileId===profile)||
        (await readBatch())?.rows.some(r=>r.profile===profile&&['queued','working'].includes(r.state));
}
async function writeBatch(batch:BatchState) {
    if(batch.rows.every(row=>['saved','unchanged','skipped','staged','unverified'].includes(row.state))){
        batch.options.note='';
        batch.options.tags=[];
    }
    if(byteLength(JSON.stringify(batch))>LIMITS.request)fail('Batch exceeds the local request budget. Highlight fewer tabs.');
    await local.set({[batchKey]:batch});
}

async function checkpoint(id:string,index:number,row:Work){
    await locked(async()=>{
        const current=await readBatch();
        if(current?.id!==id)fail('Batch replaced.');
        current.rows[index]=row;
        await writeBatch(current);
    });
}

async function verifyMembers(row:BatchRow){
    const defaults=await mappings();
    for(const tab of row.tabs){
        if(defaults.find(m=>m.store===tab.store)?.revision!==tab.mappingRevision)
            fail('Container mapping changed. Preview the posts again.');
        await unchanged(tab);
    }
}

async function previewBatch(selected:boolean,route?:PopupRoute):Promise<Preview>{
    const tabs=(await scopes(route,selected))[selected?'selected':'all'];
    const rows:BatchRow[]=[];
    for(const tab of tabs){
        const row:BatchRow={tabs:[tab],route:{},binding:'',profile:'',label:'',excerpt:'',attachments:[],saved:false,supported:false};
        try{
            const original=await routeFor({id:tab.id,cookieStoreId:tab.store});
            tab.mappingRevision=original.mapping?.revision;
            row.route=original.store!==route?.store?original:{...original,profileId:route?.profileId??route?.mapping?.profileId,
                destination:route?.destination??route?.mapping?.destination};
            const server=await active(row.route);
            if(!server)fail('Connect this container in Settings, then preview again.');
            if(!(await connections(server)).length&&!server.locked)await refreshServer(server);
            const {opts,a}=await requireConnection(row.route);
            row.profile=server.id;
            row.binding=a.binding;
            row.label=server.label+' / '+opts.destination;
            row.route={...original,profileId:server.id,destination:opts.destination};
            const {post}=await inspectPost(tab,a.capabilities.limits.snapshot);
            row.supported=post.privacy==='public'||!!a.capabilities.suppliedTweet&&
                (!(post.parents||post.replies||post.quote)||!!a.capabilities.suppliedTweetThread)&&
                (!needsQuoteChains(post)||!!a.capabilities.suppliedTweetNestedQuotes);
            row.digest=await sha(JSON.stringify(post));
            row.identity=await sha(postIdentity(post));
            row.excerpt='@'+post.handle+' · '+post.text.slice(0,100);
            row.privacy=post.privacy;
            row.attachments=observedMedia(post).map(m=>m.kind+(m.url?'':' unavailable'));
            if(a.capabilities.captureLookup){
                const r=await request(opts,a.token,ROUTES.captureLookup,JSON.stringify({locator:"https://x.com/"+post.handle+"/status/"+post.status_id}));
                const history=captureMatch(r.data,opts.destination);
                row.saved=history.tweetSaved??history.saved;
                row.history=row.saved?'Saved':history.status??'Not saved';
            }else row.history='History unavailable';
        }catch(e){row.error=(e as Error).message;}
        const duplicate=row.binding&&rows.find(other=>other.binding===row.binding&&other.tabs[0]!.status===tab.status);
        if(duplicate){
            duplicate.tabs.push(tab);
            if(row.error||row.digest!==duplicate.digest)duplicate.error='Duplicate observations differ. Select one tab and retry.';
        }else rows.push(row);
    }
    const preview={id:crypto.randomUUID(),activeTab:route?.tabId,rows};
    if(byteLength(JSON.stringify(preview))>LIMITS.request)fail('Highlight fewer tabs to fit the request budget.');
    await session.set({tweetPreview:preview});
    return preview;
}

async function settleBatch(key:string,receipt?:Receipt,message?:string){
    const batch=await readBatch(), row=batch?.rows.find(r=>r.key===key);
    if(!batch||!row)return;
    const item=receipt?.items[0];
    if(!item){
        row.state='failed';row.message=message;
    }else if(item.reference_state==='staged'&&item.state==='needs_review'&&item.handling_intent==='stage'&&
        (!item.tweet_status_id||item.tweet_status_id===row.tabs[0]!.status)&&item.accepted_scope!=='visible_post_fallback'){
        row.state='staged';
        row.message=item.missing_attachments?.length?'Missing '+item.missing_attachments.join(', '):undefined;
    }else if(item.handling_intent!=='retain'||item.disposition!=='retained'||!item.payload_available||
        item.state!=='registered'||!item.native_commit_verified||!item.coverage||
        !(item.reference_state==='saved'||item.reference_state==='partially_saved'&&item.missing_attachments?.length)||
        item.retrieval_state!==(row.public?'complete':'not_requested')||
        !item.version_id||item.retention!=='available'||item.tweet_status_id!==row.tabs[0]!.status||
        !item.missing_attachments||item.accepted_scope!==(row.public?'retrieved':'supplied_tweet')){
        row.state='unverified';row.message='Check the Library. Native post or media not confirmed by this server.';
    }else if(item.missing_attachments.length){
        row.state='partial';row.retryMedia=true;
        row.message='Missing '+item.missing_attachments.length+' · '+item.missing_attachments.join(', ')+
            (batch.options.media?'. Open the post and retry.':'. Save again with media enabled.');
    }else {
        row.state=item.already_saved?'unchanged':'saved';row.message=undefined;
    }
    await writeBatch(batch);
}

async function processBatch(retry=false){
    if(running)return;
    running=true;
    batchError=undefined;
    try{
        const start=await readBatch();
        if(!start)return;
        for(const [index,initial] of start.rows.entries()){
            if(!['queued','working','pending',...(retry?['failed','partial']:[])].includes(initial.state))continue;
            const batch=await readBatch();
            if(!batch||batch.id!==start.id)return;
            const row=batch.rows[index]!, options=batch.options;
            if(row.state!==initial.state||row.state==='partial'&&!options.media)continue;
            const partial=row.state==='partial'||!!row.retryMedia;
            try{
                const server=await active(row.route);
                if(!server||server.id!==row.profile)fail('Reconnect the original destination in Settings.');
                if(!(await connections(server)).length&&!server.locked)await refreshServer(server);
                const {a,opts}=await requireConnection(row.route);
                if(a.binding!==row.binding)fail('Destination changed. Reconnect the original collection.');
                if(row.key&&outbox.has(row.key)){
                    await checkPending(row.key);
                    if(!outbox.has(row.key)||!retry&&initial.state==='pending')continue;
                }else{
                    if(await get(session,'tweetSession')!==batch.id)fail('Browser restarted. Reselect this tab and preview again.');
                    if(!await browser.permissions.contains(siteAccess))fail('Enable X access and retry.');
                    await verifyMembers(row);
                    const tab=row.tabs[0]!;
                    const {post,observed}=await inspectPost(tab,a.capabilities.limits.snapshot);
                    await verifyMembers(row);
                    const digest=await sha(JSON.stringify(post));
                    const identity=await sha(postIdentity(post));
                    if(row.public!==(post.privacy==='public')||row.identity!==identity||row.digest!==digest&&!partial)
                        fail('Post changed. Preview it again before submitting.');
                    if(!row.public&&!a.capabilities.suppliedTweet)fail('Update Docsrc to save restricted posts.');
                    const observation=locatorObservation('https://x.com/'+post.handle+'/status/'+post.status_id);
                    observation.observed_at=observed;
                    const draft=captureDraft({destination:opts.destination,mode:row.public?'url':'page',
                        sensitivity:row.public?'public':'restricted',observation,handling:options.handling,
                        tags:options.tags,note:options.note,bookmarkOnSave:options.bookmark||undefined,
                        tweetMedia:row.public?(options.media?'all':'none'):undefined,
                        tweetCaptionLanguage:row.public&&options.media&&a.capabilities.tweetCaptions&&options.captions||undefined,
                        largeMediaOverride:row.public&&options.media&&options.large},a.capabilities,'url');
                    row.key=crypto.randomUUID();
                    row.state='working';row.message=undefined;
                    await checkpoint(batch.id,index,row);
                    await locked(()=>submit({...draft,clientKey:row.key,reprocess:options.reprocess||partial,
                        ...(!row.public?{suppliedTweet:post,downloadAttachments:options.media}:{})},row.profile,row.binding,row.route));
                }
                await attempt(row.key!);
                if(!outbox.has(row.key!))continue;
                row.state='pending';row.message=outbox.get(row.key!)?.message;
            }catch(e){
                row.state=row.key&&outbox.has(row.key)?'pending':'failed';
                row.message=(e as Error).message;
            }
            await checkpoint(batch.id,index,row);
        }
    }catch{
        batchError='Firefox could not update batch storage. Check pending receipts, free space and retry.';
    }finally{running=false;}
}

async function startBatch(m:Record<string,unknown>){
    const preview=await get<Preview>(session,'tweetPreview');
    if(running||!preview||m.id!==preview.id)fail('Preview these tabs again.');
    const previous=await readBatch();
    if(previous?.rows.some(r=>r.key&&outbox.has(r.key)))fail('Resolve pending batch submissions first.');
    const included=m.included;
    if(!Array.isArray(included)||included.length!==preview.rows.length||included.some(value=>typeof value!=='boolean'))
        fail('Preview these tabs again.');
    const options={...obj(m.options)} as BatchState['options'];
    if(!['retain','stage'].includes(options.handling))fail('Choose Save or Stage.');
    // A fresh Save authorizes a new observation even if the existing Library
    // version appeared after preview. Pending retries still replay exact bytes.
    options.reprocess=options.handling==='retain';
    const rows:Work[]=preview.rows.flatMap((row,i)=>{
        if(!included[i]||row.saved&&options.handling==='stage')return [];
        if(row.error||!row.supported||!row.privacy)fail('Post unavailable. Retry the preview.');
        return [{...row,excerpt:'',public:row.privacy==='public',state:'queued'}];
    });
    if(!rows.length)fail('Select at least one post.');
    await session.set({tweetSession:preview.id});
    await writeBatch({id:preview.id,rows,options});
    await session.remove('tweetPreview');
    void processBatch();
}

function pendingBatch(batch:BatchState){
    return running||batch.rows.some(row=>['queued','working','pending'].includes(row.state)||row.key&&outbox.has(row.key));
}

async function batchStatus(route?:PopupRoute){
    const batch=await readBatch();
    if(!batch)return {running,batchError};
    const pending=pendingBatch(batch);
    const recovery=batchError||batch.rows.some(row=>row.state==='failed'||row.state==='partial');
    let canClose=false;
    if(!pending){
        const sameSession=await get(session,'tweetSession')===batch.id;
        const [active]=sameSession?await browser.tabs.query({active:true,currentWindow:true}):[];
        const original=active&&(route?.tabId===undefined||route.tabId===active.id)&&
            batch.rows.some(row=>row.tabs.some(tab=>matchesOriginal(tab,active)));
        if(!original&&!recovery)return {running};
        if(original&&batch.rows.some(row=>row.state==='saved')){
            const live=new Map((await browser.tabs.query({windowId:active.windowId})).map(tab=>[tab.id,tab]));
            canClose=batch.rows.some(row=>row.state==='saved'&&row.tabs.some(tab=>tab.store&&matchesOriginal(tab,live.get(tab.id))));
        }
    }
    return {running,batchError,canClose,canDismiss:!pending,batch:{id:batch.id,media:batch.options.media,
        rows:batch.rows.map(({label,tabs,state,message,key})=>({label,tabs:[{status:tabs[0]!.status}],state,
            message:key&&sending.get(key)?.message||message}))}};
}

async function dismissBatch(id:unknown){
    const batch=await readBatch();
    if(!batch||batch.id!==id)fail('Batch changed. Reopen the popup.');
    if(pendingBatch(batch))fail('Wait for pending submissions to settle.');
    await local.remove(batchKey);
    await session.remove('tweetSession');
    batchError=undefined;
}

async function closeSaved(id:unknown){
    const batch=await readBatch();
    if(!batch||await get(session,'tweetSession')!==batch.id)fail('Browser restarted. Original tab identity cannot be verified.');
    if(batch.id!==id||pendingBatch(batch))fail('Batch changed. Reopen the popup.');
    let closed=0;
    for(const row of batch.rows)if(row.state==='saved'){
        for(const tab of row.tabs){
            if(!tab.store)continue;
            try{await unchanged(tab);await browser.tabs.remove(tab.id);closed++;}
            catch{ /* closed or changed tabs are deliberately left alone */ }
        }
    }
    return closed;
}

async function dispatch(message:unknown,sender:Sender) {
    await init;
    const m=obj(message);
    const route=m.route as PopupRoute|undefined;
    await verifyRoute(route);
    switch(m.type) {
        case 'batchCounts': {
            const tabs=await scopes(route);
            return {selected:tabs.selected.length,all:tabs.all.length};
        }
        case 'batchPreview':return previewBatch(m.selected===true,route);
        case 'batchStart':return startBatch(m);
        case 'batchStatus':return batchStatus(route);
        case 'batchDismiss':return dismissBatch(m.id);
        case 'batchRetry':void processBatch(true);return;
        case 'batchClose':return closeSaved(m.id);
        case 'openRoute': {
            if(m.context) {
                const c=await get<{id:string;store?:string;expires:number}>(session,'context');
                if(!c||c.id!==m.context||Date.now()>c.expires) fail('Context capture expired. Reinvoke the context menu.');
                return routeFor({cookieStoreId:c.store});
            }
            return routeFor((await browser.tabs.query({active:true,currentWindow:true}))[0]);
        }
        case 'mapContainer': {
            if(!route?.store) fail('Firefox did not provide a container for this tab.');
            const {server,opts,a}=await requireConnection(route);
            if(m.viewBinding!==a.binding||server.id!==m.profileId) fail('Destination changed. Reopen the popup.');
            const mapping={store:route.store,profileId:server.id,destination:opts.destination,revision:crypto.randomUUID()};
            await local.set({containerDefaults:[...(await mappings()).filter(d=>d.store!==route.store),mapping]});
            return state(undefined,{...route,mapping,profileId:undefined,destination:undefined});
        }
        case 'removeMapping': {
            await local.set({containerDefaults:(await mappings()).filter(d=>d.revision!==m.revision)});
            return state();
        }

        case 'state': return reconnectActive();
        case 'popupState': return state(undefined,route);
        case 'pendingCaptures': return pendingCaptures();
        case 'refreshConnection': return refreshPopupConnection(m.profileId,route);
        case 'saveServer': return saveServer(m.options,m.token,m.profile,m.profileId);
        case 'switchProfile': return switchServer(String(m.id),m.deferDiscovery===true,route);
        case 'remember': return selectCollection(m.profileId,m.destination,route);
        case 'removeProfile': {
            const id=String(m.id),all=await servers(),selected=all.find(s=>s.id===id);
            if(!selected) fail('Unknown server.');
            if(await outstanding(id))
                fail('Resolve this server’s pending submissions before removing it.');
            await clearConnection(id);
            const remaining=all.filter(s=>s.id!==id);
            await local.set({servers:remaining});
            if(await activeId()===id) {
                if(remaining.length) await local.set({activeServer:remaining[0]!.id});
                else await local.remove('activeServer');
            }
            if(!remaining.some(s=>permissionPattern(s.options.base)===permissionPattern(selected.options.base)))
                await browser.permissions.remove({origins:[permissionPattern(selected.options.base)]}).catch(()=>false);
            return reconnectActive();
        }
        case 'disconnect': {
            const all=await servers();
            if(running)fail('Wait for the active batch to settle before disconnecting.');
            if(outbox.size&&m.discard!==true) fail('Explicitly discard pending data before disconnecting.');
            if(outbox.size)await local.remove([...outbox.keys()].map(outboxKey));
            outbox.clear();
            outboxChanged();
            await session.clear();
            for(const base of new Set(all.map(s=>s.options.base)))
                await browser.permissions.remove({origins:[permissionPattern(base)]}).catch(()=>false);
            if(m.clear===true) await local.clear();
            else await local.set({servers:all.map(s=>({...s,locked:true}))});
            return state(undefined,route);
        }
        case 'logout': {
            const server=await active(route);
            if(server) await clearConnection(server.id);
            return state(undefined,route);
        }
        case 'target': {
            if(m.context) return locked(async()=>{
                const id=uuid(m.context);
                const c=await get<{id:string;target:Target;expires:number}>(session,'context');
                if(!c||c.id!==id||Date.now()>c.expires) fail('Context capture expired. Reinvoke the context menu.');
                await session.remove('context');
                return c.target;
            });
            return targetForPopup(route);
        }
        case 'restrictedPost': {
            const {a}=await requireConnection(route);
            const [live]=await browser.tabs.query({active:true,currentWindow:true});
            const tab=live&&identify(live);
            if(!tab||tab.id!==m.tabId||tab.url!==m.url||route&&(route.tabId!==tab.id||route.store!==tab.store))
                fail('Selected tab changed. Reopen capture.');
            const {post,observed}=await inspectPost(tab,a.capabilities.limits.snapshot,true);
            const observation=locatorObservation('https://x.com/'+post.handle+'/status/'+post.status_id);
            observation.observed_at=observed;
            return {post,observation};
        }
        case 'extract': {
            const {a}=await requireConnection(route),target=obj(m.target),mode=m.mode,s=m.sensitivity;
            if(typeof target.tabId!=='number'||!Number.isInteger(target.tabId)||typeof target.url!=='string') fail('Invalid tab target.');
            if(mode!=='auto'&&mode!=='page'&&mode!=='selection') fail('Invalid extraction mode.');
            if(s!=='public'&&s!=='restricted'&&s!=='unknown') fail('Invalid sensitivity.');
            return extract(target as unknown as Target,mode,s,a.capabilities.limits);
        }
        case 'captureTags': {
            const {server,opts,a}=await requireConnection(route);
            if(m.profileId!==server.id||m.viewBinding!==a.binding) fail('Destination changed. Reopen tag suggestions.');
            if(!a.capabilities.captureTags) fail('Update the Docsrc server to enable tag suggestions.');
            const r=obj((await request(opts,a.token,'/api/v2/capture-tags')).data);
            if(r.collection!==opts.destination||!Array.isArray(r.tags)||r.tags.length>4000||typeof r.truncated!=='boolean')
                fail('Invalid or mismatched tag suggestions.');
            return {tags:r.tags.map(safeCaptureTag),truncated:r.truncated};
        }
        case 'captureLookup': {
            const {server,opts,a}=await requireConnection(route);
            if(m.profileId!==server.id||m.viewBinding!==a.binding||!a.capabilities.captureLookup)
                fail('Capture lookup requires the selected destination.');
            const r=await request(opts,a.token,ROUTES.captureLookup,JSON.stringify({locator:locator(m.locator)}));
            return captureMatch(r.data,opts.destination);
        }
        case 'inspectAuthor':
        case 'saveAuthor': {
            const {server,opts,a}=await requireConnection(route);
            if(m.profileId!==server.id||m.viewBinding!==a.binding) fail('Destination changed. Reopen monitoring settings.');
            const tab=(await browser.tabs.query({active:true,currentWindow:true}))[0];
            const profile=tab&&!tab.incognito?monitorProfile(tab.url):undefined;
            if(!profile||tab?.id!==m.tabId||profile.url!==m.authorUrl)
                fail('The active page changed. Reopen monitoring settings.');
            const channel=profile.kind==='youtube';
            if(a.token||!(channel?a.capabilities.youtubeMonitoring:a.capabilities.authorMonitoring))
                fail('Monitoring requires a trusted Docsrc server that supports this source.');
            const edit=m.type==='saveAuthor'?{generation:m.generation,revision:m.revision,account:m.account}:null;
            const data=channel?JSON.stringify({locator:profile.url,edit}):edit?JSON.stringify(edit):undefined;
            const result=await request(opts,a.token,monitoringPath(profile),data);
            if(result.status!==200) fail('Monitoring settings were not confirmed. Reopen to inspect current settings.');
            const view=monitoringResult(result.data,profile,opts.destination);
            if(edit&&view.kind==='youtube'&&view.account.channel_id!==obj(edit.account).channel_id)
                fail('The saved channel changed. Reopen monitoring settings.');
            return view;
        }
        case 'submit': return await locked(()=>submit(m.draft,m.profileId,m.viewBinding,route))??await attempt(uuid(obj(m.draft).clientKey),route);
        case 'checkPending': return checkPending(uuid(m.id),route);
        case 'retry': return attempt(uuid(m.id),route);
        case 'discard': {
            if(m.confirmed!==true) fail('Explicit confirmation required.');
            const id=uuid(m.id);
            if(sending.has(id)) fail('Wait for this submission to finish sending.');
            await settleBatch(id,undefined,'Submission discarded. Select again to retry.');
            await removePending(id);
            return state(undefined,route);
        }
        case 'refresh': {
            const server=await active(route);
            if(!server) return state(undefined,route);
            const a=(await connections(server)).find(c=>c.opts.destination===server.lastCollection);
            if(!a||m.profileId!==server.id||m.viewBinding!==a.binding) return state(undefined,route);
            const history=(await recentFor(server,a)).filter(e=>'receipt' in e);
            if(!history.length)return state(undefined,route);
            const refreshed=await Promise.allSettled(history.map(async e=>{
                const r=await status(a.opts,a.token,e.receipt.id,e.receipt.destination,e.clientKey);
                const old=e.receipt.items[0]!,item=r.items[0]!;
                if(old.id!==item.id||old.client_id!==item.client_id||old.handling_intent!==item.handling_intent)
                    fail('Receipt item binding mismatch.');
                return {...e,receipt:r,checkedAt:Date.now(),stale:false};
            }));
            return locked(async()=>{
                const current=await active(route);
                const connection=current?.id===server.id
                    ?(await connections(current)).find(c=>c.opts.destination===current.lastCollection):undefined;
                if(connection?.binding!==a.binding||connection.token!==a.token) return state(undefined,route);
                if(refreshed.some(r=>r.status==='rejected'&&r.reason instanceof ApiError&&r.reason.status===401)) {
                    await clearConnection(server.id);
                    return state(undefined,route);
                }
                // Keep captures added by a submit while the status reads were in flight.
                const recent=await recentFor(server,connection);
                const byId=new Map(history.map((entry,i)=>[entry.clientKey,i]));
                await saveRecent(server,connection,recent.map(entry=>{
                    if('rejection' in entry)return entry;
                    const i=byId.get(entry.clientKey);
                    if(i===undefined||entry.checkedAt!==history[i]!.checkedAt) return entry;
                    const reply=refreshed[i]!;
                    return reply.status==='fulfilled'?reply.value:{...entry,stale:true};
                }));
                return state(undefined,route);
            });
        }
        default: fail('Unsupported extension message.');
    }
}
const trusted = new Set([browser.runtime.getURL('popup.html'), browser.runtime.getURL('options.html')]);
const independentMessages=new Set(['batchPreview','batchStatus','batchCounts','openRoute','popupState','refreshConnection','target','extract','restrictedPost','captureTags','captureLookup','inspectAuthor','refresh',
    'submit','retry','checkPending','pendingCaptures']);
browser.runtime.onMessage.addListener((m, sender) => {
    if (sender.id !== browser.runtime.id || !sender.url || !trusted.has(sender.url.split('#')[0]!) ||
        sender.tab?.incognito || sender.frameId && sender.frameId !== 0) return undefined;
    const run=async()=>{
        try { return {ok:true,value:await dispatch(m,sender)}; }
        catch(e) {
            if(e instanceof CompatibilityError) return {ok:false,error:e.message+' '+compatibilityVersions(e.compatibility)+'.'};
            return {ok:false,error:e instanceof Error ? e.message : 'Extension operation failed.'};
        }
    };
    // Network requests take the mutation lock only to claim or settle local work.
    const type=(m as {type?:unknown}|null)?.type;
    return typeof type==='string'&&independentMessages.has(type) ? run() : locked(run);
});
browser.runtime.onInstalled.addListener(() => { void browser.menus.removeAll().then(() => { browser.menus.create({ id: 'capture-page', title: 'Capture page', contexts: ['page'] }); browser.menus.create({ id: 'capture-selection', title: 'Capture selected text', contexts: ['selection'] }); browser.menus.create({ id: 'capture-link', title: 'Capture this link', contexts: ['link'] }); }); });
browser.menus.onClicked.addListener((i, t) => { void locked(async () => { await init; await contextAction(i, t); }).catch(() => { }); });
browser.commands?.onCommand.addListener(captureShortcut);
browser.tabs.onRemoved?.addListener(id=>{
    void session.get(null).then(entries=>session.remove(Object.keys(entries).filter(key=>key.startsWith(`capture-draft:${id}:`)))).catch(()=>{});
});
browser.permissions.onRemoved.addListener(()=>{void locked(async()=>{
    for(const server of await servers()) {
        try {await checkPermissions(server.options.base);}
        catch {await clearConnection(server.id);}
    }
});});

void init.then(()=>processBatch());
