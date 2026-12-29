import { type Account, type DiscoveryContext, type Example, type Monitoring, type PollTier, type ResearchPriority, type Rubric, monitorProfile, researchPriorities } from './monitoring.js';
import { $, call, choose, choiceValue, hide, setChoices, text, failure, type Choice, type ViewState } from './ui.js';
import type { Target } from './contracts.js';

const processing:Choice[]=[['automatic','Automatic — apply policies'],['review','Manual approval']];
const archives:Choice[]=[['all','Archive everything'],['all_relevant','Archive relevant material'],['relevant_and_durable','Archive relevant material worth keeping long-term'],['none','Do not archive']];
const deliveries:Choice[]=[['true','Yes'],['false','No']];
const mediaOptions:Choice[]=[['none','None'],['images','Images'],['videos','Videos'],['all','Images and videos']];
const relevance:Choice[]=[['relevant','Relevant'],['irrelevant','Irrelevant'],['uncertain','Uncertain']];
const archival:Choice[]=[['durable','Worth keeping long-term'],['ephemeral','Temporary'],['uncertain','Uncertain']];
const sensitivity:Choice[]=[['time_sensitive','Time-sensitive'],['not_time_sensitive','Not time-sensitive'],['uncertain','Uncertain']];
const horizons:Choice[]=[['hours','Hours'],['days','Days'],['weeks','Weeks'],['unknown','Unknown']];
const groups = [['positive_examples','Positive examples','relevant'],['negative_examples','Negative examples','irrelevant'],['borderline_examples','Borderline examples','uncertain']] as const;
const criteria = [['relevance_boundaries','Relevance boundaries'],['archival_criteria','Archival criteria'],['time_sensitivity_criteria','Time-sensitivity criteria']] as const;
type EditorField = HTMLInputElement | HTMLTextAreaElement | HTMLFieldSetElement | HTMLSelectElement;
type DraftValues = Record<string,string | boolean | Example[]>;
type AuthorDraft = { revision: string; changes: DraftValues };
function el<K extends keyof HTMLElementTagNameMap>(tag:K,value='',className=''):HTMLElementTagNameMap[K] {
    const node=document.createElement(tag); node.textContent=value; if(className) node.className=className; return node;
}
function button(value:string,fn:()=>void,cls='') { const b=el('button',value,cls); b.type='button'; b.onclick=fn; return b; }
function field<T extends HTMLElement>(parent:HTMLElement,name:string,input:T,title?:string):T {
    const label=el('label',name); const id='monitor-'+crypto.randomUUID(); input.id=id; label.htmlFor=id;
    if(title){label.title=title;input.title=title;} const wrapper=el('div');wrapper.append(label,input);parent.append(wrapper);return input;
}
function optionField(parent:HTMLElement,name:string,choices:Choice[],value:string|null,inherit?:string) {
    const group=el('fieldset','','choices');
    group.id='monitor-'+crypto.randomUUID();
    group.append(el('legend',name));
    setChoices(group,inherit===undefined?choices:[['','Inherit · '+inherit],...choices],value??'');
    parent.append(group);
    return group;
}
function labelFor(choices:Choice[],v:unknown){return choices.find(([key])=>key===String(v))?.[1]??String(v);}
function box(parent:HTMLElement,name:string,value:boolean,title?:string){
    const input=el('input');input.type='checkbox';input.checked=value;const label=el('label','','check');label.append(input,document.createTextNode(name));if(title) label.title=title;parent.append(label);return input;
}
function textarea(parent:HTMLElement,name:string,value:string,max:number,rows=3) {
    const input=el('textarea','','fit-textarea');input.value=value;input.maxLength=max;input.rows=rows;return name?field(parent,name,input):(parent.append(input),input);
}
function number(parent:HTMLElement,name:string,value:number|null,min:number,max?:number,step:number|string=1){
    const input=el('input');input.type='number';input.min=String(min);input.step=String(step);
    if(max!==undefined)input.max=String(max);
    input.value=value===null?'':String(value);return field(parent,name,input);
}
function optional(s:string){return s.trim()?s:null;}

