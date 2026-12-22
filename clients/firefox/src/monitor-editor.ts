import { type Account, type DiscoveryContext, type Example, type Monitoring, type PollTier, type ResearchPriority, type Rubric, monitorProfile, researchPriorities } from './monitoring.js';
import { $, call, hide, text, type ViewState } from './ui.js';
import type { Target } from './contracts.js';

type Choice = [string,string];
const processing:Choice[]=[['automatic','Automatic — apply policies'],['review','Manual approval']];
const archives:Choice[]=[['all','Archive everything'],['all_relevant','Archive relevant material'],['relevant_and_durable','Archive relevant material worth keeping long-term'],['none','Do not archive']];
const deliveries:Choice[]=[['true','Yes'],['false','No']];
const mediaOptions:Choice[]=[['none','None'],['images','Images'],['videos','Videos'],['all','Images and videos']];
const history:Choice[]=[['from_now','From now'],['available','Available recent posts'],['backfill','Backfill']];
const relevance:Choice[]=[['relevant','Relevant'],['irrelevant','Irrelevant'],['uncertain','Uncertain']];
const archival:Choice[]=[['durable','Worth keeping long-term'],['ephemeral','Temporary'],['uncertain','Uncertain']];
const sensitivity:Choice[]=[['time_sensitive','Time-sensitive'],['not_time_sensitive','Not time-sensitive'],['uncertain','Uncertain']];
const horizons:Choice[]=[['hours','Hours'],['days','Days'],['weeks','Weeks'],['unknown','Unknown']];
const groups = [['positive_examples','Positive examples','relevant'],['negative_examples','Negative examples','irrelevant'],['borderline_examples','Borderline examples','uncertain']] as const;
const criteria = [['relevance_boundaries','Relevance boundaries'],['archival_criteria','Archival criteria'],['time_sensitivity_criteria','Time-sensitivity criteria']] as const;
function el<K extends keyof HTMLElementTagNameMap>(tag:K,value='',className=''):HTMLElementTagNameMap[K] {
    const node=document.createElement(tag); node.textContent=value; if(className) node.className=className; return node;
}
function button(value:string,fn:()=>void,cls='') { const b=el('button',value,cls); b.type='button'; b.onclick=fn; return b; }
function field<T extends HTMLElement>(parent:HTMLElement,name:string,input:T,title?:string):T {
    const label=el('label',name); const id='monitor-'+crypto.randomUUID(); input.id=id; label.htmlFor=id;
    if(title){label.title=title;input.title=title;} const wrapper=el('div');wrapper.append(label,input);parent.append(wrapper);return input;
}
function optionField(parent:HTMLElement,name:string,choices:Choice[],value:string|null,inherit?:string) {
    const input=el('select'); const options=inherit===undefined?choices:[['','Inherit · '+inherit] as Choice,...choices];
    input.replaceChildren(...options.map(([v,l])=>new Option(l,v))); input.value=value??'';
    return field(parent,name,input);
}
function labelFor(choices:Choice[],v:unknown){return choices.find(([key])=>key===String(v))?.[1]??String(v);}
function box(parent:HTMLElement,name:string,value:boolean,title?:string){
    const input=el('input');input.type='checkbox';input.checked=value;const label=el('label','','check');label.append(input,document.createTextNode(name));if(title) label.title=title;parent.append(label);return input;
}
function textarea(parent:HTMLElement,name:string,value:string,max:number,rows=3) {
    const input=el('textarea');input.value=value;input.maxLength=max;input.rows=rows;return name?field(parent,name,input):(parent.append(input),input);
}
function number(parent:HTMLElement,name:string,value:number|null,min:number,max:number,step:number|string=1){
    const input=el('input');input.type='number';input.min=String(min);input.max=String(max);input.step=String(step);
    input.value=value===null?'':String(value);return field(parent,name,input);
}
function optional(s:string){return s.trim()?s:null;}

