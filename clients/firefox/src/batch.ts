import { LOOKUP_WAIT_MS } from './api.js';
import { fail, LIMITS, locator, recognize, X_HOSTS, type FocalPost, type QuotePost } from './contracts.js';
import { readPage } from './extraction.js';
import type { PopupRoute } from './ui.js';

export const siteAccess={origins:X_HOSTS.map(host=>'https://'+host+'/*')};
export type PostTab={id:number; windowId:number; url:string; store?:string; status:string; mappingRevision?:string};
export type BatchRow={
    tabs:PostTab[]; route:PopupRoute; binding:string; profile:string; label:string;
    excerpt:string; privacy?:FocalPost['privacy']; attachments:string[]; saved:boolean; supported:boolean;
    error?:string; digest?:string; identity?:string; history?:string;
};
export type Preview={id:string; activeTab?:number; rows:BatchRow[]};
export type Work=BatchRow & {
    public:boolean; retryMedia?:boolean; key?:string; message?:string;
    state:'queued'|'working'|'pending'|'failed'|'partial'|'saved'|'staged'|'unchanged'|'skipped'|'unverified';
};
export type Batch={id:string; rows:Work[]; options:{handling:'retain'|'stage';tags:string[];note:string;
    media:boolean; captions:string; large:boolean; bookmark:boolean; reprocess:boolean}};

export function identify(tab:Tab):PostTab|undefined {
    if(tab.id===undefined||tab.windowId===undefined||tab.incognito||!tab.url||tab.url.length>LIMITS.url)return;
    if(!URL.canParse(tab.url))return;
    const url=new URL(tab.url);
    if(url.protocol!=='https:'||url.username||url.password||url.port)return;
    try { locator(tab.url); } catch { return; }
    const {profile,id}=recognize(tab.url);
    if(profile==='tweet'&&id)return {id:tab.id,windowId:tab.windowId,url:tab.url,store:tab.cookieStoreId,status:id};
}

async function arcberySelection(windowId:number):Promise<Set<number>|undefined> {
    let timer:ReturnType<typeof setTimeout>|undefined;
    try {
        const reply=await Promise.race([
            browser.runtime.sendMessage('workspace-preview-dev@local.invalid',{action:'getTabSelection',version:1,windowId}),
            new Promise<undefined>(resolve=>{timer=setTimeout(resolve,500);}),
        ]);
        if(!reply||typeof reply!=='object'||!('version' in reply)||reply.version!==1||!('tabIds' in reply))return;
        const ids=reply.tabIds;
        if(!Array.isArray(ids)||ids.length<2||!ids.every(id=>Number.isSafeInteger(id)&&id>=0))return;
        const selected=new Set<number>(ids);
        if(selected.size===ids.length)return selected;
    } catch {
        // Firefox rejects sendMessage when the optional sidebar isn't installed or open.
        return;
    } finally { clearTimeout(timer); }
}

export async function scopes(route?:PopupRoute,includeSelection=true) {
    if(!await browser.permissions.contains(siteAccess)) fail('Enable X tab access to preview posts.');
    const [active]=await browser.tabs.query({active:true,currentWindow:true});
    if(active?.windowId===undefined||!identify(active)||route?.tabId!==undefined&&route.tabId!==active.id)
        fail('Open the toolbar on an individual post.');
    const windowId=active.windowId;
    const ids=includeSelection?await arcberySelection(windowId):undefined;
    const local=(tab:Tab)=>tab.windowId===windowId&&!tab.incognito;
    const tabs=(await browser.tabs.query({windowId})).filter(local);
    const all=tabs.flatMap(tab=>identify(tab)??[]);
    if(!includeSelection)return {all,selected:[]};
    // Validate membership before filtering posts. A mixed selection can contain just one post.
    if(ids&&tabs.filter(tab=>tab.id!==undefined&&ids.has(tab.id)).length===ids.size)
        return {all,selected:all.filter(tab=>ids.has(tab.id))};
    const native=await browser.tabs.query({windowId,highlighted:true});
    return {all,selected:native.filter(local).flatMap(tab=>identify(tab)??[])};
}

export function matchesOriginal(tab:PostTab,live:Tab|undefined) {
    return !!live&&!live.incognito&&live.id===tab.id&&live.windowId===tab.windowId&&live.url===tab.url&&live.cookieStoreId===tab.store;
}

export async function unchanged(tab:PostTab) {
    const live=await browser.tabs.get(tab.id);
    if(!matchesOriginal(tab,live))
        fail('Tab changed. Select the original post again.');
    return live;
}

export function observedMedia(post:FocalPost){
    return [...post.parents??[],post,...post.replies??[]].flatMap(p=>
        [p,p.quote,...p.nested_quotes??[]].flatMap((q:QuotePost|undefined)=>q&&'attachments' in q?q.attachments:[]));
}

export function postIdentity(post:FocalPost){
    return JSON.stringify(post,(key,value)=>key==='attachments'?value.map((a:{kind:string})=>a.kind):value);
}

export async function inspectPost(tab:PostTab,limit:number,restricted=false) {
    let issue='Post is still loading. Open the tab and retry.';
    const until=Date.now()+LOOKUP_WAIT_MS;
    do {
        const live=await unchanged(tab);
        if(live.discarded)fail('Open this discarded tab and retry.');
        if(live.status!=='loading'){
            const results=await browser.scripting.executeScript({target:{tabId:tab.id,frameIds:[0]},
                func:readPage,args:[tab.url,'batch','tweet',tab.status,limit,true,restricted],world:'ISOLATED'});
            await unchanged(tab);
            const r=results[0]?.result;
            if(results.length!==1||!r)fail('Cannot inspect this post. Check site access and retry.');
            if('batchPost' in r && r.batchPost?.status_id===tab.status && r.url===tab.url){
                for(const attachment of observedMedia(r.batchPost)){
                    if(attachment.url){
                        try { locator(attachment.url); } catch { delete attachment.url; }
                    }
                }
                return {post:r.batchPost,observed:r.observed_at};
            }
            issue='error' in r&&r.error||'No unique focal post. Open the post and retry.';
        }
        await new Promise(resolve=>setTimeout(resolve,200));
    }while(Date.now()<until);
    fail(issue);
}
