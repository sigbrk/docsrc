import { siteAccess, type Work, type Preview } from './batch.js';
import { $, action, call, checked, hide, notice, text, val } from './ui.js';

type Progress={id:string;media:boolean;rows:Array<Pick<Work,'state'|'label'|'message'> & {tabs:[{status:string}]}>};
let resultId:string|undefined;
let progressRevision=0;
let preview:Preview|undefined;
let included:boolean[]=[];
let timer:number|undefined;
let revision=0;
export const reviewing=()=>!!preview;

function selection(handling:'retain'|'stage'){
    return preview!.rows.map((row,i)=>!!included[i]&&(handling==='retain'||!row.saved));
}

export function updateBatchActions(){
    if(!preview)return;
    for(const handling of ['retain','stage'] as const){
        const save=handling==='retain';
        const button=$<HTMLButtonElement>(save?'submit':'stageSubmit');
        const count=selection(handling).filter(Boolean).length;
        button.textContent=(save?'Save ':'Stage ')+count+(count===1?' post':' posts');
        if(!count)button.disabled=true;
        if(!save)button.title=!count&&included.some(Boolean)?'Already saved posts cannot be staged.':'';
    }
    $('submit').classList.add('primary');
}

function dismiss(){
    revision++;
    $('captureActions').inert=false;
    preview=undefined;
    hide('batchPanel',true);
    hide('batchRows',true);
    $('batchRows').replaceChildren();
    document.body.classList.remove('reviewing');
}

async function review(){
    dismiss();
    const current=revision;
    text('submit','Checking posts…');
    $('captureActions').inert=true;
    let data:Preview;
    try { data=await call<Preview>('batchPreview',{selected:true}); }
    finally { if(current===revision)$('captureActions').inert=false; }
    if(current!==revision)return;
    preview=data;
    included=[];
    const list=$('batchRows');
    list.replaceChildren();
    document.body.classList.add('reviewing');
    const groups=new Map<string,HTMLElement>();
    const bindings=new Set(data.rows.map(row=>row.binding).filter(Boolean));
    const primary=bindings.size===1?[...bindings][0]:
        data.rows.find(row=>row.tabs.some(tab=>tab.id===data.activeTab))?.binding;
    // Normal selection needs only the Save and Stage buttons. Keep destination
    // choices explicit when a selection crosses server or collection boundaries.
    for(const [i,row] of data.rows.entries()){
        const unavailable=!!row.error||!row.supported;
        included[i]=!unavailable&&!!primary&&row.binding===primary;
        if(bindings.size<=1&&!unavailable)continue;
        const label=row.label||'Destination unavailable';
        if(!groups.has(label)){
            const group=document.createElement('div'),title=document.createElement('h3');
            title.textContent=label;
            group.append(title);list.append(group);groups.set(label,group);
        }
        const group=groups.get(label)!;
        const line=document.createElement('div'),toggle=document.createElement('button');
        toggle.type='button';toggle.id='include'+i;
        toggle.disabled=unavailable;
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
    hide('batchRows',!list.childElementCount);
}

async function enable(){
    const counts=await call<{all:number;selected:number}>('batchCounts');
    hide('enableBatch',true);
    if(counts.selected>1)await review();
    else dismiss();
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
    await call('batchStart',{id:preview.id,included:selection(handling),options:{
        handling,tags:val('tags').split(/[\s,]+/).filter(Boolean),note:val('note'),
        media:checked('tweetMedia'),captions:val('tweetCaptionLanguage').trim(),
        large:checked('largeMediaOverride'),bookmark:checked('bookmarkOnSave')
    }});
    dismiss();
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
    $('batchRows').addEventListener('click',event=>{
        if(event.target instanceof HTMLButtonElement)update();
    });
    action('enableBatch',async()=>{
        if(await browser.permissions.request(siteAccess))await enable();
        else text('batchHint','Access declined. Single-tab capture remains available. Enable access to read other X tabs.');
    },update);
    for(const id of ['destination','profileSelect'])$(id).addEventListener('change',()=>{if($('enableBatch').hidden)dismiss();});
    if(await browser.permissions.contains(siteAccess))await enable();
    else hide('batchPanel',false);
    update();
}