function exampleEditor(parent:HTMLElement,group:typeof groups[number],existing:Example[]) {
    const [_,title,defaultLabel]=group;
    parent.append(el('h3',title));
    const rows=el('div');parent.append(rows);
    const editors:{node:HTMLElement;read:()=>Example}[]=[];
    const add=(example:Example)=>{
        if(editors.length>=12) return;
        const node=el('div','','example'), tools=el('div','','receipt-heading');
        const heading=el('span','Example','example-label');
        const remove=button('Remove',()=>{editors.splice(editors.findIndex(e=>e.node===node),1);node.remove();addButton.disabled=false;},'danger');
        tools.append(heading,remove);node.append(tools);rows.append(node);
        const excerpt=textarea(node,'Post excerpt',example.excerpt,2048,3);excerpt.required=true;
        const rel=optionField(node,'Relevance',[['','Not specified'],...relevance],example.relevance);
        const arch=optionField(node,'Archival value',[['','Not specified'],...archival],example.archival_value);
        const time=optionField(node,'Time sensitivity',[['','Not specified'],...sensitivity],example.time_sensitivity);
        const horizonDiv=el('div');node.append(horizonDiv);
        const horizon=optionField(horizonDiv,'Useful lifetime',[['','Not specified'],...horizons],example.horizon);
        const update=()=>{horizonDiv.hidden=time.value!=='time_sensitive';};time.onchange=update;update();
        const explanation=textarea(node,'Explanation (optional)',example.explanation,512,2);
        editors.push({node,read:()=>{
            if(!excerpt.value.trim()||!(rel.value||arch.value||time.value)) throw Error('Each example needs an excerpt and at least one expected classification.');
            return {excerpt:excerpt.value,relevance:optional(rel.value),archival_value:optional(arch.value),
                time_sensitivity:optional(time.value),horizon:time.value==='time_sensitive'?optional(horizon.value):null,explanation:explanation.value};
        }});
        addButton.disabled=editors.length>=12;
    };
    const addButton=button('Add example',()=>add({excerpt:'',relevance:defaultLabel,archival_value:null,time_sensitivity:null,horizon:null,explanation:''}));
    parent.append(addButton);for(const example of existing) add(example);
    return ()=>editors.map(e=>e.read());
}