function exampleEditor(parent:HTMLElement,group:typeof groups[number],existing:Example[],onEdit:()=>void) {
    const [_,title,defaultLabel]=group;
    parent.append(el('h3',title));
    const rows=el('div');parent.append(rows);
    const editors:{node:HTMLElement;read:()=>Example}[]=[];
    const add=(example:Example)=>{
        if(editors.length>=12) return;
        const node=el('div','','example'), tools=el('div','','receipt-heading');
        const heading=el('span','Example','example-label');
        const remove=button('Remove',()=>{
            editors.splice(editors.findIndex(e=>e.node===node),1);
            node.remove();
            addButton.disabled=false;
            onEdit();
        },'danger');
        tools.append(heading,remove);node.append(tools);rows.append(node);
        const excerpt=textarea(node,'Post excerpt',example.excerpt,2048,3);excerpt.required=true;
        const rel=optionField(node,'Relevance',[['','Not specified'],...relevance],example.relevance);
        const arch=optionField(node,'Archival value',[['','Not specified'],...archival],example.archival_value);
        const time=optionField(node,'Time sensitivity',[['','Not specified'],...sensitivity],example.time_sensitivity);
        const horizonDiv=el('div');node.append(horizonDiv);
        const horizon=optionField(horizonDiv,'Useful lifetime',[['','Not specified'],...horizons],example.horizon);
        const update=()=>{horizonDiv.hidden=choiceValue(time)!=='time_sensitive';};time.onchange=update;update();
        const explanation=textarea(node,'Explanation (optional)',example.explanation,512,2);
        editors.push({node,read:()=>({
            excerpt:excerpt.value,relevance:optional(choiceValue(rel)),archival_value:optional(choiceValue(arch)),
            time_sensitivity:optional(choiceValue(time)),horizon:optional(choiceValue(horizon)),explanation:explanation.value,
        })});
        addButton.disabled=editors.length>=12;
    };
    const addButton=button('Add example',()=>{
        add({excerpt:'',relevance:defaultLabel,archival_value:null,time_sensitivity:null,horizon:null,explanation:''});
        onEdit();
    });
    parent.append(addButton);for(const example of existing) add(example);
    return {
        read:()=>editors.map(e=>e.read()),
        restore:(values:Example[])=>{
            editors.length=0;
            rows.replaceChildren();
            addButton.disabled=false;
            for(const example of values)add(example);
        },
    };
}

