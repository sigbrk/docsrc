"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const path=require("node:path");
const {webcrypto}=require("node:crypto");
const source=fs.readFileSync(path.join(__dirname,"docsrc-twitter-embed","main.js"),"utf8");
const notices=[];
const obsidian={Plugin:class{},PluginSettingTab:class{},Modal:class{},Notice:class{
    constructor(message,duration){this.message=message;this.duration=duration;this.hidden=false;notices.push(this);}
    hide(){this.hidden=true;}
    setMessage(message){this.message=message;}
},MarkdownView:class{},
    FileSystemAdapter:class{},TFile:class{},MarkdownRenderChild:class{},Platform:{isDesktopApp:true}};
const context=vm.createContext({require:id=>id==="obsidian"?obsidian:require(id),module:{exports:{}},console,
    URL,crypto:webcrypto,navigator:{clipboard:{}},process});
vm.runInContext(source,context,{filename:"main.js"});
const f=vm.runInContext("({canonical,origin,spans,replaceSpans,formatEmbed,protectedNote,requestId,hiddenMediaTarget,mediaResource,renderHiddenMedia,targetFromElement,renderImageFallback,withFetchNotice})",context);
const Plugin=context.module.exports;
const serial=x=>JSON.parse(JSON.stringify(x));
const id="1".repeat(32);
const collectionId="27d65ca3-d2aa-4f9a-a1ca-d257c41fd438";
const url="https://x.com/i/status/123";

