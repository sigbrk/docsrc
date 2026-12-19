import { type Options, type Capabilities, type CaptureMatch, type Receipt, type Target, type Mode, type Observation, validateOptions, validateToken, permissionPattern, dashboardUrl, uuid, obj, envelope, safeId, safeCaptureTag, fail, LIMITS, byteLength, locator } from './contracts.js';
import { discover, send, status, byRequest, ApiError, checkPermissions, request, ROUTES } from './api.js';
import { inspectTab, extract, locatorObservation } from './extraction.js';
import { monitorProfile, monitoringPath, monitoringResult } from './monitoring.js';
import { RECENT_LIMIT, outcome, redactReceipt, type ReceiptEntry } from './receipt-status.js';

type Pin = { collection: string; principalId: string };
type Server = {
    id: string; label: string; options: Options; installationId: string;
    access: 'trusted' | 'token'; pins: Pin[]; lastCollection: string; locked: boolean;
};
type Grant = { principalId: string; token: string };
type Connection = { opts: Options; token: string; capabilities: Capabilities; binding: string };
type Pending = {
    profileId: string; base: string; binding: string; destination: string; id: string;
    body: string; requestDigest: string; attempts: number; nextAt: number; blocked: boolean; message: string;
};
const session = browser.storage.session, local = browser.storage.local;
// One durable pending capture, at most 2 MiB. Tokens and transient previews
// never enter local storage. User explicitly confirms capture and retention.
let serial: Promise<unknown> = Promise.resolve();
function locked<T>(f: () => Promise<T>): Promise<T> { const next=serial.then(f,f); serial=next.catch(()=>{}); return next; }
const init=session.setAccessLevel ? session.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'}) : Promise.resolve();
let connectionRevision=0, popupDiscovery=0;
async function get<T>(area: StorageArea,key: string): Promise<T|undefined> { return (await area.get(key))[key] as T|undefined; }
async function servers(): Promise<Server[]> { return await get<Server[]>(local,'servers')??[]; }
async function activeId(): Promise<string|undefined> { return get<string>(local,'activeServer'); }
async function active(): Promise<Server|undefined> { const id=await activeId(); return (await servers()).find(s=>s.id===id); }
async function pending(): Promise<Pending|undefined> { return get<Pending>(local,'pending'); }
async function putServer(server: Server) {
    const all=await servers();
    await local.set({servers:all.some(s=>s.id===server.id)?all.map(s=>s.id===server.id?server:s):[...all,server]});
}
const tokenKey=(id:string)=>'tokens:'+id, liveKey=(id:string)=>'live:'+id;
const historyKey=(id:string,collection:string)=>'recent:'+id+':'+collection;
async function connections(server:Server): Promise<Connection[]> {
    return server.locked?[]:await get<Connection[]>(session,liveKey(server.id))??[];
}
async function clearConnection(id: string) {
    connectionRevision++;
    const server=(await servers()).find(s=>s.id===id);
    if(server) await putServer({...server,locked:true});
    const keys=Object.keys(await session.get(null)).filter(k=>k===tokenKey(id)||k===liveKey(id)||k.startsWith('recent:'+id+':'));
    if(keys.length) await session.remove(keys);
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
async function connection(server:Server,grant:Grant,caps:Capabilities,collection:string):Promise<Connection> {
    const opts:Options={...server.options,installationId:server.installationId,principalId:grant.principalId,
        authentication:server.access==='trusted'?'trusted':'required',destination:collection};
    const binding=await sha([server.id,opts.base,opts.installationId,opts.principalId,collection,server.access].join('\n'));
    return {opts,token:grant.token,capabilities:caps,binding};
}
function verifyGrant(server:Server,grant:Grant,caps:Capabilities) {
    if(caps.installationId!==server.installationId||caps.principalId!==grant.principalId)
        fail('Server installation or capture principal changed. Explicitly replace the server after reconciliation.');
    if(server.access==='trusted') {
        if(grant.token||caps.authentication!=='trusted'||caps.principalId!=='trusted-capture')
            fail('Server no longer grants credential-free capture.');
    } else if(!grant.token||caps.destinations.length!==1) {
        fail('Token must grant exactly one collection.');
    }
}
async function discoverConnections(server:Server) {
    const grants=server.access==='trusted'?[{principalId:'trusted-capture',token:''}]:
        await get<Grant[]>(session,tokenKey(server.id))??[];
    const results=await Promise.allSettled(grants.map(async grant=>{
        const caps=await discover({...server.options,installationId:server.installationId,
            principalId:grant.principalId,destination:''},grant.token);
        verifyGrant(server,grant,caps);
        const allowed=caps.destinations.filter(d=>server.access==='trusted'||
            server.pins.some(p=>p.collection===d.id&&p.principalId===grant.principalId));
        if(!allowed.length) fail('No configured authorized collections.');
        return Promise.all(allowed.map(d=>connection(server,grant,caps,d.id)));
    }));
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
async function publishConnections(server:Server,live:Connection[]) {
    connectionRevision++;
    await session.set({[liveKey(server.id)]:live});
    // Implicit singleton is only for first selection. If a previously chosen
    // collection becomes unavailable, require an explicit new choice.
    if(!server.lastCollection&&live.length===1)
        await putServer({...server,lastCollection:live[0]!.opts.destination});
}
async function refreshServer(server:Server):Promise<string|undefined> {
    if(server.locked) return 'Server locked. Reconnect in Settings.';
    const {live,error}=await discoverConnections(server);
    await publishConnections(server,live);
    return error;
}
async function refreshPopupConnection(profileId:unknown) {
    const server=await active();
    if(!server||server.id!==profileId) return state();
    if(server.locked) return state('Server locked. Reconnect in Settings.');
    const mark=++popupDiscovery, revision=connectionRevision;
    const {live,error}=await discoverConnections(server);
    return locked(async()=>{
        const current=await active();
        if(mark!==popupDiscovery||revision!==connectionRevision||current?.id!==server.id||current.locked) return state();
        await publishConnections(current,live);
        return state(error);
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
function publicPending(p:Pending) {return {destination:p.destination,base:p.base,id:p.id,attempts:p.attempts,nextAt:p.nextAt,blocked:p.blocked,message:p.message};}
function publicReceipt(entry:ReceiptEntry) {
    const r=entry.receipt;
    return {id:r.id,destination:r.destination,checkedAt:entry.checkedAt,stale:entry.stale===true||!entry.checkedAt,
        outcome:outcome(r.items[0]!,entry.requestedRetrieval),
        items:r.items.map(i=>({id:i.id,client_id:i.client_id,state:i.state,reason:i.reason,version_id:i.version_id,
            handling_intent:i.handling_intent,confidence:i.user_assessment?.confidence,coverage:i.coverage,
            retrieval_state:i.retrieval_state,delivery_state:i.delivery_state,reference_state:i.reference_state,
            disposition:i.disposition,retention:i.retention,accepted_scope:i.accepted_scope,native_commit_verified:i.native_commit_verified,
            retryable:i.retryable,payload_available:i.payload_available}))};
}
async function recentFor(server:Server,a:Connection):Promise<ReceiptEntry[]> {
    return (await get<ReceiptEntry[]>(session,historyKey(server.id,a.opts.destination))??[])
        .filter(e=>e.base===a.opts.base&&e.binding===a.binding&&e.receipt.request_key===e.clientKey&&e.receipt.destination===a.opts.destination)
        .slice(0,RECENT_LIMIT);
}
async function saveRecent(server:Server,a:Connection,entries:ReceiptEntry[]) {
    await session.set({[historyKey(server.id,a.opts.destination)]:entries.slice(0,RECENT_LIMIT).map(e=>({...e,receipt:redactReceipt(e.receipt)}))});
}
async function state(connectionError?:string) {
    const all=await servers(),server=await active(),p=await pending();
    const live=server?await connections(server):[];
    const selected=live.find(c=>c.opts.destination===server?.lastCollection);
    const recent=server&&selected?(await recentFor(server,selected)).map(publicReceipt):[];
    const opts=server?{...server.options,installationId:server.installationId,destination:selected?.opts.destination??'',
        principalId:selected?.opts.principalId,authentication:server.access==='trusted'?'trusted' as const:'required' as const}:undefined;
    const cap=selected?.capabilities??live[0]?.capabilities;
    const capabilities=cap?{...cap,destinations:live.flatMap(c=>c.capabilities.destinations.filter(d=>d.id===c.opts.destination))}:undefined;
    const dashboard=opts&&dashboardUrl(opts.base,opts.dashboardPath);
    return {options:opts,connected:live.length>0,connectionError,capabilities,pending:p?publicPending(p):undefined,last:recent[0],recent,
        profiles:all.map(s=>({id:s.id,label:s.label,base:s.options.base,destination:s.lastCollection})),
        activeProfile:server?.id,viewBinding:selected?.binding,
        dashboard:dashboard&&opts?.destination?dashboard+'#collection='+encodeURIComponent(opts.destination):dashboard};
}
async function connect(raw:unknown,rawToken:unknown,rawName:unknown,replaceExisting=false) {
    const opts=validateOptions(raw),label=profileName(rawName),token=rawToken===''?'':validateToken(rawToken);
    const all=await servers(),existing=all.find(s=>s.label===label);
    const id=existing?.id??crypto.randomUUID(),p=await pending();
    if(p&&(p.profileId!==id||replaceExisting||p.base!==opts.base)) fail('Resolve the pending capture before changing servers.');
    if(all.some(s=>s.id!==id&&s.options.base===opts.base)) fail('This server is already configured. Select its existing entry.');
    if(!existing&&all.length>=32) fail('Server profile limit reached (32).');
    delete opts.installationId;delete opts.principalId;delete opts.authentication;
    opts.destination='';
    const caps=await discover(opts,token),access=token?'token':'trusted';
    if(!caps.destinations.length) fail('Server grants no collections.');
    const grant={principalId:caps.principalId,token};
    const server:Server={id,label,options:{...opts,dashboardPath:opts.dashboardPath||caps.dashboardPath||'/'},
        installationId:caps.installationId,access,pins:[],lastCollection:'',locked:false};
    verifyGrant(server,grant,caps);
    if(existing&&!replaceExisting) {
        if(existing.options.base!==opts.base||existing.installationId!==caps.installationId||existing.access!==access)
            fail('Server identity or access mode changed. Reconcile old captures, then explicitly replace the server.');
        server.pins=existing.pins;
        server.lastCollection=existing.lastCollection;
    }
    if(access==='token') {
        const collection=caps.destinations[0]!.id;
        const prior=server.pins.find(x=>x.collection===collection);
        if(prior&&prior.principalId!==grant.principalId)
            fail('Collection principal changed. Explicitly replace the server after reconciliation.');
        if(!prior&&server.pins.length>=32) fail('Capture credential limit reached (32 per server).');
        server.pins=[...server.pins.filter(x=>x.collection!==collection),{collection,principalId:grant.principalId}];
    }
    if(p) {
        if(!caps.destinations.some(d=>d.id===p.destination)) fail('Reconnect with the original pending collection credential.');
        const original=await connection(server,grant,caps,p.destination);
        if(original.binding!==p.binding) fail('Reconnect with the original pending collection credential.');
        server.lastCollection=p.destination;
    }
    const grants=replaceExisting?[]:await get<Grant[]>(session,tokenKey(id))??[];
    if(replaceExisting) await clearConnection(id);
    await putServer(server);
    await local.set({activeServer:id});
    await session.set({[tokenKey(id)]:access==='token'?[...grants.filter(g=>g.principalId!==grant.principalId),grant]:[]});
    const error=await refreshServer(server);
    if(existing&&permissionPattern(existing.options.base)!==permissionPattern(opts.base)&&
       !all.some(s=>s.id!==id&&permissionPattern(s.options.base)===permissionPattern(existing.options.base)))
        await browser.permissions.remove({origins:[permissionPattern(existing.options.base)]}).catch(()=>false);
    return state(error);
}
async function switchServer(id:string,deferDiscovery=false) {
    const p=await pending();
    if(p&&p.profileId!==id) fail('Resolve the pending capture before switching servers.');
    const server=(await servers()).find(s=>s.id===id);
    if(!server) fail('Unknown server.');
    await local.set({activeServer:id});
    return state(deferDiscovery?undefined:await refreshServer(server));
}
async function selectCollection(id:unknown,collection:unknown) {
    const server=await active(),dest=safeId(collection),p=await pending();
    if(!server||server.id!==id) fail('Server selection changed. Reopen the popup.');
    if(p&&p.destination!==dest) fail('Resolve the pending capture before switching collections.');
    if(!(await connections(server)).some(c=>c.opts.destination===dest)) fail('Collection is not authorized on this server.');
    await putServer({...server,lastCollection:dest});
    return state();
}
async function pendingConnection(p:Pending) {
    const connection=await requireConnection();
    const {server,opts,a}=connection;
    if(p.profileId!==server.id||p.base!==opts.base||p.destination!==opts.destination||p.binding!==a.binding||
       p.requestDigest!==await sha(p.body)||byteLength(p.body)>LIMITS.request)
        fail('Pending capture binding or bytes changed. Do not replay.');
    return connection;
}
async function acceptReceipt(server:Server,a:Connection,p:Pending,r:Receipt) {
    const request=JSON.parse(p.body) as {submitted_at:string;items:Record<string,unknown>[]};
    const submitted=request.items[0]!;
    if(r.request_key!==p.id||r.items[0]!.handling_intent!==submitted.handling_intent)
        fail('Receipt binding mismatch.');
    const last:ReceiptEntry={base:p.base,binding:p.binding,clientKey:p.id,submittedAt:request.submitted_at,
        requestDigest:p.requestDigest,receipt:r,checkedAt:Date.now(),requestedRetrieval:submitted.acquisition_policy==='server_if_allowed'};
    const history=await recentFor(server,a);
    await saveRecent(server,a,[last,...history.filter(e=>e.receipt.id!==r.id)]);
    await local.remove('pending');
    return state();
}
async function checkPending() {
    const p=await pending();
    if(!p) return state();
    const {opts,a}=await pendingConnection(p);
    const result=await byRequest(opts,a.token,p.id,p.destination,p.requestDigest);
    if(!result||result.items[0]?.state==='needs_reconciliation')
        return {...await state(),statusMessage:result?'Docsrc has the request, but it has no confirmed result yet.':
            'Docsrc has no receipt for this attempt. Check the existing item in the Library before discarding the local request.'};
    return locked(async()=>{
        const current=await pending();
        if(current?.id!==p.id||current.requestDigest!==p.requestDigest) return state();
        const connection=await pendingConnection(current);
        return acceptReceipt(connection.server,connection.a,current,result);
    });
}
async function attempt(p:Pending) {
    const {server,opts,a}=await pendingConnection(p);
    if(p.blocked||p.attempts>=5) fail('Retry blocked; reconcile or explicitly discard the pending capture.');
    if(Date.now()<p.nextAt) fail('Retry-After/backoff has not elapsed.');
    p.attempts++;
    p.message='Sending; no durable receipt yet.';
    await local.set({pending:p});
    try {
        // Reconcile the original request before replay after a crash/lost reply.
        let r=p.attempts>1?await byRequest(opts,a.token,p.id,p.destination,p.requestDigest):undefined;
        if(!r||r.items[0]?.state==='needs_reconciliation')
            r=await send(opts,a.token,p.body,p.destination);
        return await acceptReceipt(server,a,p,r);
    } catch(error) {
        const e=error instanceof ApiError?error:new ApiError('Receipt validation failed; outcome unknown. Reconcile before discarding.');
        if(e.code==='already_saved_for_staging'||e.code==='capture_rejected'){
            await local.remove('pending');
            return {...await state(),submissionError:e.message};
        }
        if([401,403,422].includes(e.status)) await clearConnection(server.id);
        p.blocked=![0,401,403,429,500,502,503,504].includes(e.status)||p.attempts>=5;
        p.nextAt=Date.now()+Math.max(e.retryAfter,Math.min(60000,1000*2**p.attempts)+Math.floor(Math.random()*1000));
        p.message=e.message+(p.blocked?' Replay blocked.':' Retry sends identical bytes.');
        await local.set({pending:p});
        return state();
    }
}
async function submit(input:unknown,profileId:unknown,binding:unknown) {
    const {server,opts,a}=await requireConnection();
    if(profileId!==server.id||binding!==a.binding) fail('Destination changed. Reopen the capture before submitting.');
    if(await pending()) fail('An immutable pending submission exists. Retry or explicitly discard it first.');
    const draft=obj(input);
    if(draft.destination!==opts.destination) fail('Collection selection changed. Reopen capture.');
    const key=uuid(draft.clientKey),previous=(await recentFor(server,a)).find(e=>e.clientKey===key);
    const body=JSON.stringify(envelope(draft,a.capabilities,key,previous?.submittedAt??new Date().toISOString()));
    const requestDigest=await sha(body);
    if(previous) {
        if(previous.requestDigest!==requestDigest) fail('Request key conflict. Start a new capture to submit a different input.');
        return state();
    }
    const p:Pending={profileId:server.id,base:opts.base,binding:a.binding,destination:opts.destination,
        id:key,body,requestDigest,attempts:0,nextAt:0,blocked:false,message:'Ready to send.'};
    // Persist exact bytes before any POST. A failed disk write sends nothing.
    await local.set({pending:p});
    return attempt(p);
}
async function targetForPopup() { const tabs = await browser.tabs.query({ active: true, currentWindow: true }); return tabs[0] ? inspectTab(tabs[0], 'auto') : { mode: 'auto', error: 'No active page.' }; }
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
        case 'refreshConnection': return refreshPopupConnection(m.profileId);
        case 'connect': return connect(m.options,m.token,m.profile,m.replace===true);
        case 'switchProfile': return switchServer(String(m.id),m.deferDiscovery===true);
        case 'remember': return selectCollection(m.profileId,m.destination);
        case 'removeProfile': {
            const id=String(m.id),all=await servers(),selected=all.find(s=>s.id===id),p=await pending();
            if(!selected) fail('Unknown server.');
            if(p?.profileId===id) fail('Resolve pending capture before removing its server.');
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
            if(await pending()&&m.discard!==true) fail('Explicitly discard pending data before disconnecting.');
            await local.remove('pending');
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
        case 'submit': return submit(m.draft,m.profileId,m.viewBinding);
        case 'checkPending': return checkPending();
        case 'retry': {
            const p=await pending();
            if(!p) fail('No pending submission.');
            return attempt(p);
        }
        case 'discard': {
            if(m.confirmed!==true) fail('Explicit confirmation required.');
            await local.remove('pending');
            return state();
        }
        case 'refresh': {
            const server=await active();
            if(!server) return state();
            const a=(await connections(server)).find(c=>c.opts.destination===server.lastCollection);
            if(!a||m.profileId!==server.id||m.viewBinding!==a.binding) return state();
            const history=await recentFor(server,a);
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
                const byId=new Map(history.map((entry,i)=>[entry.receipt.id,i]));
                await saveRecent(server,connection,recent.map(entry=>{
                    const i=byId.get(entry.receipt.id);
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
const popupReads=new Set(['popupState','refreshConnection','target','extract','captureTags','captureLookup','inspectAuthor','refresh','checkPending']);
browser.runtime.onMessage.addListener((m, sender) => {
    if (sender.id !== browser.runtime.id || !sender.url || !trusted.has(sender.url.split('#')[0]!) ||
        sender.tab?.incognito || sender.frameId && sender.frameId !== 0) return undefined;
    const run=async()=>{
        try { return {ok:true,value:await dispatch(m,sender)}; }
        catch(e) { return {ok:false,error:e instanceof Error ? e.message : 'Extension operation failed.'}; }
    };
    // Popup reads and network checks run independently. Refreshes take the
    // mutation lock only when publishing data back to the verified destination.
    const type=(m as {type?:unknown}|null)?.type;
    return typeof type==='string'&&popupReads.has(type) ? run() : locked(run);
});
browser.runtime.onInstalled.addListener(() => { void browser.menus.removeAll().then(() => { browser.menus.create({ id: 'capture-page', title: 'Capture page', contexts: ['page'] }); browser.menus.create({ id: 'capture-selection', title: 'Capture selected text', contexts: ['selection'] }); browser.menus.create({ id: 'capture-link', title: 'Capture this link', contexts: ['link'] }); }); });
browser.menus.onClicked.addListener((i, t) => { void locked(async () => { await init; await contextAction(i, t); }).catch(() => { }); });
browser.permissions.onRemoved.addListener(()=>{void locked(async()=>{
    for(const server of await servers()) {
        try {await checkPermissions(server.options.base);}
        catch {await clearConnection(server.id);}
    }
});});
