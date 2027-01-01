import {setupBatch,reviewing,confirmPosts,updateBatchActions} from './batch-popup.js';
import { videoSteps } from './video-results.js';
import { CAPTURE_PHASES, type CapturePhase } from './api.js';
import { type CaptureMatch, type FocalPost, type Mode, type Observation, type Sensitivity, type Target, type Handling, HANDLINGS, locator, recognize, retrievalAvailable, sharesUserContext } from './contracts.js';
import { attachArticleImages, captureDraft, hasArticleImages } from './capture-draft.js';
import { syncTagPicker } from './tag-picker.js';
import { syncMonitoring } from './monitor-editor.js';
import { monitorProfile, profileTitle } from './monitoring.js';
import { contentObservation, locatorObservation } from './extraction.js';
import { useRoute, type PopupRoute, $, val, notice, action, call, choose, choiceValue, setChoices, text, hide, failure, renderCompatibility, type CaptureProgress, type PendingCapture, type ViewState } from './ui.js';
let state: ViewState = {connected:false};
let target: Target = { mode: 'auto' };
let targetReady = false;
let checkingConnection = true;
let connectionCheck = 0;
let clientKey = crypto.randomUUID();
let busy = false;
let refreshing = false;
let lastAutoRefresh: string | undefined;
function serverLabel(id=state.activeProfile) {
    return state.profiles?.find(profile=>profile.id===id)?.label||'Docsrc server';
}
function collectionDisplay(id=choice('destination')) {
    return state.capabilities?.destinations.find(collection=>collection.id===id)?.label||id||'Selected collection';
}
function captureSubject() {
    const mode=choice('mode'), url=val('url').trim();
    if(mode==='content')return 'Pasted text in '+collectionDisplay();
    if(url&&url!==target.url&&['url','paired','bookmark'].includes(mode)){
        try { return new URL(url).hostname+' · '+collectionDisplay(); } catch { return 'Entered URL · '+collectionDisplay(); }
    }
    return (target.title||'Current tab')+' · '+collectionDisplay();
}
type Lookup = {key:string; tweet:boolean; match?:CaptureMatch; error?:string};
let lookup: Lookup | undefined;
let lookupTimer: ReturnType<typeof setTimeout> | undefined;
const captureActions = {retain: 'submit', forward: 'forwardSubmit', stage: 'stageSubmit', save_and_forward: 'saveForwardSubmit'} as const;
const field = (id: string) => $<HTMLInputElement>(id);
const group = (id: string) => $<HTMLFieldSetElement>(id);
const choice = (id: string) => choiceValue(group(id));
const draftText=['url','content','tags','note','tweetCaptionLanguage'] as const;
const draftChecks=['tweetMedia','largeMediaOverride','bookmarkOnSave'] as const;
let draftKey='', draftRevision=0, restoringDraft=false;
function syncDraft() {
    const key=targetReady&&target.tabId!==undefined&&target.url&&state.viewBinding&&!location.hash&&!monitorProfile(target.url)
        ? `capture-draft:${target.tabId}:${state.viewBinding}` : '';
    if(key===draftKey)return;
    draftKey=key;
    const revision=++draftRevision;
    restoringDraft=!!key;
    if(!key)return;
    const page=target.url;
    void browser.storage.session.get(key).then(items=>{
        if(key!==draftKey||revision!==draftRevision)return;
        const draft=items[key] as {page:string;mode:string;sensitivity:string;values:Record<string,unknown>}|undefined;
        if(draft?.page!==page||!draft?.values)return;
        choose(group('mode'),draft.mode);
        choose(group('sensitivity'),target.observation?.privateSignals?'restricted':draft.sensitivity);
        for(const id of draftText){
            const value=draft.values[id];
            if(typeof value==='string')field(id).value=value;
        }
        for(const id of draftChecks){
            const value=draft.values[id];
            if(typeof value==='boolean')field(id).checked=value;
        }
    }).catch(()=>{}).finally(()=>{
        if(key!==draftKey||revision!==draftRevision)return;
        restoringDraft=false;
        updateConstraints();
    });
}
function keepDraft() {
    if(!draftKey||busy)return;
    const key=draftKey;
    const revision=++draftRevision;
    if(restoringDraft){restoringDraft=false;updateConstraints();}
    const snapshot={page:target.url,mode:choice('mode'),sensitivity:choice('sensitivity'),values:Object.fromEntries([
        ...draftText.map(id=>[id,val(id)]),...draftChecks.map(id=>[id,field(id).checked]),
    ])};
    void browser.storage.session.set({[key]:snapshot}).catch(()=>{
        if(key===draftKey&&revision===draftRevision)notice('Firefox couldn’t keep this draft after the popup closes.',true);
    });
}
async function forgetDraft() {
    ++draftRevision;
    restoringDraft=false;
    if(draftKey)await browser.storage.session.remove(draftKey).catch(()=>{});
}
for(const id of ['capturePanel','captureOptions'])$(id).addEventListener('input',keepDraft);
$('note').addEventListener('input',updateConstraints);
const pendingActions=new Set<string>();
const pendingFeedback=new Map<string,string>();
let pendingSignature='';
let pendingRefresh=0;
let completedId:string|undefined;
let localCapture: {id:string;operation:string;message:string;progress:CaptureProgress} | undefined;
let elapsedSince: number | undefined;
let elapsedTimer: ReturnType<typeof setInterval> | undefined;
browser.runtime.onMessage?.addListener((message,sender)=>{
    const change=message as {type?:string;completed?:boolean}|null;
    if(sender.id!==browser.runtime.id||change?.type!=='outboxChanged')return undefined;
    const mark=++pendingRefresh;
    void call<PendingCapture[]>('pendingCaptures').then(entries=>{
        if(mark!==pendingRefresh)return;
        state={...state,pendingCaptures:entries};
        renderPending();
    }).catch(()=>{});
    if(change.completed&&!localCapture){
        void call<ViewState>('popupState').then(s=>{
            if(s.activeProfile!==state.activeProfile||s.viewBinding!==state.viewBinding)return;
            completedId=s.last?.id;
            if(s.last?.rejected&&!s.last.stale&&s.last.id!==state.last?.id)notice(s.last.outcome.detail,true);
            state={...state,recent:s.recent,last:s.last};
            renderProgress();
            renderReceipts(state);
            lookup=undefined;
            updateConstraints();
        }).catch(()=>{});
    }
    return undefined;
});
type PendingAction='checkPending'|'retry'|'discard';
async function updatePending(id:string,kind:PendingAction) {
    if(pendingActions.has(id))return;
    if(kind==='discard'&&!confirm('Discard this local submission? If Docsrc received it, the server keeps its copy.'))return;
    pendingActions.add(id);
    const label=kind==='checkPending'?'Check submission status':kind==='retry'?'Retry submission':'Discard local submission';
    const item=state.pendingCaptures?.find(p=>p.id===id)?.label||'Submission '+id.slice(0,8);
    pendingFeedback.set(id,kind==='checkPending'?'Checking status…':kind==='retry'?'Retrying this submission…':'Discarding local copy…');
    renderPending();
    try{
        const s=await call<ViewState>(kind,{id,confirmed:kind==='discard'});
        const feedback=s.submissionError??s.statusMessage??
            (kind==='discard'?'Local submission discarded.':'Durable receipt received.');
        if(s.pendingCaptures?.some(p=>p.id===id))pendingFeedback.set(id,feedback);
        else{pendingFeedback.delete(id);notice(feedback,!!s.submissionError);}
        if(kind!=='discard'&&!s.pendingCaptures?.some(p=>p.id===id)){lookup=undefined;completedId=id;}
        show(s);
    }catch(e){pendingFeedback.set(id,failure(label,e,item,'Check the connection and use this submission’s controls to try again.'));}
    finally{pendingActions.delete(id);renderPending();}
}
function renderPending() {
    const entries=state.pendingCaptures??[];
    renderProgress(entries);
    hide('pendingPanel',!entries.length);
    text('pendingCount',String(entries.length));
    const message=(p:PendingCapture)=>p.working?p.message:pendingFeedback.get(p.id)??p.message;
    const signature=JSON.stringify([entries.map(p=>({...p,progress:undefined,message:p.working?undefined:message(p)})),[...pendingActions]]);
    if(signature===pendingSignature){
        const rows=$('pendingCaptures').children;
        entries.forEach((p,i)=>{
            const detail=rows[i]?.querySelector('.receipt-detail');
            if(detail && detail.textContent!==message(p))detail.textContent=message(p);
        });
        return;
    }
    pendingSignature=signature;
    const rows=entries.map(p=>{
        const row=document.createElement('li');
        row.className='receipt-row';
        row.dataset.pendingId=p.id;
        const title=document.createElement('strong');
        title.textContent=p.label;
        const destination=document.createElement('p');
        destination.className='hint';
        destination.textContent=[p.operation,p.destination,p.base].filter(Boolean).join(' · ');
        const info=document.createElement('p');
        info.className='receipt-detail';
        info.setAttribute('role','status');
        info.textContent=message(p);
        const identity=document.createElement('p');
        identity.className='hint';
        identity.title=p.id;
        identity.textContent=p.id.slice(0,8)+' · Attempt '+p.attempts+'/5'+
            (!p.blocked&&!p.working&&p.nextAt>Date.now()?' · Retry after '+new Date(p.nextAt).toLocaleTimeString():'');
        const controls=document.createElement('div');
        controls.className='buttons';
        for(const [kind,label] of [['checkPending','Check status'],['retry','Retry same request'],['discard','Discard local copy']] as const){
            const button=document.createElement('button');
            button.type='button';
            button.textContent=label;
            button.disabled=p.working||pendingActions.has(p.id)||kind==='retry'&&p.blocked;
            if(kind==='discard')button.className='danger';
            button.onclick=()=>void updatePending(p.id,kind);
            controls.append(button);
        }
        row.append(title,destination,info,identity,controls);
        return row;
    });
    $('pendingCaptures').replaceChildren(...rows);
}
function showElapsed(startedAt?:number) {
    if(elapsedSince===startedAt)return;
    elapsedSince=startedAt;
    clearInterval(elapsedTimer);
    hide('captureElapsed',startedAt===undefined);
    if(startedAt===undefined)return;
    const update=()=>{
        const seconds=Math.max(0,Math.floor((Date.now()-startedAt)/1000));
        const label=seconds<60?`${seconds}s`:`${Math.floor(seconds/60)}m ${seconds%60}s`;
        if($('captureElapsed').textContent!==label)text('captureElapsed',label);
    };
    update();
    elapsedTimer=setInterval(update,1000);
}
let captureStepsSignature='';
function renderCaptureSteps(phases:CapturePhase[],phase?:CapturePhase,results:ReturnType<typeof videoSteps>=[],message?:string) {
    const list=$('captureSteps');
    const steps:Array<CapturePhase|'waiting'>=[];
    if(message){
        steps.push('waiting',...phases.filter(value=>value!=='preparing'||phase==='preparing'));
        if(phase&&steps.at(-1)!==phase)steps.push(phase);
    }
    const current=!!message&&(!!phase||!phases.length);
    const signature=JSON.stringify([steps,phase,results,message]);
    if(captureStepsSignature!==signature){
        captureStepsSignature=signature;
        list.replaceChildren(...steps.map((value,index)=>{
            const row=document.createElement('li');
            const marker=document.createElement('span');
            marker.setAttribute('aria-hidden','true');
            const label=document.createElement('strong');
            const last=index===steps.length-1;
            const title=value==='waiting'?'Waiting for Docsrc':CAPTURE_PHASES[value];
            label.textContent=(last&&current?message!:title).replace(/…$/,'');
            if(value==='caption_warning'){
                row.dataset.tone='warn';
                marker.textContent='!';
            }else if(last&&current){
                row.dataset.tone='info';
                row.setAttribute('aria-current','step');
                marker.textContent='●';
            }else if(['caption_track','media'].includes(value)&&steps.includes('video_detected')){
                row.dataset.tone='neutral';
                marker.textContent='·';
            }else if(last&&phase===undefined){
                row.dataset.tone='neutral';
                marker.textContent='↻';
                row.setAttribute('aria-label',label.textContent+' · Last confirmed step');
            }else{
                row.dataset.tone='good';
                marker.textContent='✓';
                row.setAttribute('aria-label',label.textContent+' · Finished');
            }
            row.append(marker,label);
            return row;
        }));
        for(const {text,tone} of results){
            const row=document.createElement('li');
            row.dataset.tone=tone;
            const marker=document.createElement('span');
            marker.setAttribute('aria-hidden','true');
            marker.textContent=tone==='warn'?'!':tone==='good'?'✓':'·';
            const label=document.createElement('strong');
            label.textContent=text;
            row.append(marker,label);
            list.append(row);
        }
        list.hidden=!steps.length&&!results.length;
        if(!list.hidden)requestAnimationFrame(()=>{list.scrollTop=list.scrollHeight;});
    }
    return current;
}
function renderProgress(entries=state.pendingCaptures??[]) {
    const active=entries.filter(p=>p.working);
    const foreground=localCapture && (active.find(p=>p.id===localCapture?.id)??localCapture);
    const current=foreground??active[0];
    const count=active.length+Number(!!localCapture&&!active.some(p=>p.id===localCapture?.id));
    const aggregate=count>1&&!foreground;
    const receipt=!current&&completedId&&state.last?.id===completedId&&!state.last.stale?state.last:undefined;
    const results=videoSteps(receipt?.items[0]?.video_results);
    if(receipt&&results.length)text('capturePhase',receipt.outcome.label+' · Video and captions');
    const inLadder=renderCaptureSteps(aggregate?[]:current?.progress?.phases??[],
        aggregate?undefined:current?.progress?.phase,results,
        aggregate?undefined:current?.message);
    if (current) {
        const concurrent=count>1?' · +'+(count-1)+' active':'';
        const message=aggregate?count+' captures in progress · See Pending submissions':current.message+concurrent;
        if($('capturePhase').textContent!==message)text('capturePhase',message);
        if(inLadder&&$('captureOperation').textContent!==current.operation+concurrent)
            text('captureOperation',current.operation+concurrent);
    }
    $('capturePhase').classList.toggle('current-in-ladder',inLadder);
    hide('captureOperation',!inLadder);
    showElapsed(aggregate?undefined:localCapture?.progress.startedAt??current?.progress?.startedAt);
    hide('captureProgress',!current&&!results.length);
    hide('captureHeader',$('captureActions').hidden&&$('monitorActions').hidden&&!current);
}
new ResizeObserver(([entry])=>{
    const height=entry!.target.getBoundingClientRect().height;
    document.documentElement.style.setProperty('--popup-header-height',height+'px');
}).observe($('captureHeader'));
function renderReceipts(s: ViewState) {
    const entries = s.recent ?? [];
    hide('receiptPanel', !entries.length || !!monitorProfile(target.url));
    const rows = $('recentReceipts');
    rows.replaceChildren();
    for (const [index, entry] of entries.entries()) {
        const row = document.createElement('li');
        row.className = 'receipt-row';
        const heading = document.createElement('div');
        heading.className = 'receipt-heading';
        const label = document.createElement('strong');
        label.textContent = entry.stale ? 'Status unavailable' : entry.outcome.label;
        label.className = 'receipt-label';
        label.dataset.status = entry.stale ? 'stale' : entry.outcome.label;
        const id = document.createElement('span');
        id.className = 'hint';
        id.textContent = entry.id.slice(0, 8);
        id.title = entry.id;
        heading.append(label, id);
        const meta = document.createElement('div');
        meta.className = 'hint value';
        meta.textContent = entry.destination + (entry.checkedAt ? ' · ' + new Date(entry.checkedAt).toLocaleString() : ' · Not checked') + (entry.stale && index !== 0 ? ' · Last known: ' + entry.outcome.label : '');
        const detail = document.createElement('div');
        detail.className = 'receipt-detail';
        detail.textContent = (entry.stale ? 'Last known: ' + entry.outcome.label + '. ' : '') + entry.outcome.detail;
        row.append(heading, meta);
        if (detail.textContent && entry.rejected) {
            const details=document.createElement('details');
            const summary=document.createElement('summary');
            summary.textContent='Why it failed';
            details.append(summary,detail);
            row.append(details);
        } else if (detail.textContent && index === 0) row.append(detail);
        else row.title = detail.textContent;
        rows.append(row);
    }
    hide('receiptDetails',!s.last||!!s.last.rejected);
    if (s.last&&!s.last.rejected) {
        const i = s.last.items[0]!;
        text('receiptText', `ID: ${s.last.id}\nDestination: ${s.last.destination}\nLast known server state: ${i.state}${i.reason ? ' (' + i.reason + ')' : ''}${i.version_id ? '\nVersion: ' + i.version_id : ''}${i.reference_state ? '\nReference: ' + i.reference_state : ''}${i.disposition ? '\nDisposition: ' + i.disposition : ''}${i.retention ? '\nRetention: ' + i.retention : ''}${i.accepted_scope ? '\nAccepted scope: ' + i.accepted_scope : ''}${i.coverage ? '\nCoverage: ' + i.coverage : ''}${i.retrieval_state ? '\nRetrieval: ' + i.retrieval_state : ''}${i.handling_intent ? '\nHandling: ' + i.handling_intent : ''}${i.confidence && i.confidence !== 'unassessed' ? '\nHuman confidence: ' + i.confidence : ''}${i.delivery_state ? '\nDelivery: ' + i.delivery_state : ''}`);
    } else text('receiptText', '');
    const staleCount=entries.filter(entry=>entry.stale).length;
    text('receiptFeedback',refreshing?'Checking server status…':staleCount?
        'Refresh receipts · '+staleCount+' '+(staleCount===1?'receipt':'receipts')+' unavailable. Showing last confirmed statuses. Check the connection and use Refresh.':'');
    $<HTMLButtonElement>('refresh').disabled = refreshing || !s.connected || !entries.some(entry=>!entry.rejected);
}
function show(s: ViewState) {
    state = s;
    if(s.route) useRoute(s.route);
    const profiles=s.profiles??[], selected=profiles.find(p=>p.id===s.activeProfile);
    text('connection',checkingConnection?'Checking connection…':s.connected?'Connected · '+(selected?.label??'Docsrc'):
        selected?'Disconnected · '+selected.label:'Choose a server in Settings');
    text('connectionError',s.connectionError?failure('Connect to server',s.connectionError,selected?.label,'Check this server in Settings.'): '');
    hide('connectionError',!s.connectionError);
    renderCompatibility(s);
    hide('profileSelect',!profiles.length||profiles.length===1&&!!selected);
    setChoices(group('profileSelect'),profiles.map(p=>[p.id,p.label]),s.activeProfile??'');
    group('profileSelect').disabled=busy;
    const dest=s.options?.destination??'',available=s.capabilities?.destinations??[];
    const mapping=s.route?.mapping;
    const mapped=!!mapping&&mapping.profileId===s.activeProfile&&mapping.destination===dest;
    const container=s.route?.store;
    const label=container==='firefox-default'?'Default browsing':container?.replace(/^firefox-container-/,'Container ');
    const saved=profiles.find(p=>p.id===mapping?.profileId);
    hide('containerStatus',!container);
    text('containerStatus',mapping?label+' default · '+(saved?.label??'Missing server')+' / '+mapping.destination+
        (mapped?'':dest?' · Current choice applies once':''):label+' · Using global defaults');
    hide('mapContainer',!container||!s.viewBinding||mapped);
    text('mapContainer',mapping?'Update container default':'Remember for this container');
    const activeDestination=$('activeDestination');
    activeDestination.textContent=s.options?.base??'';
    activeDestination.title=dest?'Collection ID: '+dest:'';
    hide('activeDestination',!s.options?.base);
    const monitor=!!monitorProfile(target.url);
    hide('captureActions',monitor);
    hide('monitorActions',!monitor||!targetReady||!s.connected||checkingConnection);
    hide('capturePanel',monitor);
    hide('sourcePanel',!targetReady);
    hide('captureDetails',monitor);
    hide('monitorPanel',!monitor);
    hide('dashboard', !s.dashboard);
    renderPending();
    renderReceipts(s);
    setChoices(group('destination'),available.map(d=>[d.id,d.label]),dest);
    hide('destination',!s.connected||available.length===1&&!!dest);
    group('destination').disabled=busy;
    syncDraft();
    updateConstraints();
    if(targetReady)syncMonitoring(s,target);
    syncTagPicker(s);
}
function stopConnectionCheck() {
    connectionCheck++;
    checkingConnection=false;
}
async function refreshConnection() {
    const profileId=state.activeProfile,mark=++connectionCheck;
    checkingConnection=!!profileId;
    if(!profileId){show(state);return;}
    show(state);
    try {
        const result=await call<ViewState>('refreshConnection',{profileId});
        if(mark!==connectionCheck)return;
        checkingConnection=false;
        if(!busy&&profileId===state.activeProfile)show(result);
    } catch(e) {
        if(mark!==connectionCheck)return;
        checkingConnection=false;
        if(!busy)show({...state,connected:false,viewBinding:undefined,connectionError:(e as Error).message});
    }
    refreshRecentOnOpen();
}
group('profileSelect').addEventListener('change',async()=>{
    if(busy) return;
    stopConnectionCheck();
    busy=true;
    const profileId=choice('profileSelect');
    group('profileSelect').disabled=true;
    group('destination').disabled=true;
    updateConstraints();
    try {
        const s=await call<ViewState>('switchProfile',{id:profileId,deferDiscovery:true});
        clientKey=crypto.randomUUID();
        field('largeMediaOverride').checked=false;
        field('bookmarkOnSave').checked=false;
        show(s);
        notice('');
    } catch(e) { show(state); notice(failure('Switch server',e,serverLabel(profileId),'Reconnect to this server in Settings.'),true); }
    finally {busy=false;void refreshConnection();}
});
group('destination').addEventListener('change',async()=>{
    if(busy||!choice('destination')) return;
    const recheck=checkingConnection;
    stopConnectionCheck();
    const previous=state;
    const destinationLabel=collectionDisplay();
    busy=true;
    group('profileSelect').disabled=true;
    group('destination').disabled=true;
    updateConstraints();
    try {
        const s=await call<ViewState>('remember',{profileId:state.activeProfile,destination:choice('destination')});
        clientKey=crypto.randomUUID();
        field('largeMediaOverride').checked=false;
        field('bookmarkOnSave').checked=false;
        show(s);
        notice('Collection selected.');
    } catch(e) {show(previous);notice(failure('Select collection',e,destinationLabel,'Check the authorized collections in Settings.'),true);}
    finally {
        busy=false;
        group('profileSelect').disabled=false;
        group('destination').disabled=false;
        if(recheck)void refreshConnection();
        else updateConstraints();
    }
});
function restrictedPost(mode:string){
    return mode==='auto'&&!target.selectionAvailable&&!target.xArticle&&
        target.observation?.profile_hint==='tweet'&&choice('sensitivity')!=='public';
}

