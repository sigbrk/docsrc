import { siteAccess, type Work, type Preview } from './batch.js';
import { $, action, call, checked, hide, notice, text, val } from './ui.js';

type Progress={media:boolean;rows:Array<Pick<Work,'state'|'label'|'message'> & {tabs:[{status:string}]}>};
let preview:Preview|undefined;
let selected=false;
let timer:number|undefined;
let revision=0;
export const reviewing=()=>!!preview;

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
    $<HTMLInputElement>('batchReprocess').checked=false;
    const list=$('batchRows');
    list.replaceChildren();
    document.body.classList.add('reviewing');
    text('batchHint','Confirm once with Save posts or Stage posts above. Captions and larger limits apply only to public posts.');
    const groups=new Map<string,HTMLElement>();
    const primary=data.rows.find(row=>row.tabs.some(tab=>tab.id===data.activeTab))?.binding;
    for(const [i,row] of data.rows.entries()){
        const label=row.label||'Destination unavailable';
        if(!groups.has(label)){
            const group=document.createElement('div'),title=document.createElement('h3');
            title.textContent=label;
            group.append(title);list.append(group);groups.set(label,group);
        }
        const group=groups.get(label)!;
        const check=document.createElement('input'),line=document.createElement('label');
        check.type='checkbox';check.id='include'+i;
        check.disabled=!!row.error||!row.supported;
        check.checked=!check.disabled&&row.binding===primary;
        line.className='check';
        line.append(check,[row.excerpt||'Post '+row.tabs[0]!.status,row.privacy,
            row.attachments.join(', '),row.history,row.tabs.length>1?row.tabs.length+' tabs':''].filter(Boolean).join(' · '));
        group.append(line);
        if(row.error||!row.supported){
            const warning=document.createElement('p');
            warning.className='warning';
            warning.textContent=row.error||'Update Docsrc for restricted posts.';
            group.append(warning);
        }
        if(row.privacy==='uncertain'&&!row.error){
            const consent=document.createElement('input'),publicLabel=document.createElement('label');
            consent.type='checkbox';consent.id='public'+i;
            publicLabel.className='check hint';
            publicLabel.append(consent,'I confirm this post is public. Retrieve it through public providers.');
            consent.onchange=()=>{
                if(!row.supported)check.disabled=!consent.checked;
                check.checked=consent.checked||row.supported;
            };
            group.append(publicLabel);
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
    const {batch,running,batchError}=await call<{batch?:Progress;running:boolean;batchError?:string}>('batchStatus');
    if(batchError)notice(batchError,true);
    hide('batchProgress',!batch);
    if(!batch)return;
    const counts=new Map<string,number>();
    const list=$('batchResults');
    list.replaceChildren();
    for(const row of batch.rows){
        counts.set(row.state,(counts.get(row.state)??0)+1);
        const p=document.createElement('p');
        p.textContent=[row.label,'Post '+row.tabs[0]!.status,row.state,row.message].filter(Boolean).join(' · ');
        list.append(p);
    }
    const done=batch.rows.filter(r=>!['queued','working','pending'].includes(r.state)).length;
    text('batchCounts',done+'/'+batch.rows.length+' settled · '+Array.from(counts,([k,v])=>v+' '+k).join(' · '));
    hide('batchRetry',running||!batchError&&!counts.has('pending')&&!counts.has('failed')&&!(batch.media&&counts.has('partial')));
    hide('batchClose',running||!counts.has('saved'));
    if(running)timer=window.setTimeout(()=>void progress().catch(e=>notice(e.message,true)),750);
}

export async function confirmPosts(handling:'retain'|'stage'){
    if(!preview)return;
    const choices=preview.rows.map((row,i)=>!checked('include'+i)?null:
        row.privacy==='uncertain'&&checked('public'+i)?'public':'restricted');
    await call('batchStart',{id:preview.id,choices,options:{
        handling,tags:val('tags').split(/[\s,]+/).filter(Boolean),note:val('note'),
        media:checked('tweetMedia'),captions:val('tweetCaptionLanguage').trim(),
        large:checked('largeMediaOverride'),bookmark:checked('bookmarkOnSave'),reprocess:checked('batchReprocess')
    }});
    dismiss();
    text('batchHint','Review posts before saving.');
    await progress();
}

export async function setupBatch(isPost:boolean,update:()=>void){
    action('batchRetry',async()=>{await call('batchRetry');await progress();});
    action('batchClose',async()=>notice('Closed '+await call<number>('batchClose')+' matching tabs.'));
    void progress().catch(e=>notice(e.message,true));
    if(!isPost)return;
    hide('batchPanel',false);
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
