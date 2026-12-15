import { type Account, type Example, type Monitoring, type Profile, type Rubric, monitorProfile } from './monitoring.js';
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
    if(title){label.title=title;input.title=title;} parent.append(label,input); return input;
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
        const remove=button('Remove',()=>{editors.splice(editors.findIndex(e=>e.node===node),1);node.remove();addButton.disabled=false;});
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

function renderForm(m:Monitoring,form:HTMLFormElement,onSave:(account:Account)=>Promise<void>,onCancel:()=>void) {
    form.replaceChildren();
    const a=m.account,p=a.policy,r=p?.classifier??{};
    const reason=textarea(form,'Monitoring reason (used by classifier)',a.monitoring_reason,2048);
    const admission=optionField(form,'Processing',processing,p?.admission??null,labelFor(processing,m.parent_policy.admission));
    const archive=optionField(form,'Archive policy',archives,p?.archive??null,labelFor(archives,m.parent_policy.archive));
    const delivery=optionField(form,'Allow delivery',deliveries,p?.delivery_enabled==null?null:String(p.delivery_enabled),labelFor(deliveries,m.parent_policy.delivery_enabled));
    const classifiers=el('fieldset');classifiers.className='monitor-criteria';form.append(classifiers);classifiers.append(el('h3','Classification criteria'),el('p','Optional additions to collection and connector criteria.','hint'));
    const rubrics=criteria.map(([key,label])=>[key,textarea(classifiers,label,r[key]??'',4096)] as const);
    const examples=groups.map(group=>[group[0],exampleEditor(classifiers,group,r[group[0]]??[])] as const);
    const updateCriteria=()=>{classifiers.hidden=(archive.value||m.parent_policy.archive)==='all';classifiers.disabled=classifiers.hidden;};
    archive.onchange=updateCriteria;updateCriteria();
    const discovery=el('details');discovery.append(el('summary','Polling and media'));form.append(discovery);
    const enabled=box(discovery,'Monitor this author',a.enabled);
    const priority=box(discovery,'Priority polling',a.priority,'More frequent polling for time-sensitive sources.');
    priority.disabled=!a.priority&&m.priority_count>=m.priority_author_limit;
    if(priority.disabled) discovery.append(el('p','Connector priority limit reached.','hint'));
    const poll=number(discovery,'Polling interval override (seconds)',a.poll_interval_seconds,m.min_interval_seconds,m.max_interval_seconds);
    poll.placeholder='Inherit from connector';
    const replies=box(discovery,'Include replies',a.include_replies,'Reply-discovery changes require a completed polling window.');
    const thread=box(discovery,'Include conversation context',a.include_thread);
    const media=optionField(discovery,'Download media',mediaOptions,a.media,labelFor(mediaOptions,m.default_media));
    const image=number(discovery,'Maximum image size (MiB)',a.image_max_bytes/1048576,1/1048576,25,'any');
    const video=number(discovery,'Maximum video size (MiB)',a.video_max_bytes/1048576,1/1048576,25,'any');
    image.required=true;video.required=true;
    const initial=optionField(discovery,'Collect posts',history,a.initial_mode??m.initial_mode);
    initial.disabled=m.monitored;
    const dayGroup=el('div');discovery.append(dayGroup);
    const days=number(dayGroup,'Backfill days',a.backfill_days??m.backfill_days??7,1,90);days.required=true;days.disabled=m.monitored;
    const updateDays=()=>{dayGroup.hidden=initial.value!=='backfill';};initial.onchange=updateDays;updateDays();
    const actions=el('div','','buttons monitor-actions');const submit=el('button',m.monitored?'Save changes':'Monitor author','primary');submit.type='submit';
    const cancel=button('Cancel',onCancel);actions.append(submit,cancel);form.append(actions);
    discovery.addEventListener('invalid',e=>{discovery.open=true;},true);
    form.onsubmit=async e=>{
        e.preventDefault();
        try {
            const classifier:Rubric={...r};
            // Hiding criteria does not discard existing author additions.
            if(!classifiers.hidden){
                for(const [key,input] of rubrics) classifier[key]=optional(input.value);
                for(const [key,read] of examples) classifier[key]=read();
            }
            const account:Account={...a,admission:null,enabled:enabled.checked,priority:priority.checked,monitoring_reason:reason.value,
                media:optional(media.value),include_replies:replies.checked,include_thread:thread.checked,
                poll_interval_seconds:poll.value?Number(poll.value):null,
                image_max_bytes:Math.round(Number(image.value)*1048576),video_max_bytes:Math.round(Number(video.value)*1048576),
                initial_mode:m.monitored?a.initial_mode:initial.value,
                backfill_days:m.monitored?a.backfill_days:initial.value==='backfill'?Number(days.value):null,
                policy:{admission:optional(admission.value),archive:optional(archive.value),delivery_enabled:delivery.value===''?null:delivery.value==='true',classifier}};
            form.inert=true;submit.textContent='Saving…';await onSave(account);
        } catch(e){text('monitorStatus',(e as Error).message);} finally{form.inert=false;submit.textContent=m.monitored?'Save changes':'Monitor author';}
    };
}