function updateConstraints() {
    const mode = choice('mode') as Mode;
    const cap = state.capabilities?.destinations.find(d => d.id === choice('destination'));
    const canBookmark=!!state.capabilities?.captureBookmarkOnSave &&
        !!(cap?.handling.includes('retain')||cap?.handling.includes('stage'));
    hide('bookmarkOnSaveOption',!canBookmark);
    field('bookmarkOnSave').disabled=!canBookmark;
    hide('contentPanel', mode !== 'content' && mode !== 'paired');
    field('url').readOnly = ['auto', 'page', 'selection'].includes(mode) || !!target.linkTarget;
    hide('urlPanel', mode === 'content' || field('url').readOnly);
    const contextUnavailable=!!val('note').trim()&&!state.capabilities?.captureUserContext;
    for(const handling of HANDLINGS)
        $<HTMLButtonElement>(captureActions[handling]).disabled=busy||checkingConnection||restoringDraft||!targetReady||!state.viewBinding||
            !cap?.handling.includes(handling)||sharesUserContext(handling)&&contextUnavailable;
    $('forwardSubmit').title=cap?.handling.includes('forward')&&contextUnavailable
        ? 'Update the Docsrc server to forward with User context'
        : cap?.handling.includes('forward')
        ? 'Forward to consumers in this collection without saving to the Library'
        : 'Update the Docsrc server to enable forwarding';
    $('saveForwardSubmit').title=!cap?.handling.includes('save_and_forward')
        ? 'Save & forward requires a compatible Docsrc server and permission to save'
        : contextUnavailable ? 'Update the Docsrc server to forward with User context'
        : 'Save to the Library and forward to matching consumers in this collection';
    const profile=monitorProfile(target.url);
    const url=val('url');
    const articlePage=!!target.xArticle && (mode==='page' || mode==='auto' && !target.selectionAvailable);
    const automaticProfile=mode==='auto'&&!target.selectionAvailable&&choice('sensitivity')==='public'?target.observation?.profile_hint:undefined;
    const retrievalProfile=cap && !profile && !articlePage && choice('sensitivity')==='public' &&
        (mode==='url'||mode==='auto'&&!target.selectionAvailable) && retrievalAvailable(cap,url)
        ? recognize(locator(url)).profile : undefined;
    const canRetrieveTweet=retrievalProfile==='tweet'&&!!cap?.mechanisms?.includes('public_focal_post');
    hide('tweetMediaOption',!canRetrieveTweet&&!restrictedPost(mode)&&!reviewing());
    field('tweetMedia').disabled=!canRetrieveTweet&&!restrictedPost(mode)&&!reviewing();
    const canRetrieveYoutube=retrievalProfile==='youtube'&&!!cap?.mechanisms?.includes('public_caption_track');
    const largeMedia = field('largeMediaOverride');
    const canOverride=!!state.capabilities?.captureLargeMedia &&
        (canRetrieveYoutube || canRetrieveTweet && field('tweetMedia').checked);
    largeMedia.disabled=!canOverride;
    if(!canOverride) largeMedia.checked=false;
    hide('largeMediaOption',!canOverride);
    hide('largeMediaHint',!largeMedia.checked);
    if(largeMedia.checked){
        const limits=state.capabilities?.manualMedia;
        const budget=limits?limits.packetMiB+' MiB per capture · '+limits.minutes+' min per track. '+
            (canRetrieveYoutube?'YouTube media up to '+limits.downloadMiB+' MiB.':
                'Up to '+limits.downloadMiB+' MiB per X attachment. Broadcast replays up to '+limits.fileMiB+' MiB.'):
            'This server does not report its limits. Update Docsrc to see them here.';
        text('largeMediaHint',budget+(canRetrieveYoutube
            ? ' If captions fail, local Whisper uses audio first, then a full video if needed.'
            : ' Tries captions first, then local Whisper if no track matches.'));
    }
    text('tweetCaptionHint',largeMedia.checked?'Leave blank to look for English captions.':'Leave blank to skip captions.');
    const canRequestCaptions=(canRetrieveTweet||reviewing())&&field('tweetMedia').checked&&!!state.capabilities?.tweetCaptions;
    hide('tweetCaptions', !canRequestCaptions);
    field('tweetCaptionLanguage').disabled = !canRequestCaptions;
    const pageTitle=target.title || (target.linkTarget ? 'Selected link' : 'Capture input');
    text('pageTitle',profile?profileTitle(target.title||'',profile):'');
    text('sourceLabel',profile?.url||'');
    text('previewTitle',mode==='content'?'':pageTitle);
    text('previewUrl',mode==='content'?'':val('url'));
    text('sourceKind', articlePage?(target.xArticle==='ready'?'X Article':'X Article reader required'):
        profile?.kind==='youtube'?'Channel monitoring':profile?'Author monitoring':(mode==='selection'||mode==='auto'&&target.selectionAvailable)?'Selected text':
        mode==='content'?'Pasted text':mode==='bookmark'?'Bookmark only':mode==='url'?'Retrieve this URL':mode==='paired'?'URL and supplied text':
        restrictedPost(mode)?'X post and visible thread':automaticProfile==='tweet'?'X post and available thread':automaticProfile==='youtube'?'YouTube transcript':
        automaticProfile==='pdf'?'Retrieve PDF':'Visible page text');
    syncCaptureLookup(mode);
    updateBatchActions();
}
field('url').addEventListener('input',()=>{
    const language=field('tweetCaptionLanguage');
    language.value=language.defaultValue;
    field('largeMediaOverride').checked=false;
});
field('largeMediaOverride').addEventListener('change',()=>{
    if(field('largeMediaOverride').checked&&!checkingConnection)void refreshConnection();
});
for (const id of ['mode', 'url', 'sensitivity', 'tweetMedia', 'largeMediaOverride'])
    $(id).addEventListener('input', updateConstraints);