function formSection(parent:HTMLElement,title:string){
    const section=el('div','','form-section');section.append(el('h2',title));parent.append(section);return section;
}
function originEditor(parent:HTMLElement,value:DiscoveryContext|null|undefined){
    const details=formSection(parent,'Followed because');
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
    url.addEventListener('input',()=>{post=null;refresh();});
    excerpt.addEventListener('input',refresh);refresh();
    return {
        fields:{originNote:note,originUrl:url,originExcerpt:excerpt,originIncludeExcerpt:include},
        hasPost:()=>!!post,
        clearPost:()=>{post=null;refresh();},
        read:()=>{
            const result:DiscoveryContext={note:note.value.trim(),url:url.value.trim(),excerpt:post?'':excerpt.value.trim(),post,include_excerpt:include.checked};
            return result.note||result.url||result.excerpt||result.post?result:null;
        },
    };
}
function fieldValue(field:EditorField):string|boolean {
    if(field instanceof HTMLFieldSetElement)return choiceValue(field);
    return field instanceof HTMLInputElement&&field.type==='checkbox'?field.checked:field.value;
}
function restoreField(field:EditorField,value:string|boolean):boolean {
    if(fieldValue(field)===value)return true;
    if(field instanceof HTMLFieldSetElement){
        if(field.disabled||typeof value!=='string'||!Array.from(field.querySelectorAll('input')).some(input=>input.value===value&&!input.disabled))return false;
        choose(field,value);
        field.dispatchEvent(new Event('change'));
    }else if(field instanceof HTMLSelectElement){
        if(typeof value!=='string'||!Array.from(field.options).some(option=>option.value===value))return false;
        field.value=value;
        field.dispatchEvent(new Event('change'));
    }else if(field instanceof HTMLInputElement&&field.type==='checkbox'){
        field.checked=value===true;
    }else if(typeof value==='string'){
        field.value=value;
        field.dispatchEvent(new Event('input'));
    }
    return true;
}
function twitterControls(m:Extract<Monitoring,{kind:'twitter'}>,discovery:HTMLElement,checks:HTMLElement,initialFields:HTMLElement){
    const a=m.account;
    const thread=box(checks,'Include author thread',a.include_thread);
    const reposts=box(checks,'Include reposts',a.include_reposts??false);
    const timing=el('div');discovery.append(timing);
    const selectedTier=a.poll_tier??(a.priority?'high':'standard');
    const atHighLimit=selectedTier!=='high'&&m.priority_count>=m.priority_author_limit;
    const tier=optionField(m.monitored?timing:initialFields,'Polling tier',
        [['high','High',atHighLimit],['standard','Standard'],['low','Low',a.poll_tier===undefined]],selectedTier);
    if(atHighLimit)tier.title='Connector High tier limit reached.';
    const poll=number(timing,'Author poll override (minutes)',a.poll_interval_seconds==null?null:a.poll_interval_seconds/60,m.min_interval_seconds/60,m.max_interval_seconds/60,'any');
    poll.placeholder='Automatic';
    const mediaFields=el('div');discovery.append(mediaFields);
    const media=optionField(mediaFields,'Download media',mediaOptions,a.media,labelFor(mediaOptions,m.default_media));
    const replies=optionField(mediaFields,'Replies',[['selective','Selective'],['normal','Normal'],['disabled','Disabled']],a.include_replies?(a.reply_criteria??'selective'):'disabled');
    let preferred=a.reply_criteria??'selective',archiveAll:boolean|undefined;
    const updateReplies=(all:boolean)=>{
        if(archiveAll===all)return;
        const replyValue=choiceValue(replies);
        const on=replyValue!=='disabled';
        if(archiveAll===false&&on)preferred=replyValue==='normal'?'normal':'selective';
        archiveAll=all;
        const choices:Choice[]=all?[['normal','Yes'],['disabled','No']]:[['selective','Selective'],['normal','Normal'],['disabled','Disabled']];
        setChoices(replies,choices,on?(all?'normal':preferred):'disabled');
    };
    replies.addEventListener('change',()=>{const value=choiceValue(replies);if(!archiveAll&&value!=='disabled')preferred=value==='normal'?'normal':'selective';});
    const limits=el('div','','two');discovery.append(limits);
    const image=number(limits,'Max image size (MiB)',a.image_max_bytes/1048576,1/1048576,25,'any');
    const video=number(limits,'Max video size (MiB)',a.video_max_bytes/1048576,1/1048576,25,'any');
    image.required=true;video.required=true;
    const updateMedia=()=>{
        const mode=choiceValue(media)||m.default_media;
        for(const [field,show,original] of [[image,['images','all'].includes(mode),a.image_max_bytes],[video,['videos','all'].includes(mode),a.video_max_bytes]] as const){
            if(!show&&!field.validity.valid)field.value=String(original/1048576);
            field.disabled=!show;field.parentElement!.hidden=!show;
        }
        limits.hidden=image.disabled&&video.disabled;
    };
    media.onchange=updateMedia;updateMedia();
    return {
        fields:{thread,reposts,tier,poll,media,image,video},
        updateReplies,
        draft:()=>({includeReplies:choiceValue(replies)!=='disabled',replyCriteria:preferred}),
        restore:(changes:DraftValues,original:DraftValues)=>{
            if(changes.replyCriteria==='selective'||changes.replyCriteria==='normal')preferred=changes.replyCriteria;
            choose(replies,(changes.includeReplies??original.includeReplies)?archiveAll?'normal':preferred:'disabled');
        },
        read:()=>{
            const tierValue=choiceValue(tier);
            return {...a,priority:tierValue==='high',...(a.poll_tier===undefined?{}:{poll_tier:tierValue as PollTier}),
                media:optional(choiceValue(media)),include_replies:choiceValue(replies)!=='disabled',reply_criteria:preferred,
                include_thread:thread.checked,include_reposts:reposts.checked,
                poll_interval_seconds:poll.value?Math.round(Number(poll.value)*60):null,
                image_max_bytes:Math.round(Number(image.value)*1048576),video_max_bytes:Math.round(Number(video.value)*1048576)};
        },
    };
}

