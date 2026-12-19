"use strict";
// Docsrc Twitter Embed. UI adapted from the supplied X/Twitter Post Embed
// workflow; Docsrc alone owns all canonical notes, evidence and indexing.
const {Plugin, PluginSettingTab, Setting, Modal, Notice, MarkdownView,
       Platform, FileSystemAdapter, TFile, requestUrl, MarkdownRenderChild,
       editorInfoField, editorLivePreviewField} = require("obsidian");

const DEFAULTS = Object.freeze({
    mode: "local", cli: "doc", installation: "", collection: "",
    origin: "http://127.0.0.1:8765", allowLan: false, remoteBinding: null,
    autoPasteEmbed: true, saveOnPaste: false, pasteFormat: "blockquote",
    metadataAtTop: false, separatorPosition: "none",
    mediaMode: "all", copyPathToClipboard: true, openAfterSave: false,
});
const LEGACY_KEYS = ["autoPasteEmbed","saveOnPaste","pasteFormat",
    "metadataAtTop","separatorPosition","mediaMode","copyPathToClipboard","openAfterSave"];
const STATUS_RE = /https?:\/\/(?:www\.)?(?:x\.com|twitter\.com|mobile\.twitter\.com)\/(?:[A-Za-z0-9_]{1,15}|i\/web)\/status\/\d{1,25}(?!\d)(?:\/[A-Za-z0-9_\/-]*)?(?:\?[^\s<>()\[\]"']*)?/gi;
const HEX = /^[0-9a-f]{32}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const COLLECTION = /^[a-z0-9][a-z0-9_-]{0,63}$/;

function canonical(raw) {
    const u = new URL(raw);
    if (!["http:","https:"].includes(u.protocol) || u.username || u.password || u.port ||
        !["x.com","www.x.com","twitter.com","www.twitter.com","mobile.twitter.com"].includes(u.hostname)) {
        throw new Error("Expected a public X/Twitter status URL.");
    }
    const match = u.pathname.match(/^\/(?:[A-Za-z0-9_]{1,15}|i\/web)\/status\/(\d{1,25})(?:\/[^?#]*)?$/);
    if (!match) throw new Error("Expected an X/Twitter status URL, not a profile.");
    return "https://x.com/i/status/" + match[1];
}
function statusId(url) { return canonical(url).split("/").pop(); }
function origin(value, allowLan) {
    const u = new URL(value);
    if (u.username || u.password || u.search || u.hash || u.pathname !== "/")
        throw new Error("Use an exact server origin, without a path or credentials.");
    if (u.protocol === "https:") return u.origin;
    if (u.protocol !== "http:") throw new Error("Use HTTPS or a trusted local HTTP server.");
    if (["localhost","127.0.0.1"].includes(u.hostname)) return u.origin;
    const octets = u.hostname.split(".").map(Number);
    const privateIp = /^\d+\.\d+\.\d+\.\d+$/.test(u.hostname) && octets.every(x => x>=0 && x<=255) &&
        (octets[0]===10 || octets[0]===192 && octets[1]===168 ||
         octets[0]===172 && octets[1]>=16 && octets[1]<=31);
    if (!allowLan || !privateIp) throw new Error("Unencrypted HTTP requires an explicitly trusted private LAN IPv4 address.");
    return u.origin;
}
function requestId() {
    if (!globalThis.crypto || typeof globalThis.crypto.getRandomValues!=="function") throw new Error("Secure randomness unavailable.");
    const bytes=globalThis.crypto.getRandomValues(new Uint8Array(16));
    bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
    const h=Array.from(bytes,x=>x.toString(16).padStart(2,"0")).join("");
    return [h.slice(0,8),h.slice(8,12),h.slice(12,16),h.slice(16,20),h.slice(20)].join("-");
}
function safeRelative(value) {
    return typeof value==="string" && value.endsWith(".md") && !value.startsWith("/") &&
        !/[\r\n\\|[\]]/.test(value) && value.split("/").every(x=>x && x!=="." && x!=="..");
}
function validEmbed(result,url) {
    if (!result || result.schema!=="DocsrcTweetEmbed/v1" || result.status_id!==statusId(url))
        throw new Error("Docsrc returned an unexpected tweet identity.");
    return result;
}
function safeText(value) { return String(value||"").replace(/[\r\n]/g," ").replace(/[\\*_#[\]<>|]/g,"\\$&"); }
function formatEmbed(value, settings) {
    const meta=value.metadata||{};
    const author=safeText((meta.authors||[])[0]||"Unknown author");
    const date=" — "+safeText(meta.published_at||"Date unknown");
    const url=canonical(meta.source_url||("https://x.com/i/status/"+value.status_id));
    let body=String(value.markdown||"").trim();
    // Use the backend's exact rendered thread and owned links, not a second
    // extractor. Remove only its redundant final canonical source link.
    body=body.replace(/\n+\[View source\]\(https:\/\/x\.com\/[A-Za-z0-9_]+\/status\/\d+\)\s*$/,"");
    let footer="— "+author+date+" ([Source]("+url+"))";
    if (value.vault_path && safeRelative(value.vault_path)) footer+=" · [["+value.vault_path+"|Archived tweet]]";
    const combined=settings.metadataAtTop ? footer+"\n\n"+body : body+"\n\n"+footer;
    const quote=combined.split("\n").map(line=>line ? "> "+line : ">").join("\n");
    let result=settings.pasteFormat==="plain" ? combined : settings.pasteFormat==="callout"
        ? "> [!quote] "+author+date+"\n"+quote : quote;
    if (["above","both"].includes(settings.separatorPosition)) result="---\n"+result;
    if (["below","both"].includes(settings.separatorPosition)) result+="\n---";
    return result;
}
function spans(text, existing=false) {
    const result=[];
    let fence=null, offset=0;
    for (const line of text.split("\n")) {
        const marker=line.match(/^\s*(\x60{3,}|~{3,})/);
        if (existing && marker) {
            if (!fence) fence=marker[1]; else if (fence[0]===marker[1][0] && marker[1].length>=fence.length) fence=null;
        } else if (!fence) {
            for (const m of line.matchAll(STATUS_RE)) {
                const start=m.index,end=start+m[0].length;
                if (existing && (line.slice(0,start).endsWith("](") || line.slice(0,start).endsWith("<") ||
                    line.slice(0,start).split("\x60").length%2===0)) continue;
                try { result.push({start:offset+start,end:offset+end,url:canonical(m[0])}); } catch (_) {}
            }
        }
        offset+=line.length+1;
    }
    return result;
}
function replaceSpans(text,matches,values) {
    for (const m of matches.slice().reverse()) {
        if (values.has(m.url)) text=text.slice(0,m.start)+"\n\n"+values.get(m.url)+"\n\n"+text.slice(m.end);
    }
    return text;
}
function protectedNote(editor,file) {
    if(file && file.path.startsWith("reference/"))return true;
    const text=editor.getValue();
    const header=text.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
    return !!(header && /^(?:docsrc_source_id|docsrc_version_id|generated_by):/m.test(header[1])) ||
        !!(file && /(?:^|\/)(?:_authors|\.docsrc)(?:\/|$)|\/[0-9a-f]{32}\/(?:document|\.version-[0-9a-f]{32})\.md$/.test(file.path));
}

// The vault index omits dot directories. Render only content-addressed
// Docsrc media through the adapter, without copying or changing any notes.
const MEDIA_KINDS=Object.freeze({
    jpg:"img",jpeg:"img",png:"img",gif:"img",webp:"img",avif:"img",heic:"img",tiff:"img",
    mp4:"video",mov:"video",webm:"video",mkv:"video",avi:"video",
    mp3:"audio",m4a:"audio",wav:"audio",flac:"audio",aac:"audio",ogg:"audio",opus:"audio",aiff:"audio",caf:"audio"
});
const MEDIA_EMBED_SELECTOR=".internal-embed,.file-embed,.image-embed,.media-embed,.markdown-embed,.embed-error,.docsrc-hidden-media";
const MEDIA_FALLBACK_LIMIT=32*1024*1024;
const IMAGE_MIME={jpg:"image/jpeg",jpeg:"image/jpeg",png:"image/png",gif:"image/gif",
    webp:"image/webp",avif:"image/avif",heic:"image/heic",tiff:"image/tiff"};
const sectionSources=new WeakMap();
function hiddenMediaTarget(raw,sourcePath) {
    if(typeof raw!=="string"||typeof sourcePath!=="string"||raw.length>4096)return null;
    let target;
    try{target=decodeURIComponent(raw);}catch(_){return null;}
    if(!target||/[\x00-\x1f\x7f\\|?#]/.test(target)||target.startsWith("/")||
       /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(target))return null;
    const relative=target.startsWith("./")||target.startsWith("../");
    const source=sourcePath.split("/");
    if(!source.length||source.some(p=>!p||p==="."||p==="..")||sourcePath.includes("\\"))return null;
    const parts=relative?source.slice(0,-1):[];
    for(const part of target.split("/")){
        if(part==="."||!part)continue;
        if(part===".."){
            if(!relative||!parts.length)return null;
            parts.pop();
        }else parts.push(part);
    }
    const dot=parts.indexOf(".docsrc");
    if(dot<0||parts.length!==dot+4||parts[dot+1]!=="assets"||
       !COLLECTION.test(parts[dot+2])||parts.slice(0,dot).some(p=>p.startsWith(".")))return null;
    const match=parts[dot+3].match(/^[0-9a-f]{64}\.([a-z0-9]+)$/);
    if(!match||!Object.prototype.hasOwnProperty.call(MEDIA_KINDS,match[1]))return null;
    return {path:parts.join("/"),kind:MEDIA_KINDS[match[1]]};
}

async function mediaFileInfo(adapter,target) {
    if(Platform.isDesktopApp&&adapter instanceof FileSystemAdapter){
        const fs=require("fs").promises,path=require("path");
        let full=await fs.realpath(adapter.getBasePath());
        const parts=target.path.split("/");
        for(let i=0;i<parts.length;i++){
            full=path.join(full,parts[i]);
            const st=await fs.lstat(full);
            if(st.isSymbolicLink()||(i===parts.length-1?!st.isFile():!st.isDirectory()))return null;
            if(i===parts.length-1)return {size:st.size};
        }
    }
    const info=await adapter.stat(target.path);
    return info?.type==="file"?{size:info.size}:null;
}

async function mediaResource(adapter,target) {
    return await mediaFileInfo(adapter,target)?adapter.getResourcePath(target.path):null;
}

function targetFromElement(el,sourcePath) {
    // Obsidian has used different unresolved-embed attributes between
    // releases and between reading and editing. Only accept our exact
    // digest-named paths, including the native missing-file placeholder.
    for(const name of ["src","data-src","data-href","alt"]){
        const target=hiddenMediaTarget(el.getAttribute(name),sourcePath);
        if(target)return target;
    }
    const message=(el.textContent||"").trim();
    const missing=message.match(/^[“"‘']([^”"’'\r\n]+)[”"’']\s+could not be found\.?$/i);
    if(missing)return hiddenMediaTarget(missing[1],sourcePath);
    // A recycled widget must not reuse a stale target after Obsidian
    // supplies a different native src. Only reuse our own target while
    // our corresponding media element is still attached.
    if(["src","data-src","data-href","alt"].some(name=>el.getAttribute(name)))return null;
    const own=el.getAttribute("data-docsrc-target");
    const target=hiddenMediaTarget(own,sourcePath);
    return target&&el.querySelector?.("[data-docsrc-media]")?.getAttribute("data-docsrc-media")===target.path?target:null;
}

function sourceForElement(el,defaultPath) {
    // A note transcluded into another note has its own source path.
    for(let parent=el;parent;parent=parent.parentElement){
        if(sectionSources.has(parent))return sectionSources.get(parent);
    }
    return defaultPath;
}

async function renderImageFallback(media,adapter,target,attempt,alive) {
    if(target.kind!=="img"||attempt.fallback)return;
    attempt.fallback=true;
    let objectUrl=null;
    try{
        const info=await mediaFileInfo(adapter,target);
        if(!info||info.size<=0||info.size>MEDIA_FALLBACK_LIMIT)return;
        const bytes=await adapter.readBinary(target.path);
        if(bytes.byteLength!==info.size||bytes.byteLength>MEDIA_FALLBACK_LIMIT||!alive())return;
        const win=media.ownerDocument.defaultView;
        const mime=IMAGE_MIME[target.path.split(".").pop()];
        if(!mime)return;
        objectUrl=win.URL.createObjectURL(new win.Blob([bytes],{type:mime}));
        if(!alive())return;
        const mountedUrl=objectUrl;
        attempt.dispose=()=>win.URL.revokeObjectURL(mountedUrl);
        // The fallback is in memory only. No extra file in the vault.
        media.setAttribute("src",objectUrl);
        objectUrl=null;
    }catch(_){
        // Leave a failed resource visibly failed, rather than writing a
        // duplicate file or silently replacing it with unrelated media.
    }finally{
        if(objectUrl)media.ownerDocument.defaultView.URL.revokeObjectURL(objectUrl);
    }
}

async function renderHiddenMedia(el,sourcePath,adapter,attempts,alive=()=>true) {
    const target=targetFromElement(el,sourcePath);
    if(!target)return;
    // Use the deepest actual embed, not a containing block/quote widget.
    if(Array.from(el.querySelectorAll?.(MEDIA_EMBED_SELECTOR)||[]).some(
            child=>targetFromElement(child,sourceForElement(child,sourcePath))?.path===target.path))return;
    const current=el.querySelector("[data-docsrc-media]");
    if(current?.getAttribute("data-docsrc-media")===target.path)return;
    const prior=attempts.get(el);
    if(prior?.path===target.path&&(prior.pending||prior.failed))return;
    prior?.dispose?.();
    const attempt={path:target.path,pending:true,failed:false};
    attempts.set(el,attempt);
    const stillCurrent=()=>alive()&&attempts.get(el)===attempt&&
        targetFromElement(el,sourcePath)?.path===target.path;
    try{
        const url=await mediaResource(adapter,target);
        if(!url){attempt.failed=true;return;}
        // Markdown post-processors may run before their DOM is mounted.
        // Render into the owned section even if it is still detached.
        if(!stillCurrent()||el.querySelector("[data-docsrc-media]")?.getAttribute("data-docsrc-media")===target.path)return;
        const media=el.ownerDocument.createElement(target.kind);
        media.setAttribute("data-docsrc-media",target.path);
        media.style.maxWidth="100%";
        media.style.display="block";
        if(target.kind==="img"){
            media.alt=target.path.split("/").pop();
            media.addEventListener?.("error",()=>void renderImageFallback(media,adapter,target,attempt,
                ()=>stillCurrent()&&el.contains(media)),{once:true});
        }else{
            media.controls=true;
            media.preload="metadata";
        }
        // Retain the original target if the native unresolved placeholder
        // had only error text and no src attribute. Set src after mounting.
        el.setAttribute?.("data-docsrc-target",target.path);
        el.replaceChildren(media);
        el.classList?.remove("embed-error","is-unresolved");
        el.classList?.add("is-loaded","docsrc-hidden-media",target.kind==="img"?"image-embed":"media-embed");
        media.setAttribute("src",url);
    }catch(_){
        attempt.failed=true;
    }finally{attempt.pending=false;}
}

// A MarkdownRenderChild owns Reading view; a real CodeMirror ViewPlugin
// owns Live Preview. Observe the actual editor root rather than guessing
// its CSS ancestry or looking only at the currently active leaf.
function observeHiddenMedia(container,getSourcePath,adapter) {
    let active=true;
    const attempts=new Map();
    const scan=()=>{
        if(!active)return;
        const defaultPath=getSourcePath();
        for(const [el,attempt] of attempts){
            if(!defaultPath||!(el===container||container.contains(el))||
               targetFromElement(el,sourceForElement(el,defaultPath))?.path!==attempt.path){
                attempt.dispose?.();
                attempts.delete(el);
            }
        }
        if(!defaultPath)return;
        const targets=Array.from(container.querySelectorAll(MEDIA_EMBED_SELECTOR));
        if(container.matches?.(MEDIA_EMBED_SELECTOR))targets.unshift(container);
        for(const el of targets){
            const path=sourceForElement(el,defaultPath);
            void renderHiddenMedia(el,path,adapter,attempts,
                ()=>active&&!!getSourcePath()&&(el===container||container.contains(el))&&
                    sourceForElement(el,getSourcePath())===path);
        }
    };
    const Observer=container.ownerDocument.defaultView.MutationObserver;
    const observer=new Observer(scan);
    observer.observe(container,{subtree:true,childList:true,characterData:true,attributes:true,
        attributeFilter:["src","data-src","data-href","alt","class"]});
    scan();
    const stop=()=>{
        active=false;observer.disconnect();
        for(const attempt of attempts.values())attempt.dispose?.();
        attempts.clear();
    };
    stop.scan=scan;
    return stop;
}

class HiddenMediaSection extends MarkdownRenderChild {
    constructor(el,sourcePath,adapter){
        super(el);this.sourcePath=sourcePath;this.adapter=adapter;
    }
    onload(){
        sectionSources.set(this.containerEl,this.sourcePath);
        this.stop=observeHiddenMedia(this.containerEl,()=>this.sourcePath,this.adapter);
    }
    onunload(){
        this.stop?.();
        sectionSources.delete(this.containerEl);
    }
}

function liveMediaExtension(adapter){
    const {ViewPlugin}=require("@codemirror/view");
    return ViewPlugin.fromClass(class {
        constructor(view){
            this.view=view;
            this.stop=observeHiddenMedia(view.dom,()=>{
                const state=this.view.state;
                return state.field(editorLivePreviewField,false)?
                    state.field(editorInfoField,false)?.file?.path:null;
            },adapter);
        }
        update(update){this.view=update.view;this.stop.scan();}
        destroy(){this.stop();}
    });
}

function withFetchNotice(message,task){
    const notice=new Notice(message,0);
    return (async()=>{try{return await task(notice);}finally{notice.hide();}})();
}

class InputModal extends Modal {
    constructor(app,title,label,callback,password=false) {
        super(app);this.title=title;this.label=label;this.callback=callback;this.password=password;
    }
    onOpen() {
        const el=this.contentEl;el.createEl("h2",{text:this.title});
        const input=el.createEl("input",{type:this.password?"password":"text",placeholder:this.label});
        input.style.width="100%";
        if(!this.password)el.createEl("button",{text:"Paste from clipboard"}).onclick=async()=>{
            try{input.value=await navigator.clipboard.readText();}catch(_){new Notice("Clipboard access unavailable; paste manually.");}
        };
        const button=el.createEl("button",{text:"Continue",cls:"mod-cta"});
        const submit=()=>{const value=input.value.trim();this.close();this.callback(value);};
        button.onclick=submit;input.addEventListener("keydown",e=>{if(e.key==="Enter")submit();});
        input.focus();
    }
    onClose(){this.contentEl.empty();}
}
class ConfirmDiscard extends Modal {
    constructor(app,id,callback){super(app);this.id=id;this.callback=callback;}
    onOpen(){
        this.contentEl.createEl("h2",{text:"Discard local pending receipt?"});
        this.contentEl.createEl("p",{text:"This does not undo a save or stage that may already have committed. Request: "+this.id});
        this.contentEl.createEl("button",{text:"Discard local copy",cls:"mod-warning"}).onclick=()=>{this.close();this.callback();};
    }
    onClose(){this.contentEl.empty();}
}

class DocsrcTwitterEmbed extends Plugin {
    async onload(){
        const previous=await this.loadData();
        let prefs=previous?.settings||{};
        if (!previous) {
            try {
                const old=JSON.parse(await this.app.vault.adapter.read((this.app.vault.configDir||".obsidian")+"/plugins/x-twitter-post-embed/data.json"));
                prefs=Object.fromEntries(LEGACY_KEYS.filter(k=>k in old).map(k=>[k,old[k]]));
            } catch (_) {}
        }
        this.settings={...DEFAULTS,...prefs};
        delete this.settings.includeTweetDate;
        if (!previous && !Platform.isDesktopApp) this.settings.mode="server";
        this.pending=previous?.pending||null;
        this.token="";
        this.queue=Promise.resolve();
        await this.persist();
        this.addRibbonIcon("twitter","Save X post to Docsrc",()=>this.ask("save"));
        this.addCommand({id:"save-x-post",name:"Save X post",callback:()=>this.ask("save")});
        this.addCommand({id:"stage-x-post",name:"Stage X post for review",callback:()=>this.ask("stage")});
        this.addCommand({id:"parse-unparsed-links",name:"Parse unparsed tweet links in current note",
            editorCallback:(editor,view)=>this.run(()=>this.parse(editor,view.file))});
        this.addCommand({id:"retry-pending",name:"Retry pending Docsrc capture",callback:()=>this.run(()=>this.retry())});
        this.addCommand({id:"discard-pending",name:"Discard pending local capture",callback:()=>{
            if (!this.pending) return new Notice("No pending capture.");
            new ConfirmDiscard(this.app,this.pending.id,()=>this.run(async()=>{this.pending=null;await this.persist();})).open();
        }});
        this.addCommand({id:"set-session-token",name:"Enter capture token for this session",callback:()=>this.askToken()});
        this.addSettingTab(new DocsrcSettings(this.app,this));
        const adapter=this.app.vault.adapter;
        this.registerMarkdownPostProcessor((el,ctx)=>{
            ctx.addChild(new HiddenMediaSection(el,ctx.sourcePath,adapter));
        });
        this.registerEditorExtension(liveMediaExtension(adapter));
        this.registerEvent(this.app.workspace.on("editor-paste",(evt,editor,view)=>{
            if(evt.defaultPrevented||!this.settings.autoPasteEmbed||protectedNote(editor,view.file))return;
            const text=evt.clipboardData?.getData("text/plain")||"";
            const found=spans(text);
            if(!found.length)return;
            evt.preventDefault();
            const start=editor.getCursor("from");
            editor.replaceSelection(text);
            const end=editor.getCursor("to");
            const file=view.file, filePath=file?.path;
            this.run(async()=>{
                const replacement=await this.render(text,found,filePath);
                if(view.file?.path!==filePath||editor.getRange(start,end)!==text){
                    new Notice("Note changed during retrieval; original paste left untouched.");return;
                }
                editor.replaceRange(replacement,start,end);
            });
        }));
        if (this.pending) new Notice("Docsrc has an unresolved capture. Use Retry pending Docsrc capture.",10000);
    }
    async persist(){await this.saveData({settings:this.settings,pending:this.pending});}
    run(task){
        const next=this.queue.then(task);
        this.queue=next.catch(err=>{new Notice("Docsrc: "+String(err?.message||err).slice(0,280),10000);});
        return this.queue;
    }
    ask(action){
        new InputModal(this.app,action==="save"?"Save X post":"Stage X post","https://x.com/…/status/…",
            raw=>this.run(()=>withFetchNotice("Fetching tweet…",async()=>
                this.notifyReceipt(await this.capture(canonical(raw),action,null))))).open();
    }
    askToken(){
        new InputModal(this.app,"Session capture token","Leave blank for trusted access",value=>{
            this.token=value;new Notice("Token set for this session only.");
        },true).open();
    }
    async parse(editor,file){
        if(protectedNote(editor,file))throw new Error("Docsrc-managed notes are read-only; use an annotation note.");
        const original=editor.getValue(),path=file?.path,found=spans(original,true);
        if(!found.length){new Notice("No bare X/Twitter status links found.");return;}
        const updated=await this.render(original,found,path);
        if(editor.getValue()!==original||file?.path!==path){new Notice("Note changed; no text replaced.");return;}
        editor.setValue(updated);
    }
    async render(text,found,note){
        const urls=[...new Set(found.map(m=>m.url))];
        if(!urls.length)return text;
        return withFetchNotice(urls.length===1?"Fetching tweet…":`Fetching tweets… 0/${urls.length}`,async notice=>{
        const values=new Map();
        let completed=0;
        // Serialized to match the backend's single writer and avoid provider bursts.
        for(const url of urls){
            try {
                let value;
                if(this.settings.saveOnPaste && this.settings.mode==="local")
                    value=await this.capture(url,"save",note||null);
                else {
                    value=await this.preview(url);
                    if(this.settings.saveOnPaste) {
                        try{await this.capture(url,"save",null);}
                        catch(err){new Notice("Preview ready; save unresolved. Use Retry pending capture.",10000);}
                    }
                }
                values.set(url,formatEmbed(value,this.settings));
            } catch(err) {
                new Notice("Tweet left as a link: "+String(err?.message||err).slice(0,180),7000);
            }finally{
                completed++;
                if(urls.length>1)notice.setMessage(`Fetching tweets… ${completed}/${urls.length}`);
            }
        }
        return replaceSpans(text,found,values);
        });
    }
    localSettings(){
        if(!Platform.isDesktopApp||!(this.app.vault.adapter instanceof FileSystemAdapter))
            throw new Error("Local CLI is desktop-only. Select Server mode for mobile.");
        if(this.settings.collection&&!COLLECTION.test(this.settings.collection))throw new Error("Invalid collection ID.");
        return {mode:"local",cli:this.settings.cli,installation:this.settings.installation,
            collection:this.settings.collection,vault:this.app.vault.adapter.getBasePath()};
    }
    async cli(config,args){
        const path=require("path"),os=require("os"),{execFile}=require("child_process");
        let executable=config.cli==="doc"?"doc":config.cli.replace(/^~(?=\/)/,os.homedir());
        if(executable!=="doc"&&!path.isAbsolute(executable))throw new Error("Choose doc on PATH or an absolute executable.");
        const base=[];
        if(config.installation)base.push("--installation",config.installation.replace(/^~(?=\/)/,os.homedir()));
        if(config.collection){
            if(!COLLECTION.test(config.collection))throw new Error("Invalid collection ID.");
            base.push("--collection",config.collection);
        }
        const env={...process.env,PATH:[path.join(os.homedir(),".local/bin"),"/opt/homebrew/bin","/usr/local/bin",process.env.PATH||"/usr/bin:/bin"].join(path.delimiter)};
        return await new Promise((resolve,reject)=>{
            execFile(executable,[...base,...args],{cwd:config.vault,env,timeout:600000,maxBuffer:16*1024*1024},
                (err,stdout,stderr)=>{
                    if(err)return reject(new Error((stderr||err.message).slice(0,280)));
                    try{resolve(JSON.parse(stdout));}catch(_){reject(new Error("Invalid Docsrc CLI response."));}
                });
        });
    }
    async remoteRequest(config,endpoint,body,binding=null,allow404=false){
        const base=origin(config.origin,config.allowLan);
        const discovery=!config.collection&&endpoint==="/capabilities"&&body===undefined&&!binding;
        if(!discovery&&!COLLECTION.test(config.collection))throw new Error("Set an explicit collection.");
        const headers={"X-Docsrc-Client":"1"};
        if(this.token)headers.Authorization="Bearer "+this.token;
        if(binding){
            headers["X-Docsrc-Installation"]=binding.installation;
            headers["X-Docsrc-Principal"]=binding.principal;
        }
        let response;
        try{
            const prefix=discovery?"/api/v2":"/api/v2/collections/"+config.collection;
            response=await requestUrl({url:base+prefix+endpoint,
                method:body===undefined?"GET":"POST",headers,contentType:body===undefined?undefined:"application/json",
                body,throw:false});
        }catch(_){throw new Error("Server response unavailable; any submitted capture remains pending.");}
        if(allow404 && response.status===404)return null;
        if(response.status<200||response.status>=300)throw new Error("Docsrc server returned HTTP "+response.status+".");
        return response.json;
    }
    async remoteConfig(){
        const config={mode:"server",origin:origin(this.settings.origin,this.settings.allowLan),
            allowLan:this.settings.allowLan,collection:this.settings.collection};
        const caps=await this.remoteRequest(config,"/capabilities");
        if(caps.schema!=="CaptureCapabilities/v2"||caps.capture_only!==true||
            !Array.isArray(caps.destinations)||!HEX.test(caps.installation_id)||
            typeof caps.principal_id!=="string"||!caps.tweet_preview)
            throw new Error("Connect to an authorized, current Docsrc capture service.");
        if(!config.collection&&caps.destinations.length===1)config.collection=caps.destinations[0];
        if(!config.collection)throw new Error("Choose a collection ID in the Docsrc plugin settings.");
        if(typeof config.collection!=="string"||!COLLECTION.test(config.collection)||!caps.destinations.includes(config.collection))
            throw new Error("Choose an authorized Docsrc collection ID.");
        const binding={installation:caps.installation_id,principal:caps.principal_id};
        const old=this.settings.remoteBinding;
        if(old&&(old.origin!==config.origin||old.collection!==config.collection||
                 old.installation!==binding.installation||old.principal!==binding.principal))
            throw new Error("Server identity changed; explicitly reconnect in plugin settings.");
        if(!old){this.settings.remoteBinding={...binding,origin:config.origin,collection:config.collection};await this.persist();}
        return {...config,binding};
    }
    async preview(url){
        const media=this.settings.mediaMode;
        if(this.settings.mode==="local"){
            const cfg=this.localSettings();
            return validEmbed(await this.cli(cfg,["tweet-embed",url,"--media",media]),url);
        }
        const cfg=await this.remoteConfig();
        return validEmbed(await this.remoteRequest(cfg,"/tweet-preview",JSON.stringify({locator:url,media}),cfg.binding),url);
    }
    async capture(url,action,note){
        if(this.pending)throw new Error("Resolve the pending capture before starting another.");
        const media=this.settings.mediaMode;
        if(!["save","stage"].includes(action)||!["none","images","all"].includes(media))
            throw new Error("Invalid capture policy.");
        const id=requestId();
        let cfg;
        if(this.settings.mode==="local"){
            cfg=this.localSettings();
            const info=await this.cli(cfg,["status"]);
            if(!HEX.test(info.installation_id)||typeof info.collection!=="string"||!COLLECTION.test(info.collection)||
               (cfg.collection&&info.collection!==cfg.collection))
                throw new Error("Unexpected Docsrc installation identity.");
            cfg={...cfg,collection:info.collection,expected:info.installation_id};
        }else cfg=await this.remoteConfig();
        const wire=cfg.mode==="server"?JSON.stringify({schema_version:2,capture_id:id,
            source_channel:"obsidian",requested_destination:cfg.collection,sensitivity:"public",
            items:[{item_id:"1",locator:url,profile_hint:"tweet",capture_intent:"url_only",
                acquisition_policy:"server_if_allowed",metadata:{status_id:statusId(url),tweet_media:media},
                handling_intent:action==="save"?"retain":"stage"}]}):null;
        this.pending={id,url,action,media,note,config:cfg,wire};
        await this.persist();
        return this.submitPending();
    }
    async submitPending(){
        const p=this.pending;
        if(!p||!UUID.test(p.id)||canonical(p.url)!==p.url||!["save","stage"].includes(p.action)||
            !["none","images","all"].includes(p.media)||!COLLECTION.test(p.config?.collection))
            throw new Error("Invalid pending capture; inspect/discard it explicitly.");
        let value;
        if(p.config.mode==="local"){
            if(!Platform.isDesktopApp||!(this.app.vault.adapter instanceof FileSystemAdapter)||
                p.config.vault!==this.app.vault.adapter.getBasePath()||!HEX.test(p.config.expected))
                throw new Error("Pending capture belongs to another local vault or installation.");
            const args=["tweet-embed",p.url,"--action",p.action,"--request-id",p.id,
                "--expect-installation",p.config.expected,"--media",p.media,"--vault",p.config.vault];
            if(p.note)args.push("--note",p.note);
            value=validEmbed(await this.cli(p.config,args),p.url);
            if(!["saved","duplicate","staged","filtered","promoted","discarded","promoting","discarding"].includes(value.status)||value.receipt?.request_id!==p.id)
                throw new Error("No verified local receipt; capture remains pending.");
        }else if(p.config.mode==="server"){
            const cfg=p.config,binding=cfg.binding;
            const wire=JSON.parse(p.wire);
            if(wire.capture_id!==p.id||wire.requested_destination!==cfg.collection||wire.items?.[0]?.locator!==p.url||
                wire.items[0].handling_intent!==(p.action==="save"?"retain":"stage")||!HEX.test(binding?.installation))
                throw new Error("Invalid pending server envelope.");
            const caps=await this.remoteRequest(cfg,"/capabilities",undefined,binding);
            if(caps.installation_id!==binding.installation||caps.principal_id!==binding.principal)
                throw new Error("Server or principal changed; reconnect to the original destination.");
            let result=await this.remoteRequest(cfg,"/captures/by-request/"+p.id,undefined,binding,true);
            const settled=r=>r&&r.items?.length===1&&
                (r.items[0].processing_state==="registered"&&r.items[0].native_commit_verified===true||
                 r.items[0].processing_state==="needs_review"&&r.items[0].reference_state==="staged"&&r.items[0].payload_available===true);
            if(!settled(result))result=await this.remoteRequest(cfg,"/captures",p.wire,binding);
            if(result?.schema!=="CaptureStatus/v2"||result.capture_id!==p.id||result.destination!==cfg.collection||!settled(result))
                throw new Error("Server did not confirm a retained or staged capture; inspect and retry.");
            value={status:result.items[0].reference_state==="staged"?"staged":result.items[0].already_saved?"duplicate":"saved",
                status_id:statusId(p.url),receipt:result};
        }else throw new Error("Unknown pending transport.");
        this.pending=null;
        try{await this.persist();}catch(err){this.pending=p;throw err;}
        return value;
    }
    async retry(){
        if(!this.pending){new Notice("No pending capture.");return;}
        await withFetchNotice("Retrying tweet capture…",async()=>this.notifyReceipt(await this.submitPending()));
    }
    async notifyReceipt(value){
        const labels={staged:"Tweet staged for review.",duplicate:"Tweet already archived.",saved:"Tweet archived in Docsrc.",
            filtered:"Tweet is in the filtered review queue.",promoted:"Tweet was already promoted.",
            discarded:"Previous staged capture was discarded.",promoting:"Tweet promotion is pending.",discarding:"Tweet discard is pending."};
        new Notice(labels[value.status]||"Docsrc capture reconciled.");
        if(!safeRelative(value.vault_path))return;
        const file=this.app.vault.getAbstractFileByPath(value.vault_path);
        if(this.settings.copyPathToClipboard){
            try{await navigator.clipboard.writeText("[["+value.vault_path+"]]");}catch(_){}
        }
        if(this.settings.openAfterSave){
            if(file instanceof TFile)await this.app.workspace.getLeaf(false).openFile(file);
            else new Notice("Saved note not yet indexed by Obsidian; use the copied path.");
        }
    }
    async update(key,value){
        if(this.pending && ["mode","cli","installation","collection","origin","allowLan"].includes(key))
            throw new Error("Resolve the pending capture before changing its destination.");
        this.settings[key]=value;
        if(["origin","collection","allowLan"].includes(key))this.settings.remoteBinding=null;
        await this.persist();
    }
}

class DocsrcSettings extends PluginSettingTab {
    constructor(app,plugin){super(app,plugin);this.plugin=plugin;}
    display(){
        const el=this.containerEl,p=this.plugin;el.empty();
        const set=(key,value)=>p.run(()=>p.update(key,value));
        el.createEl("h2",{text:"Docsrc Twitter Embed"});
        new Setting(el).setName("Backend").setDesc("Local CLI (desktop) or Docsrc capture service (desktop/mobile).")
            .addDropdown(d=>d.addOption("local","Local CLI").addOption("server","Server").setValue(p.settings.mode)
                .onChange(v=>{set("mode",v).then(()=>this.display());}));
        for(const [key,label,desc] of [
            ["cli","CLI executable","doc on PATH, or an absolute path to the installed CLI."],
            ["installation","Installation directory","Blank uses the CLI default."],
            ["collection","Collection","Collection ID from Docsrc. Leave blank if there is only one available collection."],
            ["origin","Service origin","For server mode. Exact HTTP(S) origin."],
        ])new Setting(el).setName(label).setDesc(desc).addText(t=>t.setValue(p.settings[key]).onChange(v=>set(key,v.trim())));
        new Setting(el).setName("Trust unencrypted private LAN").setDesc("HTTP exposes content and credentials to the network.")
            .addToggle(t=>t.setValue(p.settings.allowLan).onChange(v=>set("allowLan",v)));
        new Setting(el).setName("Server connection").setDesc("Capture token is session-only. Reconnect explicitly after a server/principal change.")
            .addButton(b=>b.setButtonText("Token").onClick(()=>p.askToken()))
            .addButton(b=>b.setButtonText("Reconnect").onClick(()=>p.run(async()=>{
                if(p.pending)throw new Error("Resolve pending capture first.");
                p.settings.remoteBinding=null;await p.persist();await p.remoteConfig();new Notice("Docsrc service verified.");
            })));
        for(const [key,label] of [["autoPasteEmbed","Auto-embed pasted tweet URLs"],["saveOnPaste","Also archive on paste"],
            ["metadataAtTop","Metadata above body"],
            ["copyPathToClipboard","Copy saved note link (local vault only)"],["openAfterSave","Open saved note (local vault only)"]])
            new Setting(el).setName(label).addToggle(t=>t.setValue(!!p.settings[key]).onChange(v=>set(key,v)));
        for(const [key,label,options] of [["pasteFormat","Paste format",["blockquote","callout","plain"]],
            ["mediaMode","Media archive policy",["none","images","all"]],
            ["separatorPosition","Separators",["none","above","below","both"]]])
            new Setting(el).setName(label).addDropdown(d=>{for(const x of options)d.addOption(x,x);d.setValue(p.settings[key]).onChange(v=>set(key,v));});
        new Setting(el).setName("Pending capture").setDesc(p.pending?p.pending.id:"None")
            .addButton(b=>b.setButtonText("Retry").onClick(()=>p.run(()=>p.retry())));
        el.createEl("p",{text:"Author/year pages, stored media, deduplication and indexing are managed by Docsrc. The plugin never edits canonical notes."});
    }
}
module.exports=DocsrcTwitterEmbed;