function renderCaptureLookup() {
    const match=lookup?.match;
    const forwarding=match?.forwarding;
    const forwarded=!!forwarding&&forwarding!=='none';
    const history=match?.status==='staged'?'In staging':match?.status==='filtered'?'Seen · Filtered':
        match?.status==='set_aside'?'Seen · Set aside':match?.saved||forwarded?'':
        match?.seen?'Previously seen':match?.seen===false?'No previous record':'';
    const detail=[history,match?.saved?'Already saved':'',forwarding==='forwarded'?'Already forwarded':
        forwarding==='queued'?'Forward queued':forwarding==='waiting'?'Waiting for consumer':
        forwarding==='none'&&(match?.saved||(lookup?.tweet&&match?.seen===undefined))?'No forward recorded':'',
        match?.seenAt?new Date(match.seenAt).toLocaleString():''].filter(Boolean).join(' · ');
    text('captureLookup',detail||(lookup?.error?failure('Check capture history',lookup.error,captureSubject()):''));
    hide('captureLookup',!detail&&!lookup?.error);
    const assessment=match?.assessment;
    hide('captureAssessment',!assessment);
    if(!assessment)$<HTMLDetailsElement>('captureAssessment').open=false;
    text('captureScores',assessment?[new Date(assessment.at).toLocaleString(),...assessment.lines].join('\n'):'');
    text('captureRationale',assessment?.rationale||'');
    hide('captureRationale',!assessment?.rationale);
    if(!busy&&!reviewing()){
        $<HTMLButtonElement>('stageSubmit').disabled=checkingConnection||restoringDraft||!targetReady||!!match?.saved||!state.viewBinding||
            !state.capabilities?.destinations.find(d=>d.id===choice('destination'))?.handling.includes('stage');
        $('stageSubmit').title=match?.saved?'This item is already in the Library.':'';
        text('submit',match?.saved?'Save again':'Save to library');
        text('forwardSubmit',forwarded?'Forward again':'Forward');
        text('saveForwardSubmit',match?.saved&&forwarded?'Save & forward again':'Save & forward');
        text('stageSubmit','Send to staging');
        $('submit').classList.toggle('primary',!match?.saved);
    }
}