function disclosure(parent:HTMLElement,title:string){
    const details=el('details','','flat-disclosure');details.append(el('summary',title));parent.append(details);return details;
}
function originEditor(parent:HTMLElement,value:DiscoveryContext|null|undefined){
    const details=disclosure(parent,'Followed because');
    const note=textarea(details,'Discovery note',value?.note??'',800,2);
    note.placeholder='What made you follow this author?';
    const url=el('input');url.type='url';url.maxLength=2048;url.value=value?.url??'';field(details,'Origin link',url);
    let post=value?.post??null;
    const preview=el('div','','preview');details.append(preview);
    const excerpt=textarea(details,'Pasted excerpt',value?.excerpt??'',1200,3);
    excerpt.placeholder='Paste the relevant text';
    const hint=el('p','Fetch a linked origin post in the central dashboard. Existing verified excerpts are retained.','hint');details.append(hint);
    const include=box(details,'Include excerpt in classifier context',value?.include_excerpt??true);
    const refresh=()=>{
        preview.hidden=!post;
        preview.textContent=post? [post.author+' · @'+post.handle,post.text,new Date(post.published_at).toLocaleString(),post.truncated?'Excerpt limited':''].filter(Boolean).join('\n\n'):'';
        excerpt.parentElement!.hidden=!!post;excerpt.disabled=!!post;
        include.parentElement!.hidden=!post&&!excerpt.value.trim();
    };
    details.addEventListener('invalid',()=>{details.open=true;},true);
    url.addEventListener('input',()=>{post=null;refresh();});
    excerpt.addEventListener('input',refresh);refresh();
    return ()=>{
        const result:DiscoveryContext={note:note.value.trim(),url:url.value.trim(),excerpt:post?'':excerpt.value.trim(),post,include_excerpt:include.checked};
        return result.note||result.url||result.excerpt||result.post?result:null;
    };
}
function renderForm(m:Monitoring,form:HTMLFormElement,onSave:(account:Account)=>Promise<void>) {
    form.replaceChildren();
    const formEpoch=epoch;
    const a=m.account,p=a.policy,r=p?.classifier??{};
    const combined=[...new Set([a.monitoring_reason,r.research_interests].map(s=>s?.trim()).filter(Boolean))].join('\n\n');
    const researchPriority=a.research_priority===undefined?null:optionField(form,'Research priority',
        Object.entries(researchPriorities),a.research_priority??'standard');
    if(researchPriority)researchPriority.title='Shared across this source’s connectors and included in new delivery events.';
    const reason=textarea(form,'Monitoring reason (used by classifier)',combined,2048);
    reason.placeholder='Why this author matters to this collection';
    reason.title='Shared by all platforms linked to this source.';
    let sourceIdentity=a.source_identity??null;
    if(!m.monitored&&!sourceIdentity&&m.source_choices?.length){
        const choices:Choice[]=[['','New source'],...m.source_choices.map(s=>[s.id,s.name+(s.endpoints.length?' — '+s.endpoints[0]:'')] as Choice)];
        const source=optionField(form,'Source identity',choices,'');
        form.insertBefore(source.parentElement!,(researchPriority??reason).parentElement!);
        source.onchange=()=>{const selected=m.source_choices!.find(s=>s.id===source.value);
            sourceIdentity=selected?{id:selected.id,revision:selected.revision}:null;
            if(researchPriority)researchPriority.value=selected?.research_priority??'standard';
            reason.value=selected?.monitoring_reason??'';reason.dispatchEvent(new Event('input'));};
    }
    const validateReason=()=>reason.setCustomValidity(reason.value.length>2048?'Shorten the monitoring reason to 2,048 characters.':'');
    reason.addEventListener('input',validateReason);validateReason();
    const initialFields=el('div','','two');
    if(!m.monitored){form.append(initialFields);form.append(el('p','Collect posts as they are discovered, or choose an initial backfill.','hint'));}
    const readOrigin=originEditor(form,a.discovery_context);
    const policy=disclosure(form,'Admission policy');
    const admission=optionField(policy,'Processing',processing,p?.admission??null,labelFor(processing,m.parent_policy.admission));
    const archive=optionField(policy,'Archive policy',archives,p?.archive??null,labelFor(archives,m.parent_policy.archive));
    const delivery=optionField(policy,'Allow delivery',deliveries,p?.delivery_enabled==null?null:String(p.delivery_enabled),labelFor(deliveries,m.parent_policy.delivery_enabled));
    const criteriaPanel=disclosure(form,'Classification criteria');
    const classifiers=el('fieldset');classifiers.className='monitor-criteria';criteriaPanel.append(classifiers);classifiers.append(el('p','Optional additions to collection and connector criteria.','hint'));
    const rubrics=criteria.map(([key,label])=>[key,textarea(classifiers,label,r[key]??'',4096)] as const);
    const examples=groups.map(group=>[group[0],exampleEditor(classifiers,group,r[group[0]]??[])] as const);
    classifiers.addEventListener('invalid',()=>{criteriaPanel.open=true;},true);
    const discovery=disclosure(form,'Polling and media');
    const checks=el('div','','checks');discovery.append(checks);
    const enabled=box(checks,'Monitor this author',a.enabled);
    const thread=box(checks,'Include author thread',a.include_thread);
    const timing=el('div','','two');discovery.append(timing);
    const tier=optionField(m.monitored?timing:initialFields,'Polling tier',
        [['high','High'],['standard','Standard'],['low','Low']],a.poll_tier??(a.priority?'high':'standard'));
    const atHighLimit=tier.value!=='high'&&m.priority_count>=m.priority_author_limit;
    for(const option of tier.options){
        option.disabled=(option.value==='high'&&atHighLimit)||(option.value==='low'&&a.poll_tier===undefined);
    }
    if(atHighLimit)tier.title='Connector High tier limit reached.';
    const initial=optionField(m.monitored?timing:initialFields,'Start collecting',history,a.initial_mode??m.initial_mode);
    initial.disabled=m.monitored;
    const poll=number(timing,'Author poll override (minutes)',a.poll_interval_seconds==null?null:a.poll_interval_seconds/60,m.min_interval_seconds/60,m.max_interval_seconds/60,'any');
    poll.placeholder='Automatic';
    const days=number(m.monitored?timing:initialFields,'Backfill days',a.backfill_days??m.backfill_days??7,1,90);days.required=true;
    const updateDays=()=>{days.parentElement!.hidden=initial.value!=='backfill';days.disabled=m.monitored||initial.value!=='backfill';};initial.onchange=updateDays;updateDays();
    const mediaFields=el('div','','two');discovery.append(mediaFields);
    const media=optionField(mediaFields,'Download media',mediaOptions,a.media,labelFor(mediaOptions,m.default_media));
    const replies=optionField(mediaFields,'Replies',[['selective','Selective'],['normal','Normal'],['disabled','Disabled']],a.include_replies?(a.reply_criteria??'selective'):'disabled');
    let preferred=a.reply_criteria??'selective',archiveAll:boolean|undefined;
    const updateCriteria=()=>{
        const all=(archive.value||m.parent_policy.archive)==='all';
        criteriaPanel.hidden=all;classifiers.disabled=all;
        if(archiveAll===all)return;
        const on=replies.value!=='disabled';
        if(archiveAll===false&&on)preferred=replies.value==='normal'?'normal':'selective';
        archiveAll=all;
        const choices=all?[['normal','Yes'],['disabled','No']]:[['selective','Selective'],['normal','Normal'],['disabled','Disabled']];
        replies.replaceChildren(...choices.map(([v,l])=>new Option(l,v)));
        replies.value=on?(all?'normal':preferred):'disabled';
    };
    replies.addEventListener('change',()=>{if(!archiveAll&&replies.value!=='disabled')preferred=replies.value==='normal'?'normal':'selective';});
    archive.onchange=updateCriteria;updateCriteria();
    const limits=el('div','','two');discovery.append(limits);
    const image=number(limits,'Max image size (MiB)',a.image_max_bytes/1048576,1/1048576,25,'any');
    const video=number(limits,'Max video size (MiB)',a.video_max_bytes/1048576,1/1048576,25,'any');
    image.required=true;video.required=true;
    const updateMedia=()=>{
        const mode=media.value||m.default_media;
        for(const [field,show,original] of [[image,['images','all'].includes(mode),a.image_max_bytes],[video,['videos','all'].includes(mode),a.video_max_bytes]] as const){
            if(!show&&!field.validity.valid)field.value=String(original/1048576);
            field.disabled=!show;field.parentElement!.hidden=!show;
        }
        limits.hidden=image.disabled&&video.disabled;
    };
    media.onchange=updateMedia;updateMedia();
    const actions=el('div','','monitor-actions');const submit=el('button',m.monitored?'Save changes':'Monitor author','primary submit-action');submit.type='submit';
    actions.append(submit);form.append(actions);
    for(const details of [discovery,policy])details.addEventListener('invalid',()=>{details.open=true;},true);
    form.onsubmit=async e=>{
        e.preventDefault();
        try {
            const classifier:Rubric={...r};
            delete classifier.research_interests;
            // Hiding criteria does not discard existing author additions.
            if(!classifiers.disabled){
                for(const [key,input] of rubrics) classifier[key]=optional(input.value);
                for(const [key,read] of examples) classifier[key]=read();
            }
            const account:Account={...a,admission:null,enabled:enabled.checked,priority:tier.value==='high',
                ...(a.poll_tier===undefined?{}:{poll_tier:tier.value as PollTier}),monitoring_reason:reason.value,source_identity:sourceIdentity,
                ...(researchPriority?{research_priority:researchPriority.value as ResearchPriority}:{}),
                discovery_context:readOrigin(),media:optional(media.value),include_replies:replies.value!=='disabled',reply_criteria:preferred,include_thread:thread.checked,
                poll_interval_seconds:poll.value?Math.round(Number(poll.value)*60):null,
                image_max_bytes:Math.round(Number(image.value)*1048576),video_max_bytes:Math.round(Number(video.value)*1048576),
                initial_mode:m.monitored?a.initial_mode:initial.value,
                backfill_days:m.monitored?a.backfill_days:initial.value==='backfill'?Number(days.value):null,
                policy:{admission:optional(admission.value),archive:optional(archive.value),delivery_enabled:delivery.value===''?null:delivery.value==='true',classifier}};
            form.inert=true;
            submit.textContent='Saving…';await onSave(account);
        } catch(e){if(formEpoch===epoch)setStatus((e as Error).message);} finally{
            if(formEpoch===epoch) form.inert=false;
            submit.textContent=m.monitored?'Save changes':'Monitor author';
        }
    };
}