function channelControls(m:Extract<Monitoring,{kind:'youtube'}>,discovery:HTMLElement,checks:HTMLElement){
    const a=m.account;
    const priority=box(checks,'Priority monitoring',a.priority);
    const poll=number(discovery,'Channel poll override (hours)',a.poll_interval_seconds==null?null:a.poll_interval_seconds/3600,
        m.min_interval_seconds/3600,m.max_interval_seconds/3600,'any');
    poll.placeholder='Automatic';
    const language=field(discovery,'Caption language override',el('input'),'Language code such as en or fr-CA');
    language.maxLength=32;
    language.value=a.language??'';
    language.placeholder='Inherit · '+m.default_language;
    return {
        fields:{priority,poll,language},
        read:()=>({...a,priority:priority.checked,language:language.value.trim()||null,
            poll_interval_seconds:poll.value?Math.round(Number(poll.value)*3600):null}),
    };
}

function renderForm(m:Monitoring,form:HTMLFormElement,storageKey:string,draft:AuthorDraft|undefined,
                    onSave:(account:Account)=>Promise<void>) {
    form.replaceChildren();
    const formEpoch=epoch;
    const a=m.account,p=a.policy,r=p?.classifier??{};
    const channel=m.kind==='youtube';
    const subject=channel?m.locator:m.account.author_url;
    const combined=[...new Set([a.monitoring_reason,r.research_interests].map(s=>s?.trim()).filter(Boolean))].join('\n\n');
    const researchPriority=a.research_priority===undefined?null:optionField(form,'Research priority',
        Object.entries(researchPriorities),a.research_priority??'standard');
    if(researchPriority)researchPriority.title='Shared across this source’s connectors and included in new delivery events.';
    const reason=textarea(form,'Monitoring reason (used by classifier)',combined,2048);
    reason.placeholder=channel?'Why this channel matters to this collection':'Why this author matters to this collection';
    reason.title='Shared by all platforms linked to this source.';
    let sourceIdentity=a.source_identity??null;
    let source:HTMLSelectElement|undefined;
    if(!m.monitored&&!sourceIdentity&&m.source_choices?.length){
        const selector=el('select');
        selector.append(new Option('New source',''),...m.source_choices.map(s=>
            new Option(s.name+(s.endpoints.length?' — '+s.endpoints[0]:''),s.id)));
        source=field(form,'Source identity',selector);
        form.insertBefore(source.parentElement!,researchPriority??reason.parentElement!);
        source.onchange=()=>{const selected=m.source_choices!.find(s=>s.id===selector.value);
            sourceIdentity=selected?{id:selected.id,revision:selected.revision}:null;
            if(researchPriority)choose(researchPriority,selected?.research_priority??'standard');
            reason.value=selected?.monitoring_reason??'';validateReason();};
    }
    const validateReason=()=>reason.setCustomValidity(reason.value.length>2048?'Shorten the monitoring reason to 2,048 characters.':'');
    reason.addEventListener('input',validateReason);validateReason();
    const initialFields=el('div');
    if(!channel&&!m.monitored)form.append(initialFields);
    const origin=channel?null:originEditor(form,m.account.discovery_context);
    const policy=formSection(form,'Admission policy');
    const admission=optionField(policy,'Processing',processing,p?.admission??null,labelFor(processing,m.parent_policy.admission));
    const archive=optionField(policy,'Archive policy',archives,p?.archive??null,labelFor(archives,m.parent_policy.archive));
    const classifierNotice=el('p','Admission classifier is off for this collection. Items that need classification go to Staging. Enable it in the dashboard’s Classifier settings.','hint monitor-classifier-warning');
    classifierNotice.setAttribute('role','status');policy.append(classifierNotice);
    const delivery=optionField(policy,'Allow delivery',deliveries,p?.delivery_enabled==null?null:String(p.delivery_enabled),labelFor(deliveries,m.parent_policy.delivery_enabled));
    const criteriaPanel=formSection(form,'Classification criteria');
    const classifiers=el('fieldset');classifiers.className='monitor-criteria';criteriaPanel.append(classifiers);classifiers.append(el('p','Optional additions to collection and connector criteria.','hint'));
    const rubrics=criteria.map(([key,label])=>[key,textarea(classifiers,label,r[key]??'',4096)] as const);
    const examples=groups.map(group=>[group[0],exampleEditor(classifiers,group,r[group[0]]??[],keepDraft)] as const);
    const discovery=formSection(form,channel?'Polling and captions':'Polling and media');
    const checks=el('div','','checks');discovery.append(checks);
    const enabled=box(checks,channel?'Monitor this channel':'Monitor this author',a.enabled);
    const controls=channel?channelControls(m,discovery,checks):twitterControls(m,discovery,checks,initialFields);
    const twitter='updateReplies' in controls?controls:null;
    const updateCriteria=()=>{
        const all=(choiceValue(archive)||m.parent_policy.archive)==='all';
        classifierNotice.hidden=all||m.classifier_enabled!==false;
        criteriaPanel.hidden=all;classifiers.disabled=all;
        twitter?.updateReplies(all);
    };
    archive.onchange=updateCriteria;updateCriteria();
    const submitLabel=m.monitored?'Save changes':channel?'Monitor channel':'Monitor author';
    const submit=el('button',submitLabel,'primary');
    submit.type='submit';submit.setAttribute('form',form.id);
    $('monitorPrimary').replaceChildren(submit);
    const fields:Record<string,EditorField>={
        ...(source?{source}:{}),...(researchPriority?{researchPriority}:{}),reason,
        ...origin?.fields,admission,archive,delivery,...Object.fromEntries(rubrics),
        enabled,...controls.fields,
    };
    const readDraft=():DraftValues=>({
        ...Object.fromEntries(Object.entries(fields).map(([key,field])=>[key,fieldValue(field)])),
        ...(origin?{originPost:origin.hasPost()}:{}),...twitter?.draft(),
        ...Object.fromEntries(examples.map(([key,editor])=>[key,editor.read()])),
    });
    const original=readDraft();
    const revision=()=>JSON.stringify([m.generation,m.revision,sourceIdentity]);
    const changedFields=()=>{
        const linked=source&&m.source_choices?.find(candidate=>candidate.id===sourceIdentity?.id);
        const defaults:DraftValues=linked
            ? {...original,reason:linked.monitoring_reason,researchPriority:linked.research_priority??'standard'}
            : original;
        return Object.fromEntries(Object.entries(readDraft()).filter(([key,value])=>
            JSON.stringify(value)!==JSON.stringify(defaults[key])));
    };
    function keepDraft(){
        if(formEpoch!==epoch||form.inert)return;
        const changes=changedFields();
        const operation=Object.keys(changes).length
            ? browser.storage.session.set({[storageKey]:{revision:revision(),changes}})
            : browser.storage.session.remove(storageKey);
        void operation.catch(e=>{if(formEpoch===epoch)setStatus(failure('Keep monitoring draft',e,subject,'Leave the popup open until you save these edits.'));});
    }
    if(draft){
        const changes=draft.changes;
        const requestedSource=changes.source;
        let unavailable=!source&&typeof requestedSource==='string'
            && requestedSource!==sourceIdentity?.id&&(requestedSource!==''||!m.monitored);
        if(changes.originPost===false)origin?.clearPost();
        for(const [key,field] of Object.entries(fields)){
            const value=changes[key];
            if(typeof value==='string'||typeof value==='boolean')unavailable=!restoreField(field,value)||unavailable;
        }
        twitter?.restore(changes,original);
        for(const [key,editor] of examples){
            const value=changes[key];
            if(Array.isArray(value))editor.restore(value);
        }
        if(unavailable||Object.keys(changedFields()).length){
            setStatus(unavailable?'Some choices in your draft are no longer available. Review the settings before saving.':
                draft.revision!==revision()?'Server settings changed. Review your restored draft before saving.':channel?'Unsaved channel edits restored.':'Unsaved author edits restored.');
        }else keepDraft();
    }
    const savesOnChange=(target:EventTarget|null)=>target instanceof HTMLSelectElement||
        target instanceof HTMLInputElement&&target.type==='radio';
    form.oninput=e=>{if(!savesOnChange(e.target))keepDraft();};
    form.onchange=e=>{if(savesOnChange(e.target))keepDraft();};
    form.onsubmit=async e=>{
        e.preventDefault();
        if(form.inert||formEpoch!==epoch)return;
        try {
            const classifier:Rubric={...r};
            delete classifier.research_interests;
            // Hiding criteria does not discard existing author additions.
            if(!classifiers.disabled){
                for(const [key,input] of rubrics) classifier[key]=optional(input.value);
                for(const [key,editor] of examples)classifier[key]=editor.read().map(example=>{
                    if(!example.excerpt.trim()||!(example.relevance||example.archival_value||example.time_sensitivity))
                        throw Error('Each example needs an excerpt and at least one expected classification.');
                    return {...example,horizon:example.time_sensitivity==='time_sensitive'?example.horizon:null};
                });
            }
            const deliveryValue=choiceValue(delivery);
            const account:Account={...controls.read(),admission:null,enabled:enabled.checked,
                monitoring_reason:reason.value,source_identity:sourceIdentity,
                ...(researchPriority?{research_priority:choiceValue(researchPriority) as ResearchPriority}:{}),
                ...(origin?{discovery_context:origin.read()}:{}),
                initial_mode:m.monitored?a.initial_mode:'from_now',
                backfill_days:m.monitored?a.backfill_days:null,
                policy:{admission:optional(choiceValue(admission)),archive:optional(choiceValue(archive)),delivery_enabled:deliveryValue===''?null:deliveryValue==='true',classifier}};
            form.inert=true;submit.disabled=true;
            submit.textContent='Saving…';await onSave(account);
        } catch(e){if(formEpoch===epoch)setStatus(failure(submitLabel,e,subject,'Review the settings, then try again.'));} finally{
            if(formEpoch===epoch) form.inert=false;
            submit.disabled=false;submit.textContent=submitLabel;
        }
    };
}

