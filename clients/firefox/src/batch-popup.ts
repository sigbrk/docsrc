import { siteAccess, type Work, type Preview } from './batch.js';
import { $, action, call, checked, hide, notice, text, val } from './ui.js';

type Progress={id:string;media:boolean;rows:Array<Pick<Work,'state'|'label'|'message'> & {tabs:[{status:string}]}>};
let resultId:string|undefined;
let progressRevision=0;
let preview:Preview|undefined;
let selected=false;
let included:boolean[]=[];
let reprocess=false;
let timer:number|undefined;
let revision=0;
export const reviewing=()=>!!preview;

export function updateBatchActions(){
    if(!preview)return;
    const count=preview.rows.filter((row,i)=>included[i]&&(!row.saved||reprocess)).length;
    const posts=count+(count===1?' post':' posts');
    text('submit','Save '+posts);
    text('stageSubmit','Stage '+posts);
    $('submit').classList.add('primary');
    $('stageSubmit').title='';
    if(!count){
        $<HTMLButtonElement>('submit').disabled=true;
        $<HTMLButtonElement>('stageSubmit').disabled=true;
    }
}

function dismiss(){
    revision++;
    $('captureActions').inert=false;
    preview=undefined;
    hide('batchReview',true);
    document.body.classList.remove('reviewing');
}

async function review(selection:boolean){
    dismiss();
    const current=revision;
    selected=selection;
    text('batchHint','Reading visible posts and checking history…');
    $('captureActions').inert=true;
    let data:Preview;
    try { data=await call<Preview>('batchPreview',{selected}); }
    finally { if(current===revision)$('captureActions').inert=false; }
    if(current!==revision)return;
    preview=data;
    included=[];
    reprocess=false;
    $('batchReprocess').setAttribute('aria-pressed','false');
    const list=$('batchRows');
    list.replaceChildren();
    document.body.classList.add('reviewing');
    const groups=new Map<string,HTMLElement>();
    const bindings=new Set(data.rows.map(row=>row.binding).filter(Boolean));
    const primary=bindings.size===1?[...bindings][0]:
        data.rows.find(row=>row.tabs.some(tab=>tab.id===data.activeTab))?.binding;
    const unavailable=data.rows.filter(row=>row.error||!row.supported).length;
    const saved=data.rows.filter(row=>row.saved).length;
    hide('batchReprocess',!saved);
    const destination=bindings.size>1?'Multiple destinations. Review which posts to include.':
        data.rows.find(row=>row.binding===primary)?.label;
    text('batchHint',[destination,saved&&saved+' already saved',unavailable&&unavailable+' unavailable'].filter(Boolean).join(' · '));
    $<HTMLDetailsElement>('batchOptions').open=bindings.size>1||!!unavailable||saved===data.rows.length;
    for(const [i,row] of data.rows.entries()){
        const label=row.label||'Destination unavailable';
        if(!groups.has(label)){
            const group=document.createElement('div'),title=document.createElement('h3');
            title.textContent=label;
            group.append(title);list.append(group);groups.set(label,group);
        }
        const group=groups.get(label)!;
        const line=document.createElement('div'),toggle=document.createElement('button');
        toggle.type='button';toggle.id='include'+i;
        toggle.disabled=!!row.error||!row.supported;
        included[i]=!toggle.disabled&&!!primary&&row.binding===primary;
        function renderToggle(){
            toggle.textContent=included[i]?'Remove':'Include';
            toggle.setAttribute('aria-label',toggle.textContent+' post '+row.tabs[0]!.status);
        }
        renderToggle();
        toggle.onclick=()=>{
            included[i]=!included[i];
            renderToggle();
        };
        line.append([row.excerpt||'Post '+row.tabs[0]!.status,row.privacy,
            row.attachments.join(', '),row.history,row.tabs.length>1?row.tabs.length+' tabs':''].filter(Boolean).join(' · '));
        if(!toggle.disabled)line.append(' ',toggle);
        group.append(line);
        if(row.error||!row.supported){
            const warning=document.createElement('p');
            warning.className='warning';
            warning.textContent=row.error||'Update Docsrc for restricted posts.';
            group.append(warning);
        }
    }
    hide('batchReview',false);
}