let key='', latest:Monitoring|undefined, current:Profile|undefined, args:Record<string,unknown>={}, epoch=0;
const form=()=> $<HTMLFormElement>('monitorForm');
const opener=()=> $<HTMLButtonElement>('monitorOpen');
function status(m:Monitoring){
    return m.queued?'Settings queued for the current poll to finish.':m.monitored?
        m.connector_enabled===false?'Connector paused.':m.account.enabled?'Monitoring':'Author paused.':'';
}
async function load(mark:number,open=false){
    try{
        const m=await call<Monitoring>('inspectAuthor',args);
        if(mark!==epoch)return;
        latest=m;opener().textContent=m.monitored?'Edit monitoring':'Monitor author';opener().disabled=false;
        text('monitorStatus',status(m));if(open) edit();
    } catch(e){if(mark===epoch){text('monitorStatus',(e as Error).message);opener().textContent='Retry';opener().disabled=false;}}
}
function edit(){
    if(!latest||!current)return;
    const m=latest,mark=epoch,boundArgs={...args};
    const receiptsHidden=$('receiptPanel').hidden;
    hide('monitorForm',false);hide('monitorOpen',true);hide('capturePanel',true);hide('receiptPanel',true);
    const close=()=>{hide('monitorForm',true);hide('monitorOpen',false);hide('capturePanel',false);hide('receiptPanel',receiptsHidden);};
    renderForm(m,form(),async account=>{
        try {
            const result=await call<Monitoring>('saveAuthor',{...boundArgs,generation:m.generation,revision:m.revision,account});
            if(mark!==epoch)return;
            latest=result;opener().textContent='Edit monitoring';close();
            text('monitorStatus',result.queued?'Saved. Changes will apply after the current poll.':result.connector_enabled===false?'Saved. Connector remains paused.':'Author settings saved.');
        } catch(e){
            if(mark!==epoch)return;
            // Preserve the draft; Cancel then Edit re-reads server state.
            // No automatic replay after an unknown outcome.
            text('monitorStatus',(e as Error).message);
            throw e;
        }
    },close);
}
export function syncMonitoring(s:ViewState,target:Target,receiptOnly:boolean){
    const p=!target.linkTarget?monitorProfile(target.url):undefined;
    const next=p&&s.connected&&s.viewBinding&&!s.pending&&!receiptOnly?[s.viewBinding,p.url,target.tabId].join('|'):'';
    if(next===key)return;
    key=next;epoch++;current=p;latest=undefined;hide('monitorForm',true);hide('monitorPanel',!next);hide('monitorOpen',false);
    if(!next||!p)return;
    text('monitorTitle','@'+p.handle);
    if(!s.capabilities?.authorMonitoring){
        hide('monitorOpen',true);text('monitorStatus',s.options?.authentication==='required'?'Monitoring edits require a trusted server.':'Update the Docsrc server to edit author monitoring.');
        return;
    }
    args={profileId:s.activeProfile,viewBinding:s.viewBinding,tabId:target.tabId,authorUrl:p.url};
    opener().disabled=true;text('monitorStatus','Checking monitoring…');
    opener().onclick=()=>{opener().disabled=true;void load(epoch,true);};
    void load(epoch);
}
