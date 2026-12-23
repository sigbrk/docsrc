import { $, call, hide, text, failure, type ViewState } from './ui.js';

type Suggestions={tags:string[];truncated:boolean};
const input=$<HTMLInputElement>('tags'), list=$('tagSuggestions');
let binding='', epoch=0, loading=false, vocabulary:Suggestions|undefined, args:Record<string,unknown>={}, available=false;
let choices:string[]=[], selected=-1;
function feedback(message:string){text('tagFeedback',message);hide('tagFeedback',!message);}
function close(){
    choices=[];selected=-1;list.replaceChildren();list.hidden=true;
    input.setAttribute('aria-expanded','false');input.removeAttribute('aria-activedescendant');
}
function token(){
    const value=input.value, caret=input.selectionStart??value.length;
    const start=value.lastIndexOf(',',caret-1)+1;
    const tail=value.indexOf(',',caret);
    return {start,end:tail<0?value.length:tail,query:value.slice(start,tail<0?value.length:tail).trim().toLowerCase()};
}
function choose(tag:string){
    const {start,end}=token();
    const head=input.value.slice(0,start), tail=input.value.slice(end);
    const prefix=head+(head?' ':'')+tag;
    input.value=prefix+(tail||', ');
    input.focus();input.setSelectionRange(prefix.length+(tail?1:2),prefix.length+(tail?1:2));
    input.dispatchEvent(new Event('input',{bubbles:true}));
    close();
}
function select(index:number){
    selected=index;
    for(const [i,node] of Array.from(list.children).entries())node.setAttribute('aria-selected',String(i===index));
    if(index<0){input.removeAttribute('aria-activedescendant');return;}
    const active=list.children[index] as HTMLElement;
    input.setAttribute('aria-activedescendant',active.id);
    active.scrollIntoView({block:'nearest'});
}
function render(){
    close();
    if(document.activeElement!==input||!vocabulary)return;
    const {start,end,query}=token();
    const used=new Set((input.value.slice(0,start)+','+input.value.slice(end)).split(/[\s,]+/).filter(Boolean).map(t=>t.toLowerCase()));
    choices=vocabulary.tags.filter(t=>!used.has(t.toLowerCase())&&t.toLowerCase().includes(query))
        .sort((a,b)=>Number(!a.toLowerCase().startsWith(query))-Number(!b.toLowerCase().startsWith(query))||a.localeCompare(b)).slice(0,9);
    if(!choices.length)return;
    for(const [i,tag] of choices.entries()){
        const row=document.createElement('div');row.className='topic-suggestion';row.id='capture-tag-option-'+i;
        row.setAttribute('role','option');row.setAttribute('aria-selected','false');
        const name=document.createElement('span');name.className='topic-suggestion-path';name.textContent=tag;
        row.append(name);row.onpointerdown=e=>e.preventDefault();row.onclick=()=>choose(tag);list.append(row);
    }
    list.hidden=false;input.setAttribute('aria-expanded','true');
}
async function load(){
    if(vocabulary){render();return;}
    if(loading||!binding||!available)return;
    const mark=epoch;loading=true;feedback('Loading tags…');
    try{
        const result=await call<Suggestions>('captureTags',args);
        if(mark!==epoch)return;
        vocabulary=result;feedback(result.truncated?'Suggestions limited; you can still enter any tag.':'');render();
    }catch(e){if(mark===epoch)feedback(failure('Load tag suggestions',e,typeof args.destination==='string'?args.destination:undefined,
        'Type a tag directly or reconnect to refresh suggestions.'));}
    finally{if(mark===epoch)loading=false;}
}
export function syncTagPicker(s:ViewState){
    const next=s.connected?s.viewBinding??'':'';
    if(next===binding&&available===!!s.capabilities?.captureTags)return;
    binding=next;available=!!s.capabilities?.captureTags;epoch++;vocabulary=undefined;loading=false;close();
    args={profileId:s.activeProfile,viewBinding:s.viewBinding};
    feedback(binding&&!available?'Update the Docsrc server to enable tag suggestions.':'');
    if(document.activeElement===input)void load();
}
input.addEventListener('focus',()=>void load());
input.addEventListener('input',()=>{if(vocabulary)render();else void load();});
input.addEventListener('blur',close);
input.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&!list.hidden){e.preventDefault();close();return;}
    if(e.key==='ArrowDown'||e.key==='ArrowUp'){
        if(list.hidden)render();
        if(choices.length){e.preventDefault();select(selected<0?(e.key==='ArrowDown'?0:choices.length-1):(selected+(e.key==='ArrowDown'?1:-1)+choices.length)%choices.length);}
    }else if(e.key==='Enter'&&selected>=0&&!list.hidden){e.preventDefault();choose(choices[selected]!);}
});