async function enable(){
    const counts=await call<{all:number;selected:number}>('batchCounts');
    hide('enableBatch',true);
    hide('batchScopes',false);
    text('batchSelected','Selected posts ('+counts.selected+')');
    text('batchAll','All X posts in this window ('+counts.all+')');
    text('batchHint','Review posts before saving.');
    if(counts.selected>1)await review(true);
}

async function progress(){
    window.clearTimeout(timer);
    const current=++progressRevision;
    const {batch,running,batchError,canDismiss,canClose}=await call<{
        batch?:Progress;running:boolean;batchError?:string;canDismiss:boolean;canClose:boolean;
    }>('batchStatus');
    if(current!==progressRevision)return;
    resultId=batch?.id;
    if(batchError)notice(batchError,true);
    hide('batchProgress',!batch);
    const list=$('batchResults');
    list.replaceChildren();
    if(!batch)return;
    const counts=new Map<string,number>();
    for(const row of batch.rows){
        counts.set(row.state,(counts.get(row.state)??0)+1);
        const p=document.createElement('p');
        p.textContent=[row.label,'Post '+row.tabs[0]!.status,row.state,row.message].filter(Boolean).join(' · ');
        list.append(p);
    }
    const done=batch.rows.filter(r=>!['queued','working','pending'].includes(r.state)).length;
    text('batchCounts',done+'/'+batch.rows.length+' settled · '+Array.from(counts,([k,v])=>v+' '+k).join(' · '));
    hide('batchRetry',running||!batchError&&!counts.has('pending')&&!counts.has('failed')&&!(batch.media&&counts.has('partial')));
    hide('batchDismiss',!canDismiss);
    hide('batchClose',!canClose);
    if(running)timer=window.setTimeout(()=>void progress().catch(e=>notice(e.message,true)),750);
}

export async function confirmPosts(handling:'retain'|'stage'){
    if(!preview)return;
    await call('batchStart',{id:preview.id,included,options:{
        handling,tags:val('tags').split(/[\s,]+/).filter(Boolean),note:val('note'),
        media:checked('tweetMedia'),captions:val('tweetCaptionLanguage').trim(),
        large:checked('largeMediaOverride'),bookmark:checked('bookmarkOnSave'),reprocess
    }});
    dismiss();
    text('batchHint','Review posts before saving.');
    await progress();
}

export async function setupBatch(isPost:boolean,update:()=>void){
    action('batchRetry',async()=>{await call('batchRetry');await progress();});
    action('batchDismiss',async()=>{
        await call('batchDismiss',{id:resultId});
        await progress();
    });
    action('batchClose',async()=>{
        const closed=await call<number>('batchClose',{id:resultId});
        await progress();
        notice(closed?'Closed '+closed+' matching '+(closed===1?'tab.':'tabs.'):'No matching saved tabs could be closed.');
    });
    void progress().catch(e=>notice(e.message,true));
    if(!isPost)return;
    hide('batchPanel',false);
    $('batchReprocess').onclick=()=>{
        reprocess=!reprocess;
        $('batchReprocess').setAttribute('aria-pressed',String(reprocess));
        update();
    };
    $('batchRows').addEventListener('click',event=>{
        if(event.target instanceof HTMLButtonElement)update();
    });
    action('enableBatch',async()=>{
        if(await browser.permissions.request(siteAccess))await enable();
        else text('batchHint','Access declined. Single-tab capture remains available. Enable access to read other X tabs.');
    },update);
    action('batchSelected',()=>review(true),update);
    action('batchAll',()=>review(false),update);
    action('batchRefresh',()=>review(selected),update);
    action('batchSingle',()=>{dismiss();text('batchHint','Review posts before saving.');},update);
    for(const id of ['destination','profileSelect'])$(id).addEventListener('change',dismiss);
    if(await browser.permissions.contains(siteAccess))await enable();
    update();
}
