import { videoSteps } from './video-results.js';
import { type Options, type Capabilities, type CaptureMatch, type Receipt, type Target, type Mode, type Observation, type Handling, validateOptions, validateToken, permissionPattern, dashboardUrl, uuid, obj, envelope, safeId, safeCaptureTag, fail, LIMITS, byteLength, locator } from './contracts.js';
import { discover, send, status, byRequest, captureProgress, CAPTURE_RETRY_ERRORS, CAPTURE_PHASES, MAX_CAPTURE_PHASES, type CapturePhase, ApiError, CompatibilityError, checkPermissions, request, ROUTES } from './api.js';
import { CAPTURE_CONTRACT_REVISION, compatibilityNotice, compatibilityVersions, type CaptureCompatibility } from './compatibility.js';
import { inspectTab, extract, locatorObservation } from './extraction.js';
import { attachArticleImages, captureDraft } from './capture-draft.js';
import { monitorProfile, monitoringPath, monitoringResult } from './monitoring.js';
import { RECENT_LIMIT, outcome, redactReceipt, type ReceiptEntry } from './receipt-status.js';
import { setToolbarProgress } from './toolbar-progress.js';
import type { CaptureProgress } from './ui.js';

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
async function active(): Promise<Server|undefined> { const id=await activeId(); return (await servers()).find(s=>s.id===id); }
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
async function refreshPopupConnection(profileId:unknown) {
    const server=await active();
    if(!server||server.id!==profileId) return state();
    if(server.locked) return state('Server locked. Reconnect in Settings.');
    const mark=++popupDiscovery, revision=connectionRevision;
    const discovery=await discoverConnections(server);
    return locked(async()=>{
        const current=await active();
        if(mark!==popupDiscovery||revision!==connectionRevision||current?.id!==server.id||current.locked) return state();
        await publishConnections(current,discovery);
        return state(discovery.error);
    });
}
async function reconnectActive() {
    const server=await active();
    const error=server?await refreshServer(server):undefined;
    return state(error);
}
async function requireConnection() {
    const server=await active();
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
async function state(connectionError?:string) {
    const all=await servers(),server=await active();
    const live=server?await connections(server):[];
    const selected=live.find(c=>c.opts.destination===server?.lastCollection);
    const recent=server&&selected?(await recentFor(server,selected)).map(publicReceipt):[];
    const opts=server?{...server.options,installationId:server.installationId,destination:selected?.opts.destination??'',
        principalId:selected?.opts.principalId,authentication:server.access==='trusted'?'trusted' as const:'required' as const}:undefined;
    const cap=selected?.capabilities??live[0]?.capabilities;
    const capabilities=cap?{...cap,destinations:live.flatMap(c=>c.capabilities.destinations.filter(d=>d.id===c.opts.destination))}:undefined;
    const compatibility=cap?.compatibility??(server?await get<CaptureCompatibility|null>(session,compatibilityKey(server.id)):undefined)??undefined;
    const dashboard=opts&&dashboardUrl(opts.base,opts.dashboardPath);
    return {options:opts,connected:live.length>0,connectionError,capabilities,compatibility,pendingCaptures:pendingCaptures(),last:recent[0],recent,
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
    if(moved&&[...outbox.values()].some(p=>p.profileId===existing?.id))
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
async function switchServer(id:string,deferDiscovery=false) {
    const server=(await servers()).find(s=>s.id===id);
    if(!server) fail('Unknown server.');
    await local.set({activeServer:id});
    return state(deferDiscovery?undefined:await refreshServer(server));
}
async function selectCollection(id:unknown,collection:unknown) {
    const server=await active(),dest=safeId(collection);
    if(!server||server.id!==id) fail('Server selection changed. Reopen the popup.');
    if(!(await connections(server)).some(c=>c.opts.destination===dest)) fail('Collection is not authorized on this server.');
    await putServer({...server,lastCollection:dest});
    return state();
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
    await removePending(p.id,true);
    return outcome(r.items[0]!,last.requestedRetrieval);
}
async function checkPending(id:string) {
    const p=await pending(id);
    if(!p||sending.has(id)) return state();
    const {opts,a}=await pendingConnection(p);
    const result=await byRequest(opts,a.token,p.id,p.destination,p.requestDigest);
    if(!result)return {...await state(),statusMessage:'Docsrc has no receipt for this exact submission.'};
    const item=result.items[0]!;
    const forward=item.handling_intent==='forward'||item.handling_intent==='save_and_forward';
    return locked(async()=>{
        const current=await pending(id);
        if(!current||current.requestDigest!==p.requestDigest||current.attempts!==p.attempts||sending.has(id)) return state();
        const connection=await pendingConnection(current);
        if(item.state==='needs_reconciliation'){
            if(!forward)return {...await state(),statusMessage:'Docsrc has the request, but it has no confirmed result yet.'};
            if(item.reason==='capture_in_progress'){
                if(!current.blocked){
                    await savePending({...current,blocked:true,message:forwardInProgress});
                    outboxChanged();
                }
                return {...await state(),statusMessage:forwardInProgress};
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
                return {...await state(),statusMessage:message};
            }
            return {...await state(),statusMessage:previous+'Docsrc has no confirmed delivery for this request.'};
        }
        const confirmed=await acceptReceipt(connection.server,connection.a,current,result);
        return {...await state(),statusMessage:forward?confirmed.label+'. '+confirmed.detail:'Durable receipt verified.'};
    });
}
async function attempt(id:string) {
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
        if(!outbox.has(id)) return state();
        if(receipt){
            try{
                // Settings may have been locked or changed while the network
                // request was in flight. Keep the outbox entry in that case.
                await pendingConnection(p);
                await acceptReceipt(server,a,p,receipt);
                return {...await state(),completedCapture:id};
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
                await removePending(id,true);
            }catch{
                // A lock or storage failure must not erase the only evidence of rejection.
                await savePending({...p,blocked:true,message:e.message});
                outboxChanged();
            }
            return {...await state(),submissionError:e.message};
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
        return {...await state(),statusMessage:p.message};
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
async function submit(input:unknown,profileId:unknown,binding:unknown) {
    const {server,opts,a}=await requireConnection();
    if(profileId!==server.id||binding!==a.binding) fail('Destination changed. Reopen the capture before submitting.');
    const draft=obj(input);
    if(draft.destination!==opts.destination) fail('Collection selection changed. Reopen capture.');
    const key=uuid(draft.clientKey),previous=(await recentFor(server,a)).find(e=>e.clientKey===key);
    if(outbox.has(key)) fail('This capture already has a submission. Check it under Pending submissions.');
    const body=JSON.stringify(envelope(draft,a.capabilities,key,previous?.submittedAt??new Date().toISOString()));
    const requestDigest=await sha(body);
    if(previous) {
        if(previous.requestDigest!==requestDigest) fail('Request key conflict. Start a new capture to submit a different input.');
        if('rejection' in previous)return {...await state(),submissionError:previous.rejection};
        return {...await state(),completedCapture:key};
    }
    const p:Pending={profileId:server.id,base:opts.base,binding:a.binding,destination:opts.destination,
        id:key,body,requestDigest,captureRevision:CAPTURE_CONTRACT_REVISION,
        attempts:0,nextAt:0,blocked:false,message:'Ready to send.'};
    // Persist exact bytes before any POST. A failed disk write sends nothing.
    try{await savePending(p);}
    catch{fail('Firefox could not store this capture. Check browser storage or resolve entries under Pending submissions.');}
    return undefined;
}
async function targetForPopup(): Promise<Target> {
    const [tab] = await browser.tabs.query({active:true,currentWindow:true});
    return tab ? inspectTab(tab,'auto') : {mode:'auto',error:'No active page.'};
}
async function shortcutConnection() {
    const server=await active();
    if(!server) fail('Connect to a server in Docsrc Settings.');
    if(server.locked) fail('Reconnect this server in Docsrc Settings.');
    const revision=connectionRevision;
    const discovery=await discoverConnections(server);
    return locked(async()=>{
        const current=await active();
        if(!current||current.locked||current.id!==server.id||current.options.base!==server.options.base||
            current.lastCollection!==server.lastCollection||current.installationId!==server.installationId)
            fail('Destination changed. Press the shortcut again.');
        if(revision===connectionRevision) await publishConnections(current,discovery);
        if(discovery.compatibility) throw new CompatibilityError(discovery.compatibility);
        if(discovery.error) fail(discovery.error);
        const bound=await requireConnection();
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
        if(monitorProfile(target.url)) fail('Author profiles are monitoring-only. Open an article or an individual post.');
        if(target.privateSignals) fail('This page may be private. Open the popup to review the capture.');
        const {server,opts,a}=await shortcutConnection();
        const collection=a.capabilities.destinations.find(d=>d.id===opts.destination);
        if(!collection?.handling.includes(handling)) fail(operation+' is unavailable in the selected collection.');
        destination=' · '+server.label+' / '+collection.label;
        shortcutFeedback(tabId,'…',operation+destination);
        const mode=target.selectionAvailable?'selection':'auto';
        const observation=await extract(target,mode,'public',a.capabilities.limits);
        const draft=captureDraft({destination:opts.destination, mode, sensitivity:'public', handling,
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
            await submit({...draft,clientKey},server.id,a.binding);
        });
        const result=await attempt(clientKey);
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
    await session.set({ context: { id, target: t, expires: Date.now() + 10 * 60 * 1000 } });
    await browser.tabs.create({ url: browser.runtime.getURL('popup.html') + '#' + id });
}

async function dispatch(message:unknown,sender:Sender) {
    await init;
    const m=obj(message);
    switch(m.type) {
        case 'state': return reconnectActive();
        case 'popupState': return state();
        case 'pendingCaptures': return pendingCaptures();
        case 'refreshConnection': return refreshPopupConnection(m.profileId);
        case 'saveServer': return saveServer(m.options,m.token,m.profile,m.profileId);
        case 'switchProfile': return switchServer(String(m.id),m.deferDiscovery===true);
        case 'remember': return selectCollection(m.profileId,m.destination);
        case 'removeProfile': {
            const id=String(m.id),all=await servers(),selected=all.find(s=>s.id===id);
            if(!selected) fail('Unknown server.');
            if([...outbox.values()].some(p=>p.profileId===id))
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
            if(outbox.size&&m.discard!==true) fail('Explicitly discard pending data before disconnecting.');
            if(outbox.size)await local.remove([...outbox.keys()].map(outboxKey));
            outbox.clear();
            outboxChanged();
            await session.clear();
            for(const base of new Set(all.map(s=>s.options.base)))
                await browser.permissions.remove({origins:[permissionPattern(base)]}).catch(()=>false);
            if(m.clear===true) await local.clear();
            else await local.set({servers:all.map(s=>({...s,locked:true}))});
            return state();
        }
        case 'logout': {
            const server=await active();
            if(server) await clearConnection(server.id);
            return state();
        }
        case 'target': {
            if(m.context) return locked(async()=>{
                const id=uuid(m.context);
                const c=await get<{id:string;target:Target;expires:number}>(session,'context');
                if(!c||c.id!==id||Date.now()>c.expires) fail('Context capture expired. Reinvoke the context menu.');
                await session.remove('context');
                return c.target;
            });
            return targetForPopup();
        }
        case 'extract': {
            const {a}=await requireConnection(),target=obj(m.target),mode=m.mode,s=m.sensitivity;
            if(typeof target.tabId!=='number'||!Number.isInteger(target.tabId)||typeof target.url!=='string') fail('Invalid tab target.');
            if(mode!=='auto'&&mode!=='page'&&mode!=='selection') fail('Invalid extraction mode.');
            if(s!=='public'&&s!=='restricted'&&s!=='unknown') fail('Invalid sensitivity.');
            return extract(target as unknown as Target,mode,s,a.capabilities.limits);
        }
        case 'captureTags': {
            const {server,opts,a}=await requireConnection();
            if(m.profileId!==server.id||m.viewBinding!==a.binding) fail('Destination changed. Reopen tag suggestions.');
            if(!a.capabilities.captureTags) fail('Update the Docsrc server to enable tag suggestions.');
            const r=obj((await request(opts,a.token,'/api/v2/capture-tags')).data);
            if(r.collection!==opts.destination||!Array.isArray(r.tags)||r.tags.length>4000||typeof r.truncated!=='boolean')
                fail('Invalid or mismatched tag suggestions.');
            return {tags:r.tags.map(safeCaptureTag),truncated:r.truncated};
        }
        case 'captureLookup': {
            const {server,opts,a}=await requireConnection();
            if(m.profileId!==server.id||m.viewBinding!==a.binding||!a.capabilities.captureLookup)
                fail('Capture lookup requires the selected destination.');
            const r=obj((await request(opts,a.token,ROUTES.captureLookup,JSON.stringify({locator:locator(m.locator)}))).data);
            const forwarding=r.forwarding;
            if(r.collection!==opts.destination||typeof r.saved!=='boolean'||
                (forwarding!=='none'&&forwarding!=='waiting'&&forwarding!=='queued'&&forwarding!=='forwarded'))
                fail('Invalid or mismatched capture status.');
            return {saved:r.saved,forwarding} satisfies CaptureMatch;
        }
        case 'inspectAuthor':
        case 'saveAuthor': {
            const {server,opts,a}=await requireConnection();
            if(m.profileId!==server.id||m.viewBinding!==a.binding) fail('Destination changed. Reopen author settings.');
            if(!a.capabilities.authorMonitoring||a.token) fail('Author monitoring requires a trusted Docsrc server.');
            const tab=(await browser.tabs.query({active:true,currentWindow:true}))[0];
            const profile=tab&&!tab.incognito?monitorProfile(tab.url):undefined;
            if(!profile||tab?.id!==m.tabId||profile.url.toLowerCase()!==String(m.authorUrl).toLowerCase())
                fail('The active author page changed. Reopen author settings.');
            const data=m.type==='saveAuthor'?JSON.stringify({generation:m.generation,revision:m.revision,account:m.account}):undefined;
            const result=await request(opts,a.token,monitoringPath(profile),data);
            if(result.status!==200) fail('Author settings were not confirmed. Reopen to inspect current settings.');
            return monitoringResult(result.data,profile,opts.destination);
        }
        case 'submit': return await locked(()=>submit(m.draft,m.profileId,m.viewBinding))??await attempt(uuid(obj(m.draft).clientKey));
        case 'checkPending': return checkPending(uuid(m.id));
        case 'retry': return attempt(uuid(m.id));
        case 'discard': {
            if(m.confirmed!==true) fail('Explicit confirmation required.');
            const id=uuid(m.id);
            if(sending.has(id)) fail('Wait for this submission to finish sending.');
            await removePending(id);
            return state();
        }
        case 'refresh': {
            const server=await active();
            if(!server) return state();
            const a=(await connections(server)).find(c=>c.opts.destination===server.lastCollection);
            if(!a||m.profileId!==server.id||m.viewBinding!==a.binding) return state();
            const history=(await recentFor(server,a)).filter(e=>'receipt' in e);
            if(!history.length)return state();
            const refreshed=await Promise.allSettled(history.map(async e=>{
                const r=await status(a.opts,a.token,e.receipt.id,e.receipt.destination,e.clientKey);
                const old=e.receipt.items[0]!,item=r.items[0]!;
                if(old.id!==item.id||old.client_id!==item.client_id||old.handling_intent!==item.handling_intent)
                    fail('Receipt item binding mismatch.');
                return {...e,receipt:r,checkedAt:Date.now(),stale:false};
            }));
            return locked(async()=>{
                const current=await active();
                const connection=current?.id===server.id
                    ?(await connections(current)).find(c=>c.opts.destination===current.lastCollection):undefined;
                if(connection?.binding!==a.binding||connection.token!==a.token) return state();
                if(refreshed.some(r=>r.status==='rejected'&&r.reason instanceof ApiError&&r.reason.status===401)) {
                    await clearConnection(server.id);
                    return state();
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
                return state();
            });
        }
        default: fail('Unsupported extension message.');
    }
}
const trusted = new Set([browser.runtime.getURL('popup.html'), browser.runtime.getURL('options.html')]);
const independentMessages=new Set(['popupState','refreshConnection','target','extract','captureTags','captureLookup','inspectAuthor','refresh',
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