function syncCaptureLookup(mode:Mode) {
    const {activeProfile,viewBinding}=state;
    let url='';
    if(state.capabilities?.captureLookup&&viewBinding&&
        activeProfile===choice('profileSelect')&&state.options?.destination===choice('destination')&&
        choice('sensitivity')==='public'&&!target.observation?.privateSignals&&!monitorProfile(target.url)&&
        mode!=='content'&&mode!=='paired'&&mode!=='selection'&&(mode!=='auto'||!target.selectionAvailable)&&
        !(target.xArticle&&(mode==='auto'||mode==='page'))){
        try { url=locator(val('url')); } catch { /* An invalid locator cannot be looked up. */ }
    }
    const key=url?JSON.stringify([activeProfile,viewBinding,url]):'';
    if(key!==lookup?.key){
        clearTimeout(lookupTimer);
        lookup=undefined;
        if(key&&!busy){
            const pending:Lookup={key,tweet:recognize(url).profile==='tweet'};
            lookup=pending;
            lookupTimer=setTimeout(async()=>{
                try { pending.match=await call<CaptureMatch>('captureLookup',{profileId:activeProfile,viewBinding,locator:url}); }
                catch(error) { pending.error=error instanceof Error?error.message:'Refresh the connection before checking again.'; }
                if(lookup===pending)renderCaptureLookup();
            },150);
        }
    }
    renderCaptureLookup();
}