test("URL normalization, valid host, bare-link selection and note protection",()=>{
    assert.equal(f.canonical("https://twitter.com/alice/status/123?s=21"),url);
    assert.throws(()=>f.canonical("https://x.com.evil.test/alice/status/123"));
    assert.throws(()=>f.canonical("https://x.com/alice"));
    const text="https://x.com/alice/status/123\n[existing](https://x.com/alice/status/123)\n"+
        "\x60\x60\x60\nhttps://x.com/alice/status/456\n\x60\x60\x60\n";
    const found=f.spans(text,true);
    assert.equal(found.length,1);
    const updated=f.replaceSpans(text,found,new Map([[url,"EMBED"]]));
    assert.match(updated,/EMBED/);
    assert.match(updated,/\[existing\]\(https:\/\/x.com\/alice\/status\/123\)/);
    assert.equal(f.protectedNote({getValue:()=>"---\ndocsrc_source_id: abc\n---\ntext"},null),true);
    assert.throws(()=>f.origin("http://example.com",true));
    assert.throws(()=>f.origin("http://192.168.1.10:8765",false));
    assert.equal(f.origin("http://192.168.1.10:8765",true),"http://192.168.1.10:8765");
    assert.equal(f.protectedNote({getValue:()=>"Legacy note"}, {path:"reference/tweets/posts/Old.md"}),true);
    assert.equal(f.protectedNote({getValue:()=>"Personal note"}, {path:"Personal Folder/Note.md"}),false);
    assert.match(f.requestId(),/^[0-9a-f-]{36}$/);
});
test("inline formatting preserves body and exact note link",()=>{
    const value={status_id:"123",metadata:{authors:["Alice"],source_url:url,published_at:"2024-01-01"},
        markdown:"Full thread\n\n[View source](https://x.com/i/status/123)",vault_path:"Docsrc/reference/tweet_status/abc/document.md"};
    const text=f.formatEmbed(value,{pasteFormat:"callout",includeTweetDate:false,metadataAtTop:false,separatorPosition:"none"});
    assert.match(text,/> \[!quote\] Alice/);assert.match(text,/Full thread/);assert.match(text,/2024-01-01/);
    assert.match(text,/\[\[Docsrc\/reference\/tweet_status\/abc\/document.md\|Archived tweet\]\]/);
    assert.match(text,/\[Source\]\(https:\/\/x.com\/i\/status\/123\)/);
    const unknown=f.formatEmbed({...value,metadata:{source_url:url}},
        {pasteFormat:"plain",metadataAtTop:true,includeTweetDate:false});
    assert.match(unknown,/Unknown author — Date unknown/);
});
test("hidden media paths resolve relative to each note, only within the content-addressed store",()=>{
    const digest="a".repeat(64),asset=".docsrc/assets/reference/"+digest+".jpg";
    for(const [target,note] of [["./"+asset,"Note.md"],["../"+asset,"Folder/Note.md"],
        ["../../../"+asset,"reference/tweet_status/abc/document.md"],
        [asset,"Folder/Note.md"]]){
        assert.deepEqual(serial(f.hiddenMediaTarget(target,note)),{path:asset,kind:"img"});
    }
    assert.deepEqual(serial(f.hiddenMediaTarget("../../Docsrc/"+asset,"Folder/Sub/Note.md")),
        {path:"Docsrc/"+asset,kind:"img"});
    for(const path of ["../"+asset,"/vault/"+asset,"https://example.org/"+asset,
        "./.docsrc/checkpoints/registry.sqlite3","./.docsrc/assets/reference/private.json",
        "./.docsrc/assets/reference/"+digest+".svg",
        "./.docsrc/assets/reference/%2e%2e/"+digest+".jpg",
        "./.docsrc/assets/reference/"+digest+".jpg#x","./.obsidian/"+asset]){
        assert.equal(f.hiddenMediaTarget(path,"Note.md"),null,path);
    }
});
test("adapter renders existing hidden media without writing; missing and unsafe files remain missing",async()=>{
    const os=require("node:os");
    const root=fs.mkdtempSync(path.join(os.tmpdir(),"docsrc-media-"));
    try{
        const digest="a".repeat(64),asset=".docsrc/assets/reference/"+digest+".jpg";
        const full=path.join(root,asset);
        fs.mkdirSync(path.dirname(full),{recursive:true});
        fs.writeFileSync(full,"fixture");
        const adapter=new obsidian.FileSystemAdapter();
        adapter.getBasePath=()=>root;
        adapter.getResourcePath=p=>"app://local/"+p;
        const target=f.hiddenMediaTarget("./"+asset,"Note.md");
        assert.equal(await f.mediaResource(adapter,target),"app://local/"+asset);
        let child=null;
        const attrs={src:"./"+asset};
        const el={isConnected:false,getAttribute:k=>attrs[k]??null,textContent:"",
            setAttribute:(k,v)=>attrs[k]=v,
            querySelector:()=>child,querySelectorAll:()=>[],replaceChildren:c=>{child=c;},
            ownerDocument:{createElement:kind=>({kind,style:{},attrs:{},
                setAttribute(k,v){this.attrs[k]=v;},getAttribute(k){return this.attrs[k];}})}};
        await f.renderHiddenMedia(el,"Note.md",adapter,new WeakMap());
        assert.equal(child.kind,"img");
        assert.equal(child.attrs.src,"app://local/"+asset);
        assert.equal(fs.readFileSync(full,"utf8"),"fixture");
        // Obsidian may omit src and expose only the unresolved placeholder.
        assert.deepEqual(serial(f.targetFromElement({getAttribute:()=>null,
            textContent:'“./'+asset+'” could not be found.'},"Note.md")),serial(target));
        assert.deepEqual(serial(f.targetFromElement({getAttribute:k=>k==="data-href"?"../"+asset:null},
            "Folder/Note.md")),serial(target));
        delete attrs.src;
        delete attrs["data-docsrc-target"];
        el.textContent='“./'+asset+'” could not be found.';
        child=null;
        await f.renderHiddenMedia(el,"Note.md",adapter,new Map());
        assert.equal(child.kind,"img");
        assert.equal(attrs["data-docsrc-target"],asset);
        let revoked=null;
        const win={URL:{createObjectURL:()=>"blob:fixture",revokeObjectURL:url=>{revoked=url;}},Blob};
        child.ownerDocument={defaultView:win};
        adapter.readBinary=async()=>new Uint8Array(fs.readFileSync(full)).buffer;
        const attempt={};
        await f.renderImageFallback(child,adapter,target,attempt,()=>true);
        assert.equal(child.attrs.src,"blob:fixture");
        attempt.dispose();
        assert.equal(revoked,"blob:fixture");
        fs.unlinkSync(full);child=null;
        await f.renderHiddenMedia(el,"Note.md",adapter,new WeakMap());
        assert.equal(child,null);
        const outside=path.join(root,"other");
        fs.writeFileSync(outside,"private");
        fs.symlinkSync(outside,full);
        assert.equal(await f.mediaResource(adapter,target),null);
    }finally{fs.rmSync(root,{recursive:true,force:true});}
});
test("persistent loading notice dismisses on success and failure",async()=>{
    await f.withFetchNotice("Fetching tweet…",async n=>{
        assert.equal(n.duration,0);assert.equal(n.hidden,false);
    });
    assert.equal(notices.at(-1).hidden,true);
    await assert.rejects(f.withFetchNotice("Fetching tweet…",async()=>{throw Error("lost reply");}));
    assert.equal(notices.at(-1).hidden,true);
    const p=new Plugin();
    p.settings={mode:"local",saveOnPaste:false,pasteFormat:"plain"};
    p.preview=async()=>({status_id:"123",metadata:{authors:["Alice"],published_at:"2024-01-01",source_url:url},markdown:"body"});
    const output=await p.render(url,[{start:0,end:url.length,url}],"Note.md");
    assert.match(output,/body/);
    assert.equal(notices.at(-1).hidden,true);
});
test("local capture persists before submission and retries exact request",async()=>{
    const p=new Plugin();
    p.app={vault:{adapter:new obsidian.FileSystemAdapter()}};
    p.app.vault.adapter.getBasePath=()=>"/vault";
    p.settings={mode:"local",cli:"doc",installation:"",collection:"",mediaMode:"all"};
    p.pending=null;
    let persisted=[],attempts=[];
    p.persist=async()=>persisted.push(serial(p.pending));
    p.cli=async(cfg,args)=>{
        if(args[0]==="status"){
            assert.equal(cfg.collection,"");
            return {installation_id:id,collection:collectionId};
        }
        assert.equal(cfg.collection,collectionId);
        attempts.push(serial(args));
        assert.ok(persisted[0].id);
        if(attempts.length===1)throw Error("lost reply");
        return {schema:"DocsrcTweetEmbed/v1",status:"duplicate",status_id:"123",receipt:{request_id:p.pending.id}};
    };
    await assert.rejects(p.capture(url,"save","notes/entry.md"));
    assert.ok(p.pending);
    assert.equal(p.pending.config.expected,id);
    await assert.rejects(p.capture(url,"save",null));
    const result=await p.submitPending();
    assert.equal(result.status,"duplicate");
    assert.deepEqual(attempts[0],attempts[1]);
    assert.equal(p.pending,null);
});
test("server capture binds receipt and does not serialize session credential",async()=>{
    const p=new Plugin();
    p.settings={mode:"server",origin:"http://127.0.0.1:8765",allowLan:false,collection:"",mediaMode:"images",remoteBinding:null};
    p.token="session-secret";p.pending=null;
    const saved=[],posts=[];
    p.persist=async()=>saved.push(JSON.stringify({settings:p.settings,pending:p.pending}));
    const caps={schema:"CaptureCapabilities/v2",capture_only:true,destinations:[collectionId],
        installation_id:id,principal_id:"capture-fixture",tweet_preview:true};
    p.remoteRequest=async(cfg,endpoint,body,binding,allow404)=>{
        if(endpoint==="/capabilities"){
            assert.equal(cfg.collection,binding?collectionId:"");
            return caps;
        }
        if(endpoint.startsWith("/captures/by-request/"))return null;
        assert.equal(binding.installation,id);
        assert.equal(binding.principal,"capture-fixture");
        posts.push(body);
        if(posts.length===1)throw Error("lost response");
        return {schema:"CaptureStatus/v2",capture_id:p.pending.id,destination:collectionId,
            items:[{processing_state:"registered",native_commit_verified:true,reference_state:"saved"}]};
    };
    await assert.rejects(p.capture(url,"save",null));
    assert.ok(p.pending);
    assert.ok(saved.every(x=>!x.includes("session-secret")));
    assert.equal(JSON.parse(p.pending.wire).requested_destination,collectionId);
    assert.equal(JSON.parse(p.pending.wire).items[0].metadata.tweet_media,"images");
    await p.submitPending();
    assert.equal(posts[0],posts[1]);
    assert.equal(p.pending,null);
});

test("multiple authorized server collections require explicit selection",async()=>{
    const p=new Plugin();
    p.settings={origin:"http://127.0.0.1:8765",allowLan:false,collection:"",remoteBinding:null};
    p.persist=async()=>{};
    p.remoteRequest=async()=>({schema:"CaptureCapabilities/v2",capture_only:true,destinations:[collectionId,"biology"],
        installation_id:id,principal_id:"capture-fixture",tweet_preview:true});
    await assert.rejects(p.remoteConfig(),/Choose a collection ID/);
    p.settings.collection=collectionId;
    assert.equal((await p.remoteConfig()).collection,collectionId);
});