let key='', epoch=0, args:Record<string,unknown>={};
const form=()=> $<HTMLFormElement>('monitorForm');
function setStatus(message:string){text('monitorStatus',message);hide('monitorStatus',!message);}
function showBadge(m?:Monitoring){
    const badge=$('monitorBadge');
    const status=m?.queued?'Queued':m?.monitored?(m.connector_enabled===false||!m.account.enabled?'Paused':'Monitoring'):'';
    badge.textContent=status;badge.dataset.tone=status==='Monitoring'?'good':status==='Queued'?'warn':'neutral';badge.hidden=!status;
}
function status(m:Monitoring){
    return m.queued?'Settings queued for the current poll to finish.':m.monitored&&m.connector_enabled===false?'Connector paused.':'';
}
function edit(m:Monitoring,mark:number){
    const boundArgs={...args};
    hide('monitorForm',false);form().inert=false;
    renderForm(m,form(),async account=>{
        const result=await call<Monitoring>('saveAuthor',{...boundArgs,generation:m.generation,revision:m.revision,account});
        if(mark!==epoch)return;
        showBadge(result);
        setStatus(result.queued?'Saved. Changes will apply after the current poll.':result.connector_enabled===false?'Saved. Connector remains paused.':'Author settings saved.');
        edit(result,mark);
    });
}
async function load(mark:number){
    hide('monitorRetry',true);hide('monitorForm',true);setStatus('Checking monitoring…');
    try{
        const m=await call<Monitoring>('inspectAuthor',args);
        if(mark!==epoch)return;
        showBadge(m);setStatus(status(m));edit(m,mark);
    } catch(e){if(mark===epoch){setStatus((e as Error).message);hide('monitorRetry',false);}}
}
export function syncMonitoring(s:ViewState,target:Target,receiptOnly:boolean){
    const p=monitorProfile(target.url);
    const next=p?[s.viewBinding,s.connected,s.capabilities?.authorMonitoring,s.options?.authentication,receiptOnly,
        p.url,target.tabId,!!target.linkTarget,location.hash].join('|'):'';
    if(next===key)return;
    key=next;epoch++;form().replaceChildren();form().inert=false;
    hide('monitorForm',true);hide('monitorRetry',true);setStatus('');showBadge();
    if(!p||receiptOnly||!s.connected)return;
    if(target.linkTarget||location.hash){
        setStatus('Open this author’s profile and click Docsrc in the browser toolbar to monitor it.');return;
    }
    if(!s.viewBinding){setStatus('Select a collection to monitor this author.');return;}
    if(!s.capabilities?.authorMonitoring){
        setStatus(s.options?.authentication==='required'?'Author monitoring requires a trusted server.':'Update the Docsrc server to edit author monitoring.');return;
    }
    args={profileId:s.activeProfile,viewBinding:s.viewBinding,tabId:target.tabId,authorUrl:p.url};
    $('monitorRetry').onclick=()=>void load(epoch);
    void load(epoch);
}