async function submitCapture(handling:Handling) {
    if (busy||restoringDraft) return;
    if (monitorProfile(target.url)) throw Error('Open an individual post or video to capture it.');
    const caps = state.capabilities;
    if (checkingConnection) throw Error('Wait for the server compatibility check.');
    if (!caps || !state.connected || !state.viewBinding) throw Error('Select a server and collection first.');
    if(reviewing()){
        if(handling==='retain'||handling==='stage'){
            await confirmPosts(handling);
            await forgetDraft();
            for(const id of ['tags','note'])field(id).value='';
            field('bookmarkOnSave').checked=false;
            field('largeMediaOverride').checked=false;
        }
        return;
    }
    stopConnectionCheck();
    busy = true;
    $('captureActions').inert = true;
    $('capturePanel').inert = true;
    $('sourcePanel').inert = true;
    group('profileSelect').disabled=true;
    group('destination').disabled=true;
    const binding=state.viewBinding,profileId=state.activeProfile,destination=choice('destination');
    const captionLanguage = field('tweetCaptionLanguage').disabled ? '' : val('tweetCaptionLanguage').trim();
    const tweetMedia = field('tweetMedia').disabled ? undefined : field('tweetMedia').checked ? 'all' : 'none';
    const largeMediaOverride = !field('largeMediaOverride').disabled && field('largeMediaOverride').checked;
    const bookmarkOnSave=handling!=='forward'&&!field('bookmarkOnSave').disabled&&field('bookmarkOnSave').checked;
    const operation=handling==='forward'?'Forward':handling==='stage'?'Stage':
        handling==='save_and_forward'?'Save & forward':bookmarkOnSave?'Save and bookmark':'Save';
    const subject=captureSubject();
    completedId=undefined;
    localCapture={id:clientKey,operation,message:'Preparing capture in Firefox…',progress:{startedAt:Date.now()}};
    notice('');
    renderProgress();
    try {
        const requestedMode = choice('mode') as Mode;
        let mode = requestedMode;
        const sensitivity = choice('sensitivity') as Sensitivity;
        let obs: Observation;
        let suppliedTweet:FocalPost|undefined;
        if(restrictedPost(mode)&&!sharesUserContext(handling)){
            const result=await call<{post:FocalPost;observation:Observation}>('restrictedPost',{tabId:target.tabId,url:target.url});
            mode='page';
            obs=result.observation;
            suppliedTweet=result.post;
        } else if (mode === 'content' || mode === 'paired') {
            obs = contentObservation(val('content'), mode === 'paired' ? val('url') : undefined);
        } else if (mode === 'bookmark' || mode === 'url') {
            const url = locator(val('url'));
            obs = target.observation?.locator === url
                ? locatorObservation(url, target.observation.metadata.title, target.observation.privateSignals)
                : locatorObservation(url);
        } else {
            if (!target.tabId || !target.url) throw Error(target.error || 'Open a web page or enter a URL under Capture options.');
            if (mode === 'auto' && target.selectionAvailable) mode = 'selection';
            if (mode === 'auto' && sensitivity !== 'public') mode = 'page';
            obs = target.mode === mode && target.observation?.snapshot ? target.observation
                : await call<Observation>('extract', { target: { tabId: target.tabId, url: target.url, title: target.title,
                    xArticle: target.xArticle, substackPost: target.substackPost, privateSignals: target.privateSignals }, mode, sensitivity });
        }
        const draft = captureDraft({
            destination, mode, sensitivity:suppliedTweet?'restricted':sensitivity,
            note: val('note'), tags: val('tags').split(/[\s,]+/).filter(Boolean),
            handling, observation: obs, tweetMedia:restrictedPost(requestedMode)?undefined:tweetMedia, bookmarkOnSave: bookmarkOnSave || undefined,
            tweetCaptionLanguage: captionLanguage || undefined, largeMediaOverride,
        },caps,requestedMode);
        if(suppliedTweet)Object.assign(draft,{suppliedTweet,reprocess:handling==='retain',downloadAttachments:tweetMedia==='all'});
        if (hasArticleImages(draft,caps)) {
            localCapture.message='Collecting X Article images in Firefox…';
            renderProgress();
            await attachArticleImages(draft,caps,clientKey);
        }
        localCapture.message='Submitting to Docsrc…';
        renderProgress();
        const result = await call<ViewState>('submit', { draft: { ...draft, clientKey },profileId,viewBinding:binding });
        const completed=result.completedCapture===clientKey;
        const receipt=completed&&result.last?.id===clientKey?result.last:undefined;
        completedId=receipt?.id;
        if(completed||result.pendingCaptures?.some(p=>p.id===clientKey)){
            await forgetDraft();
            field('bookmarkOnSave').checked=false;
            for(const id of ['content','note','tags'])field(id).value='';
        }
        clientKey=crypto.randomUUID();
        field('largeMediaOverride').checked=false;
        lookup=undefined;
        show(result);
        const feedback=completed ? result.statusMessage??'Capture submitted.' :
            (result.statusMessage?result.statusMessage+' ':'')+'Check this capture under Pending submissions.';
        // A definitive rejection already has a safe server explanation. Reserve
        // the reconciliation instructions for submissions without a final result.
        notice(result.submissionError??(completed?feedback:failure(operation,feedback,subject)),!completed);
    } finally {
        localCapture=undefined;
        renderProgress();
        $('captureActions').inert = false;
        $('capturePanel').inert = false;
        $('sourcePanel').inert = false;
        busy = false;
        group('profileSelect').disabled=false;
        group('destination').disabled=false;
    }
}
for(const handling of HANDLINGS)
    action(captureActions[handling],()=>submitCapture(handling),updateConstraints,()=>({item:captureSubject(),
        next:'Check the capture options and selected destination before trying again.'}));