let key='', storageKey='', epoch=0, args:Record<string,unknown>={};
const form=()=> $<HTMLFormElement>('monitorForm');
function setStatus(message:string){
    text('monitorStatus',message);
    hide('monitorStatus',!message);
}
function showBadge(m?:Monitoring){
    const badge=$('monitorBadge');
    const status=m?.queued?'Queued':m?.monitored?(m.connector_enabled===false||!m.account.enabled?'Paused':'Monitoring'):'';
    badge.textContent=status;badge.dataset.tone=status==='Monitoring'?'good':status==='Queued'?'warn':'neutral';badge.hidden=!status;
}
function status(m:Monitoring){
    return m.queued?'Settings queued for the current poll to finish.':m.monitored&&m.connector_enabled===false?'Connector paused.':'';
}
function edit(m:Monitoring,mark:number,boundKey:string,draft?:AuthorDraft){
    const boundArgs={...args};
    hide('monitorForm',false);form().inert=false;
    renderForm(m,form(),boundKey,draft,async account=>{
        const result=await call<Monitoring>('saveAuthor',{...boundArgs,generation:m.generation,revision:m.revision,account});
        if(mark!==epoch)return;
        await browser.storage.session.remove(boundKey).catch(()=>{});
        if(mark!==epoch)return;
        showBadge(result);
        edit(result,mark,boundKey);
        setStatus(result.queued?'Saved. Changes will apply after the current poll.':result.connector_enabled===false?'Saved. Connector remains paused.':result.kind==='youtube'?'Channel settings saved.':'Author settings saved.');
    });
}
async function load(mark:number){
    $('monitorPrimary').replaceChildren();
    hide('monitorRetry',true);hide('monitorForm',true);setStatus('Checking monitoring…');
    try{
        const m=await call<Monitoring>('inspectAuthor',args);
        if(mark!==epoch)return;
        const boundKey=m.kind==='youtube'?storageKey+':'+m.account.channel_id:storageKey;
        const entries=await browser.storage.session.get(boundKey).catch(()=>({} as Record<string,unknown>));
        if(mark!==epoch)return;
        showBadge(m);setStatus(status(m));edit(m,mark,boundKey,entries[boundKey] as AuthorDraft|undefined);
    } catch(e){if(mark===epoch){setStatus(failure(monitorProfile(String(args.authorUrl))?.kind==='youtube'?'Load channel monitoring':'Load author monitoring',e,typeof args.authorUrl==='string'?args.authorUrl:$('sourceLabel').textContent||undefined,
        'Check the selected collection and use Retry monitoring.'));hide('monitorRetry',false);}}
}
export function syncMonitoring(s:ViewState,target:Target){
    const p=monitorProfile(target.url);
    const channel=p?.kind==='youtube';
    const supported=channel?s.capabilities?.youtubeMonitoring:s.capabilities?.authorMonitoring;
    const next=p?[s.viewBinding,s.connected,supported,s.options?.authentication,
        p.url,target.tabId,!!target.linkTarget,location.hash].join('|'):'';
    if(next===key)return;
    key=next;epoch++;form().replaceChildren();form().inert=false;$('monitorPrimary').replaceChildren();
    hide('monitorForm',true);hide('monitorRetry',true);setStatus('');showBadge();
    if(!p||!s.connected)return;
    if(target.linkTarget||location.hash){
        setStatus(channel?'Open this channel and click Docsrc in the browser toolbar to monitor it.':'Open this author’s profile and click Docsrc in the browser toolbar to monitor it.');return;
    }
    if(!s.viewBinding){setStatus('Select a collection to start monitoring.');return;}
    if(!supported){
        if(channel){
            setStatus(s.options?.authentication==='required'?'Channel monitoring requires a trusted server.':'Update and restart the Docsrc server to monitor YouTube channels.');return;
        }
        setStatus(s.options?.authentication==='required'?'Author monitoring requires a trusted server.':'Update the Docsrc server to edit author monitoring.');return;
    }
    args={profileId:s.activeProfile,viewBinding:s.viewBinding,tabId:target.tabId,authorUrl:p.url};
    storageKey=`capture-draft:${target.tabId}:${s.viewBinding}:`+(channel?'youtube':'author:'+p.handle.toLowerCase());
    $('monitorRetry').onclick=()=>void load(epoch);
    void load(epoch);
}