action('settings', () => browser.runtime.openOptionsPage());
async function refreshRecent(reportFailure=false) {
    if (refreshing || !state.connected || !state.recent?.length || monitorProfile(target.url)) return;
    refreshing = true;
    renderReceipts(state);
    const profileId=state.activeProfile,binding=state.viewBinding,mark=connectionCheck;
    try {
        const s = await call<ViewState>('refresh',{profileId,viewBinding:binding});
        if(busy||mark!==connectionCheck||state.activeProfile!==profileId||state.viewBinding!==binding) return;
        if(s.activeProfile!==profileId||s.viewBinding!==binding||!s.connected) show(s);
        else {
            // Do not reset destination, draft, preview or capture form on a status-only refresh.
            state = { ...state, recent: s.recent, last: s.last };
            renderReceipts(state);
            renderProgress();
        }
    } catch(error) {
        if(mark===connectionCheck&&state.activeProfile===profileId&&state.viewBinding===binding){
            const recent=state.recent?.map(entry=>entry.rejected?entry:{...entry,stale:true});
            state={...state,recent,last:recent?.[0]};
            if(reportFailure)notice(failure('Refresh capture receipts',error,serverLabel(profileId),'Check the server connection and try Refresh again.'),true);
        }
    } finally {
        refreshing = false;
        renderReceipts(state);
    }
}
function refreshRecentOnOpen() {
    const binding=state.viewBinding;
    if(!targetReady||!binding||!state.recent?.length||refreshing||binding===lastAutoRefresh)return;
    lastAutoRefresh=binding;
    void refreshRecent();
}
action('refresh',()=>refreshRecent(true));
action('dashboard',async()=>{if(!state.dashboard)throw Error('The dashboard URL is unavailable.');
    await browser.tabs.create({url:state.dashboard});},undefined,()=>({item:serverLabel(),next:'Check the dashboard path in Settings.'}));
action('mapContainer',async()=>{
    if(busy||!state.viewBinding)return;
    const recheck=checkingConnection;
    stopConnectionCheck();
    busy=true;
    show(state);
    try {
        show(await call<ViewState>('mapContainer',{profileId:state.activeProfile,viewBinding:state.viewBinding}));
    } finally {
        busy=false;
        if(recheck)void refreshConnection();
        else show(state);
    }
});
async function init() {
    const context = location.hash.slice(1);
    useRoute(await call<PopupRoute>('openRoute',{context}));
    const connection=call<ViewState>('popupState').then(s=>{
        show(s);
        void refreshConnection();
    }).catch(e=>{
        checkingConnection=false;
        show({...state,connectionError:(e as Error).message});
    });
    try {
        target = await call<Target>('target', context ? { context } : {});
    }
    catch (e) {
        target = { mode: 'auto', error: (e as Error).message };
    }
    if (target.observation?.profile_hint === 'tweet' && !target.xArticle)
        $('captureOptions').after($('sourcePreview'));
    field('url').value = target.observation?.locator || target.url || '';
    setChoices(group('mode'),[
        ['auto','Automatic'],['selection','Selected text'],['url','Retrieve a URL'],['page','Page text'],
        ['bookmark','Bookmark only'],['content','Pasted text'],['paired','URL and pasted text'],
    ],target.mode);
    setChoices(group('sensitivity'),[['public','Public'],['restricted','Restricted'],['unknown','Unknown']],
        target.observation?.privateSignals ? 'restricted' : 'public');
    targetReady=true;
    show(state);
    if (target.error)
        notice(failure('Read capture target',target.error,target.title||'Current tab','Reopen the add-on on the intended page or enter a URL.'),true);
    await connection;
    refreshRecentOnOpen();
    await setupBatch(!context&&target.observation?.profile_hint==='tweet'&&!target.xArticle,updateConstraints);
}
void init().catch(e=>notice(failure('Open capture popup',e,undefined,'Reopen the Docsrc add-on.'),true));
