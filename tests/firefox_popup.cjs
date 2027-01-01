// Built popup + real background logic + two disposable Docsrc HTTP services.
// Chromium supplies DOM interaction; extension permissions are fixture stubs.
// This does not claim qualification of native Firefox permission/install UI.
const { chromium } = require("playwright");
const fs=require("node:fs");
const os=require("node:os");
const path=require("node:path");
const {pathToFileURL}=require("node:url");
const {spawn,spawnSync}=require("node:child_process");
const assert=require("node:assert/strict");
const {once}=require("node:events");
const root=fs.mkdtempSync(path.join(os.tmpdir(),"docsrc-popup-"));
const dist=path.resolve(__dirname,"../clients/firefox/dist");
const addonManifest=JSON.parse(fs.readFileSync(path.join(dist,"manifest.json")));
const addonVersion=addonManifest.version;
const children=[];
let browser;
const python=process.env.PYTHON||"python";
function area(){
 const data={};
 return {data,get:async k=>Object.fromEntries((k===null?Object.keys(data):Array.isArray(k)?k:[k]).filter(key=>key in data).map(key=>[key,structuredClone(data[key])])),
  set:async v=>Object.assign(data,structuredClone(v)),remove:async k=>{for(const key of Array.isArray(k)?k:[k])delete data[key];},
  clear:async()=>{for(const key of Object.keys(data))delete data[key];}};
}
async function service(name,collections){
 const state=path.join(root,name+"-state"),prefix=["-m","docsrc","--installation",state];
 function cli(...args){
  const result=spawnSync(python,[...prefix,...args],{encoding:"utf8",timeout:20000});
  if(result.status!==0)throw Error("Synthetic fixture CLI command failed: "+args[0]);
  return JSON.parse(result.stdout);
 }
 cli("--collection",collections[0],"init","--library",path.join(root,name+"-library"));
 for(const collection of collections.slice(1))cli("collections","create",collection);
 if(name==="home"){
  cli("--collection","finance","collections","rename","Finance Library");
  const seed=spawnSync(python,["-c",`
from pathlib import Path
from sys import argv
from datetime import datetime, timezone
from docsrc.core import delivery, transient
from docsrc.core.collections import local_collection_actor
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
with open_installation(Path(argv[1])) as (installation,db):
    lib=Library(installation,db)
    actor=local_collection_actor(db,"finance")
    # A paused list exercises real configuration without scheduling provider reads.
    from docsrc.connectors.base import ScheduleDefinition
    from docsrc.connectors.scheduler import Scheduler
    Scheduler(lib).configure(local_collection_actor(db,"biology"),ScheduleDefinition(
        collection="biology",kind="youtube",settings={"channels":[{"channel_id":"UC"+"b"*22}]}))
    subscription=delivery.create_subscription(lib,actor,"finance","fixture-tweets","from_now")["id"]
    packet=DocumentPacket(DocumentIdentity("tweet_status","12345"),
        DocumentMetadata("Synthetic reference","https://x.com/fixture/status/12345"),
        b"Fixture tweet",(),"full_text",Provenance("fixture",datetime.now(timezone.utc)))
    from docsrc.core.commands import IntakeRequest
    from docsrc.core.models import AdmissionPolicy
    from docsrc.core.staging import Staging
    import json
    stamp=datetime.now(timezone.utc).isoformat()
    labels=json.dumps({"relevance":{"label":"irrelevant","confidence":0.99}})
    with db:
        db.execute("""INSERT INTO admission_decisions
            (collection,actor,request_id,input_digest,rubric_digest,config_revision,policy,model,
             created_at,finished_at,proposed,effective,rationale,outcome)
            VALUES ('biology',?,'example','fixture','fixture',1,'{}','fixture',?,?,?,?,?,'filter')""",
            (actor.id,stamp,stamp,labels,labels,"No relevant evidence in the exchange."))
    Staging(lib).stage(local_collection_actor(db,"biology"),
        IntakeRequest("example","biology",AdmissionPolicy.CLASSIFY,packet),initial_filtered=True)
    transient.admit(lib,actor,"finance",packet,{})
    leased=delivery.pull(lib,subscription)
    event=leased["event"]
    delivery.acknowledge(lib,subscription,event["id"],leased["lease_id"],"b"*32,
        event["event_digest"],event["manifest_digest"])
`,state],{encoding:"utf8",timeout:20000});
  assert.equal(seed.status,0,seed.stderr);
 }
 const serverArgs=name==="home"?["-c",`
from base64 import b64decode
from datetime import datetime, timezone
import json
from pathlib import Path
from sys import argv
from docsrc.acquisition import x_article
from docsrc.acquisition import dispatch
from docsrc.acquisition.tweet_fetch import TweetUnavailable
from docsrc.core import intake
from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
from docsrc.server.runtime import serve

from docsrc.acquisition import media_native
from docsrc.core.commands import CoreError
channel_attempts=0
def channel_metadata(target):
    global channel_attempts
    if target=="UC"+"b"*22:
        return {"channel_id":target,"channel":"Existing fixture"}
    assert target=="https://www.youtube.com/@Creator"
    channel_attempts+=1
    if channel_attempts==1:
        raise CoreError("Synthetic channel lookup failure")
    return {"channel_id":"UC"+"A"*22,"channel":"Creator","uploader_id":"@Creator"}
media_native._youtube_channel_metadata=channel_metadata

state = Path(argv[1])
png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII=")
bounded_transport = x_article._bounded_transport
def fixture_status(url, *, media, retries, limit):
    assert url == "https://api.fxtwitter.com/i/status/42" and not media
    with (state / "article-status-requests").open("a") as f:
        f.write("lookup\\n")
    return json.dumps({"code":200,"tweet":{
        "id":"42","url":"https://x.com/alex/status/42","author":{"screen_name":"alex"},
        "created_at":"2026-11-01T10:00:00Z","text":"Short teaser","article":{"media_entities":[{
            "media_id":"101","media_info":{"__typename":"ApiImage","original_img_url":"https://pbs.twimg.com/media/FIXTUREbody.png"}
        }]}}}).encode()
def fixture_media(url, limit, *, transport):
    assert url in {"https://pbs.twimg.com/media/FIXTUREcover?format=jpg&name=large",
                   "https://pbs.twimg.com/media/FIXTUREbody.png"}
    with (state / "article-image-requests").open("a") as f:
        f.write(url + "\\n")
    return url, "image/png", png

x_article.fetch_staged_tweet_image = fixture_media
x_article._bounded_transport = lambda budget: bounded_transport(budget,request_transport=fixture_status)
def fixture_tweet(url, **options):
    if url == "https://x.com/example/status/47":
        from docsrc.acquisition.tweet import tweet
        from unittest.mock import patch
        from urllib.error import HTTPError
        def transport(url, *, media, **kwargs):
            if media:
                raise OSError("failed video")
            node={"id":"47","url":"https://x.com/example/status/47","text":"Video fixture",
                  "author":{"screen_name":"example"},"lang":"en","media":{"all":[{"id":"123","type":"video",
                  "url":"https://video.twimg.com/fixture.mp4","formats":[{"url":"https://video.twimg.com/master.m3u8"}]}]}}
            return json.dumps({"code":200,"status":node,"thread":[node]}).encode()
        def track(url, *args, **kwargs):
            if url.endswith("master.m3u8"):
                return b'#EXTM3U\\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="en",URI="subs.m3u8"'
            raise HTTPError(url,403,"denied",{},None)
        with patch("docsrc.acquisition.tweet_captions.fetch",side_effect=track), patch("docsrc.acquisition.tweet_captions.require",side_effect=OSError()):
            return tweet(url,**{**options,"request_transport":transport})
    assert url == "https://x.com/example/status/46"
    raise TweetUnavailable("Fixture native post unavailable")
dispatch.tweet = fixture_tweet
produce = intake.produce
def fixture_produce(request, **options):
    assert request.locator != "https://newsletter-fixture.substack.com/p/browser-first"
    if request.locator == "https://x.com/example/status/44":
        assert request.tweet_thread
        identity, title, text = DocumentIdentity("tweet_status","44"), "Fixture thread", b"A later author reply from the server."
    elif request.locator == "https://x.com/example/status/48":
        identity, title, text = DocumentIdentity("tweet_status","48"), "Fixture post", b"Focal observation."
    elif request.locator == "https://youtu.be/abcdefghijk":
        assert request.youtube_audio_fallback
        identity, title, text = DocumentIdentity("youtube_video","abcdefghijk"), "Fixture transcript", b"Synthetic YouTube transcript."
    elif request.locator == "https://example.org/browser-fallback":
        identity, title, text = DocumentIdentity("web",request.locator), "Fixture URL fallback", b"Fallback text from the server."
    else:
        return produce(request, **options)
    return DocumentPacket(identity,DocumentMetadata(title,source_url=request.locator),text,(),"partial",
                          Provenance("fixture",datetime.now(timezone.utc)))
intake.produce = fixture_produce
serve(state, 0)
`,state]:[...prefix,"serve","--port","0"];
 const process=spawn(python,serverArgs,{stdio:"ignore"});
 children.push(process);
 for(let deadline=Date.now()+20000;Date.now()<deadline;){
  if(process.exitCode!==null)throw Error("Synthetic service exited");
  try{
   const descriptor=JSON.parse(fs.readFileSync(path.join(state,"service.json"),"utf8"));
   if((await fetch(descriptor.http_origin+"/api/v2/access",{signal:AbortSignal.timeout(1000)})).ok)
    return {origin:descriptor.http_origin,cli};
  }catch{}
  await new Promise(r=>setTimeout(r,50));
 }
 throw Error("Synthetic service unavailable");
}
(async()=>{
 try{
  const home=await service("home",["biology","finance"]),office=await service("office",["history","physics"]);
  const {DATA_TYPES}=await import(pathToFileURL(path.join(dist,"js/contracts.js")).href);
  const local=area(),session=area();
  let listener,commandListener,toolbarTitle;
  let tabUrl="https://example.org/article",tabTitle="Synthetic reference";
  const activeTab=()=>({id:1,windowId:8,url:tabUrl,title:tabTitle,cookieStoreId:"firefox-container-9"});
  const ext="moz-extension://fixture/",noop={addListener(){}};
  global.matchMedia=()=>({matches:false});
  global.browser={storage:{local,session},runtime:{id:"fixture",getManifest:()=>({version:addonVersion}),getURL:p=>ext+p,sendMessage:async()=>{},onMessage:{addListener:f=>listener=f},onInstalled:noop},
   permissions:{getAll:async()=>({data_collection:DATA_TYPES}),contains:async()=>true,remove:async()=>true,onRemoved:noop},
   action:{setTitle:async ({title})=>{toolbarTitle=title;},setBadgeText:async()=>{},setIcon:async()=>{}},
   commands:{onCommand:{addListener:f=>commandListener=f}},
   menus:{onClicked:noop},tabs:{query:async()=>[activeTab()]}};
  await import(pathToFileURL(path.join(dist,"js/background.js")).href);
  const sender={id:"fixture",url:ext+"popup.html"};
  const call=async(type,args={})=>{
   const result=await listener({type,...args},sender);
   if(!result.ok)throw Error(result.error);
   return result.value;
  };
  const connect=(name,origin)=>call("saveServer",{profileId:"",profile:name,token:"",options:{
   base:origin,development:true,dashboardPath:"/",destination:"",publicDefault:false}});
  let s=await connect("Home",home.origin);const homeId=s.activeProfile;
  s=await call("remember",{profileId:homeId,destination:"finance"});
  s=await connect("Office",office.origin);const officeId=s.activeProfile;
  await call("remember",{profileId:officeId,destination:"history"});
  const originalFetch=globalThis.fetch;
  let pausedDiscovery,pausedLookup,pausedVideo,officeCaptureRevision,dropReceipt=false,recordTweetDrafts=false;
  const tweetDrafts=[],biologyCaptures=[];
  const pauseDiscovery=()=>{
   const waiting=Promise.withResolvers(),release=Promise.withResolvers();
   pausedDiscovery={waiting,release};
   return pausedDiscovery;
  };
  globalThis.fetch=async(input,init)=>{
   if(pausedDiscovery&&String(input)===office.origin+"/api/v2/capabilities"){
    const gate=pausedDiscovery;
    gate.waiting.resolve();
    await gate.release.promise;
   }
   if(pausedLookup&&String(input)===home.origin+"/api/v2/collections/biology/capture-lookup")await pausedLookup.promise;
   if(init?.method==="POST"&&String(input)===home.origin+"/api/v2/collections/biology/captures")
    biologyCaptures.push(JSON.parse(init.body));
   if(pausedVideo&&init?.method==="POST"&&String(input).endsWith("/captures")){
    pausedVideo.waiting.resolve();
    await pausedVideo.release.promise;
   }
   const response=await originalFetch(input,init);
   if(officeCaptureRevision!==undefined&&String(input)===office.origin+"/api/v2/capabilities"&&response.ok){
    const caps=await response.json();
    return Response.json({...caps,server_version:"docsrc 0.1.0 (office fixture)",capture_contract_revision:officeCaptureRevision});
   }
   if(String(input)===home.origin+"/api/v2/capabilities"&&response.ok){
    const caps=await response.json();
    for (const profiles of [caps.retrieval_profiles,...caps.destination_profiles.map(d=>d.profiles)])
     if(!profiles.includes("public_caption_track"))profiles.push("public_caption_track");
    return Response.json({...caps,tweet_captions:true});
   }
   if(dropReceipt&&init?.method==="POST"&&String(input)===home.origin+"/api/v2/collections/biology/captures"&&response.status===202){
    dropReceipt=false;
    await response.body?.cancel();
    throw Error("Fixture lost the save response after commit");
   }
   // Reproduce the no-video diagnostics returned for an ordinary X forward.
   if(init?.method==="POST"&&String(input)===home.origin+"/api/v2/collections/biology/captures"&&
      response.status===202&&biologyCaptures.at(-1).items[0].handling_intent==="forward"){
    const receipt=await response.json();
    receipt.items[0].video_results=[{video:"not_detected",captions:["no_video"]}];
    return Response.json(receipt,{status:202});
   }
   return response;
  };
  browser=await chromium.launch({headless:true,executablePath:process.env.CAPTURE_TEST_CHROMIUM||undefined,args:["--no-proxy-server"]});
  const settings=await browser.newPage({viewport:{width:800,height:760}});
  await settings.exposeFunction("fixtureMessage",message=>listener(message,{...sender,url:ext+"options.html"}));
  await settings.addInitScript(({version,commands})=>{
   globalThis.browser={permissions:{contains:async()=>false,request:async()=>false},runtime:{getManifest:()=>({version}),sendMessage:message=>globalThis.fixtureMessage(message)},
    commands:{getAll:async()=>commands},permissions:{request:async()=>true,remove:async()=>true}};
  },{version:addonVersion,commands:Object.entries(addonManifest.commands).map(([name,entry])=>({name,shortcut:entry.suggested_key.default}))});
  await settings.route("https://extension.fixture/**",route=>{
   const name=new URL(route.request().url()).pathname.slice(1);
   if(!/^(options\.html|style\.css|ui\.css|icon\.svg|js\/[a-z-]+\.js)$/.test(name))return route.abort();
   const contentType=name.endsWith(".js")?"application/javascript":name.endsWith(".css")?"text/css":name.endsWith(".svg")?"image/svg+xml":"text/html";
   return route.fulfill({status:200,contentType,body:fs.readFileSync(path.join(dist,name))});
  });
  await settings.goto("https://extension.fixture/options.html");
  await settings.locator("#save-article-shortcut").filter({hasText:"Alt+Shift+S"}).waitFor();
  await settings.locator("#forward-article-shortcut").filter({hasText:"Alt+Shift+F"}).waitFor();
  await settings.locator('#profiles input[value="'+homeId+'"]').check();
  const serverName=settings.getByRole("textbox",{name:"Server name",exact:true});
  await settings.waitForFunction(()=>document.getElementById("profile-name").value==="Home");
  const beforeEdit=await call("popupState");
  await serverName.fill("Research server");
  await settings.getByRole("textbox",{name:"Central dashboard path"}).fill("/dashboard");
  const saveSettings=settings.getByRole("button",{name:"Save changes",exact:true});
  assert.equal(await settings.locator("#server-settings button").count(),1);
  await saveSettings.click();
  await settings.getByRole("radio",{name:"Research server · "+home.origin,exact:true}).waitFor();
  const afterEdit=await call("popupState");
  assert.equal(afterEdit.activeProfile,homeId);
  assert.equal(afterEdit.options.destination,"finance");
  assert.equal(afterEdit.viewBinding,beforeEdit.viewBinding);
  assert.equal(afterEdit.dashboard,home.origin+"/dashboard#collection=finance");
  await serverName.fill("Home");
  await settings.getByRole("textbox",{name:"Central dashboard path"}).fill("/");
  await saveSettings.click();
  await settings.getByRole("radio",{name:"Home · "+home.origin,exact:true}).waitFor();
  await settings.close();
  if(process.argv.includes("--server-settings")){
   console.log("Built Firefox settings preserve the selected server and collection while saving changes.");
   return;
  }
  await call("switchProfile",{id:officeId});
  const page=await browser.newPage({viewport:{width:360,height:300}});
  const errors=[];
  page.on("pageerror",error=>errors.push(error.message));
  await page.exposeFunction("fixtureMessage",message=>{
   if(recordTweetDrafts&&message.type==="submit"){
    tweetDrafts.push(message.draft);
    return {ok:false,error:"Fixture recorded the tweet draft"};
   }
   return listener(message,sender);
  });
  await page.exposeFunction("draftStorage",(method,value)=>session[method](value));
  await page.addInitScript(version=>{
   globalThis.browser={permissions:{contains:async()=>!!sessionStorage.getItem("tabAccess"),request:async()=>false},runtime:{getManifest:()=>({version}),sendMessage:message=>globalThis.fixtureMessage(message)},
    storage:{session:Object.fromEntries(["get","set","remove"].map(name=>[name,value=>globalThis.draftStorage(name,value)]))}};
  },addonVersion);
  await page.route("https://extension.fixture/**",route=>{
   const name=new URL(route.request().url()).pathname.slice(1);
   if(!/^(popup\.html|style\.css|ui\.css|icon\.svg|js\/[a-z-]+\.js)$/.test(name))return route.abort();
   const mime=name.endsWith(".js")?"application/javascript":name.endsWith(".css")?"text/css":name.endsWith(".svg")?"image/svg+xml":"text/html";
   return route.fulfill({status:200,contentType:mime,body:fs.readFileSync(path.join(dist,name))});
  });
  const warm=pauseDiscovery();
  await page.goto("https://extension.fixture/popup.html");
  const server=page.getByRole("group",{name:"Server",exact:true}),collection=page.getByRole("group",{name:"Collection",exact:true});
  const pick=(group,value)=>group.locator('input[type="radio"][value="'+value+'"]').check();
  const chosen=group=>group.locator('input:checked').inputValue();
  const mode=page.getByRole("group",{name:"Input mode",exact:true});
  await warm.waiting.promise;
  await page.locator("#submit:disabled").waitFor({timeout:5000});
  const positions=await page.evaluate(()=>["submit","tags","note","destinationPanel","sourcePreview","captureOptions"]
   .map(id=>document.getElementById(id).getBoundingClientRect().top));
  assert.equal(positions[0]<60,true);
  assert.deepEqual(positions,[...positions].sort((a,b)=>a-b));
  assert.equal(await page.locator("select, details:not(#captureAssessment), #captureActions input").count(),0);
  assert.equal(await page.locator("#batchOptions").isVisible(),false);
  const bookmarkOnSave=page.getByRole("checkbox",{name:"Bookmark when saved",exact:true});
  assert.equal(await page.locator("#annotations").getByRole("checkbox",{name:"Bookmark when saved",exact:true}).count(),1);
  assert.ok(await bookmarkOnSave.evaluate(input=>!!(input.compareDocumentPosition(document.getElementById("tags"))&Node.DOCUMENT_POSITION_FOLLOWING)));
  await page.setViewportSize({width:300,height:300});
  const controls=await page.locator("#captureActions button").evaluateAll(items=>items.map(item=>{
   const {x,y,height}=item.getBoundingClientRect();return {id:item.id,x,y,height};
  }));
  assert.deepEqual(controls.map(control=>control.id),["submit","saveForwardSubmit","forwardSubmit","stageSubmit"]);
  assert.ok(controls.every(({height})=>height>=40&&height<=58),JSON.stringify(controls));
  assert.equal(controls[0].y,controls[1].y);
  assert.equal(controls[2].y,controls[3].y);
  assert.ok(controls[0].x<controls[1].x&&controls[0].y<controls[2].y);
  await page.evaluate(()=>window.scrollTo(0,document.body.scrollHeight));
  await page.waitForFunction(()=>{
   const toolbar=document.getElementById("captureHeader").getBoundingClientRect();
   const actions=document.getElementById("captureActions").getBoundingClientRect();
   return window.scrollY>0&&toolbar.top===0&&actions.top>=0&&actions.bottom<innerHeight;
  });
  await page.evaluate(()=>window.scrollTo(0,0));
  await page.setViewportSize({width:360,height:300});
  assert.equal(await page.locator("#note").isVisible(),true);
  await page.locator("#note").fill("Draft while the server is slow");
  await collection.waitFor({state:"visible"});
  const values=()=>collection.locator('input[type="radio"]').evaluateAll(opts=>opts.map(o=>o.value));
  assert.deepEqual(await values(),["history","physics"]);
  assert.equal(await chosen(collection),"history");
  assert.equal(await chosen(server),officeId);
  officeCaptureRevision=1;
  pausedDiscovery=undefined;warm.release.resolve();
  await page.getByRole("alert").filter({hasText:"Update and restart the Docsrc server"}).waitFor();
  assert.equal(await page.locator("#captureVersions").textContent(),`Firefox add-on ${addonVersion} · Server docsrc 0.1.0 (office fixture)`);
  assert.equal(await page.locator("#submit").isDisabled(),true);
  assert.equal(await page.locator("#forwardSubmit").isDisabled(),true);
  assert.equal(await page.locator("#stageSubmit").isDisabled(),true);
  assert.equal(await page.locator("#pendingPanel").isVisible(),false);
  assert.equal(await page.locator("#note").inputValue(),"Draft while the server is slow");
  officeCaptureRevision=3;
  await page.reload();
  await page.getByRole("alert").filter({hasText:"Update the Docsrc Firefox add-on"}).waitFor();
  officeCaptureRevision=undefined;
  await pick(server,homeId);
  await page.waitForFunction(()=>document.querySelector("#destination input:checked")?.value==="finance");
  assert.deepEqual(await values(),["biology","finance"]);
  assert.equal(await collection.getByRole("radio",{name:"Finance Library",exact:true}).inputValue(),"finance");
  await pick(collection,"biology");
  await page.waitForFunction(()=>document.getElementById("submit").disabled===false&&document.querySelector("#destination input:checked")?.value==="biology");
  await pick(mode,"bookmark");
  await page.locator("#url").fill("https://example.org/draft-bookmark");
  await page.locator("#tags").fill("reading");
  await page.locator("#note").fill("Finish this bookmark later.");
  await bookmarkOnSave.check();
  await page.reload();
  await page.waitForFunction(()=>!document.getElementById("submit").disabled&&document.querySelector("#mode input:checked")?.value==="bookmark");
  assert.equal(await page.locator("#url").inputValue(),"https://example.org/draft-bookmark");
  assert.equal(await page.locator("#tags").inputValue(),"reading");
  assert.equal(await page.locator("#note").inputValue(),"Finish this bookmark later.");
  assert.equal(await bookmarkOnSave.isChecked(),true);
  assert.equal(biologyCaptures.length,0);
  tabUrl="https://example.org/other-page";
  await page.reload();
  await page.locator("#submit:enabled").waitFor();
  assert.equal(await chosen(mode),"auto");
  assert.equal(await page.locator("#note").inputValue(),"");
  tabUrl="https://example.org/article";
  await page.reload();
  await page.waitForFunction(()=>document.querySelector("#mode input:checked")?.value==="bookmark");
  assert.equal(await page.locator("#note").inputValue(),"Finish this bookmark later.");
  const feed=home.cli("--collection","biology","consumers","create","browser-forward","--backfill","from_now");
  await pick(mode,"content");
  await page.locator("#tags").fill("");
  await page.locator("#content").fill("Synthetic browser content routed to biology.");
  await page.locator("#note").fill("Private note from Save");
  dropReceipt=true;
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  await page.locator("#notice").filter({hasText:"Check this capture under Pending submissions."}).waitFor();
  await page.reload();
  await page.locator("#pendingPanel").waitFor();
  assert.equal(await page.locator("#content").inputValue(),"");
  assert.equal(await bookmarkOnSave.isChecked(),false);
  assert.equal(home.cli("--collection","biology","library","list").length,1);
  assert.equal(home.cli("--collection","finance","library","list").length,0);
  assert.equal(office.cli("--collection","history","library","list").length,0);
  assert.equal(home.cli("--collection","biology","consumers","list").items.find(s=>s.id===feed.id).counts.pending??0,0);
  await pick(mode,"content");
  await page.locator("#content").fill("Forward only from the browser popup.");
  await page.locator("#note").fill("Please analyze this company.");
  await bookmarkOnSave.check();
  await page.getByRole("button",{name:"Forward",exact:true}).click();
  await page.locator(".receipt-label").filter({hasText:/^Forward queued$/}).waitFor();
  assert.equal(await page.locator("#notice").textContent(),"Forward queued.");
  assert.equal(await page.locator("#captureProgress").isHidden(),true);
  assert.equal(await page.locator("#recentReceipts .receipt-row").first().locator(".receipt-detail").count(),0);
  assert.equal(await page.locator("#notice").evaluate(el=>getComputedStyle(el).borderLeftWidth),"0px");
  assert.deepEqual(biologyCaptures.map(capture=>capture.items[0].bookmark_on_save),[true,undefined]);
  assert.deepEqual(biologyCaptures.map(capture=>capture.context),[
   {tags:[],user_note:"Private note from Save"},{tags:[],user_context:"Please analyze this company."},
  ]);
  await page.getByRole("button",{name:"Check status",exact:true}).click();
  await page.locator(".receipt-label").filter({hasText:"Saved"}).waitFor();
  assert.equal(await page.locator("#pendingPanel").isHidden(),true);
  assert.equal(home.cli("--collection","biology","library","list").length,1);
  assert.equal(home.cli("--collection","biology","consumers","list").items.find(s=>s.id===feed.id).counts.pending,1);
  home.cli("--collection","biology","add","--bookmark","https://example.org/article");
  pausedLookup=Promise.withResolvers();
  await page.reload();
  await pick(mode,"bookmark");
  await page.getByRole("button",{name:"Send to staging",exact:true}).click();
  await page.locator("#notice").filter({hasText:"This item is already saved in the Library. You can still forward it."}).waitFor();
  assert.equal(await page.locator("#pendingPanel").isHidden(),true);
  const lookupGate=pausedLookup;pausedLookup=undefined;lookupGate.resolve();
  await page.getByRole("button",{name:"Save again",exact:true}).waitFor();
  await page.getByRole("button",{name:"Forward again",exact:true}).waitFor();
  assert.match(await page.locator("#captureLookup").textContent(),/Already saved · Forward queued/);
  assert.equal(await page.getByRole("button",{name:"Send to staging",exact:true}).isDisabled(),true);
  await pick(collection,"finance");
  await page.locator("#captureLookup").filter({hasText:"No previous record"}).waitFor();
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isEnabled(),true);
  tabUrl="https://mobile.twitter.com/renamed/status/12345?s=20";
  tabTitle="A long X post to make the source preview wrap across multiple lines. ".repeat(8);
  await page.reload();
  await page.locator("#captureLookup").filter({hasText:/^Already forwarded$/}).waitFor();
  await page.getByRole("heading",{name:"X post and available thread"}).waitFor();
  const postLayout=await page.evaluate(()=>{
   const preview=document.getElementById("sourcePreview"),options=document.getElementById("captureOptions");
   const {top,height}=preview.getBoundingClientRect();
   return {previewBelowOptions:top>=options.getBoundingClientRect().bottom,
    previewBeforeReceipts:preview.parentElement.lastElementChild===preview&&
     preview.closest("section").nextElementSibling.id==="receiptPanel",height};
  });
  assert.equal(postLayout.previewBelowOptions,true);
  assert.equal(postLayout.previewBeforeReceipts,true);
  assert.ok(postLayout.height>150,"the preview wraps a long post title");
  tabTitle="Synthetic reference";
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isEnabled(),true);
  const media=page.getByLabel("Include images and videos",{exact:true});
  assert.equal(await media.isChecked(),true);
  await pick(mode,"url");
  const language=page.getByLabel("Video caption language",{exact:true});
  const largeMedia=page.getByLabel("Allow larger media for this capture",{exact:true});
  assert.equal(await language.inputValue(),"en");
  assert.equal(await largeMedia.isChecked(),false);
  await media.uncheck();
  recordTweetDrafts=true;
  const saveTweet=page.getByRole("button",{name:"Save to library",exact:true});
  await saveTweet.click();
  await page.locator("#notice").filter({hasText:"Fixture recorded the tweet draft"}).waitFor();
  assert.equal(tweetDrafts[0].tweetCaptionLanguage,undefined);
  assert.equal(await language.isVisible(),false);
  assert.equal(tweetDrafts[0].tweetMedia,"none");
  assert.equal(tweetDrafts[0].largeMediaOverride,undefined);
  await media.check();
  await language.fill("");
  await largeMedia.check();
  const hint=page.locator("#largeMediaHint");
  await hint.filter({hasText:"256 MiB per capture · 120 min per track"}).waitFor();
  assert.match(await hint.innerText(),/Up to 248 MiB per X attachment.*Broadcast replays up to 256 MiB/);
  await saveTweet.click();
  await page.locator("#notice").filter({hasText:"Fixture recorded the tweet draft"}).waitFor();
  assert.equal(tweetDrafts.length,2);
  assert.equal(tweetDrafts[1].tweetCaptionLanguage,undefined);
  assert.equal(tweetDrafts[1].largeMediaOverride,true);
  recordTweetDrafts=false;
  await media.uncheck();
  assert.equal(await hint.isVisible(),false);
  assert.equal(await largeMedia.isVisible(),false);
  assert.equal(await largeMedia.isChecked(),false);
  await pick(collection,"biology");
  await page.locator("#captureLookup").filter({hasText:"Seen · Filtered"}).waitFor();
  await page.locator("#captureAssessment summary").click();
  assert.match(await page.locator("#captureScores").innerText(),/irrelevant .*99% confidence/);
  assert.equal(await page.locator("#captureRationale").innerText(),"No relevant evidence in the exchange.");
  assert.equal(await page.getByRole("button",{name:"Send to staging",exact:true}).isEnabled(),true);
  await pick(collection,"finance");
  await page.locator("#captureAssessment").waitFor({state:"hidden"});
  await pick(collection,"biology");
  tabUrl="https://example.org/article";
  await page.reload();
  await page.getByRole("button",{name:"Save again",exact:true}).waitFor();
  await pick(server,officeId);
  await page.waitForFunction(()=>document.querySelector("#destination input:checked")?.value==="history");
  assert.deepEqual(await values(),["history","physics"]);
  // Firefox session storage cleared; non-secret server defaults remain.
  const cold=pauseDiscovery();
  await session.clear();
  await page.reload();
  await cold.waiting.promise;
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isVisible(),true);
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isDisabled(),true);
  await page.locator("#note").fill("Draft during first connection");
  pausedDiscovery=undefined;cold.release.resolve();
  await page.waitForFunction(()=>document.querySelector("#destination input:checked")?.value==="history");
  assert.equal(await page.locator("#note").inputValue(),"Draft during first connection");
  await pick(server,homeId);
  await page.waitForFunction(()=>document.querySelector("#destination input:checked")?.value==="biology");
  const destination=page.locator("#activeDestination");
  assert.equal(await destination.textContent(),home.origin);
  assert.equal(await destination.getAttribute("title"),"Collection ID: biology");
  assert.equal(await server.locator("label").filter({has:page.locator("input:checked")}).textContent(),"Home");
  const old=home.cli("--collection","biology","library","list").find(item=>item.coverage!=="bookmark");
  const plan=home.cli("--collection","biology","delete",old.source_id,"--plan");
  assert.equal(home.cli("--collection","biology","delete",old.source_id,"--confirm",plan.digest).status,"completed");
  await page.reload();
  await pick(mode,"content");
  const deletedText="Synthetic browser content routed to biology.";
  await page.locator("#content").fill(deletedText);
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  await page.locator("#notice").filter({hasText:"Saved."}).waitFor();
  assert.equal(await page.locator("#pendingPanel").isHidden(),true);
  const restored=home.cli("--collection","biology","library","list").find(item=>item.coverage!=="bookmark");
  assert.notEqual(restored.source_id,old.source_id);
  const restoredPlan=home.cli("--collection","biology","delete",restored.source_id,"--plan");
  assert.equal(home.cli("--collection","biology","delete",restored.source_id,"--confirm",restoredPlan.digest).status,"completed");
  const dashboard=await browser.newPage();
  await dashboard.goto(home.origin+"/#collection=biology&page=capture-page");
  await dashboard.locator("#content").fill(deletedText);
  await dashboard.getByRole("button",{name:"Save to library",exact:true}).click();
  const feedback=dashboard.locator("#capture-feedback");
  await feedback.getByRole("button",{name:"Open in Library",exact:true}).waitFor();
  const saved=home.cli("--collection","biology","library","list").find(item=>item.coverage!=="bookmark");
  assert.notEqual(saved.source_id,restored.source_id);
  const article=await browser.newPage();
  tabUrl="https://x.com/alex/status/42";
  let fixture=fs.readFileSync(path.resolve(__dirname,"../clients/firefox/tests/fixtures/x-article.html"),"utf8");
  await article.route("**/*",route=>route.request().url()===tabUrl?route.fulfill({contentType:"text/html; charset=utf-8",body:fixture}):route.abort());
  await article.goto(tabUrl);
  await article.locator('article[data-testid="tweet"] time').first().evaluate(node=>node.remove());
  const chartUrl="https://pbs.twimg.com/media/FIXTUREbody.png";
  const chartBytes=Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII=","base64");
  let releaseChart;
  const chartGate=new Promise(resolve=>{releaseChart=resolve;});
  await page.route("https://pbs.twimg.com/media/**",async route=>{
   if(route.request().url()!==chartUrl)return route.abort();
   await chartGate;
   await route.fulfill({contentType:"image/png",headers:{"Access-Control-Allow-Origin":"*"},body:chartBytes});
  });
  await article.locator("figure img").evaluate((img,src)=>{
   const link=document.createElement("a");
   link.href="/alex/article/42/media/101?s=20";
   link.setAttribute("role","link");
   img.src=src;
   img.setAttribute("aria-hidden","true");
   img.replaceWith(link);
   link.append(img);
  },chartUrl);
  global.browser.tabs.get=async()=>({...activeTab(),title:"Alex on X"});
  global.browser.scripting={executeScript:async({func,args,world})=>{
   assert.equal(world,"ISOLATED");
   return [{frameId:0,result:await article.evaluate(`(${func.toString()})(...${JSON.stringify(args)})`)}];
  }};
  await page.reload();
  await page.locator("#sourceKind").filter({hasText:/^X Article$/}).waitFor();
  assert.equal(await page.locator("#tweetMediaOption").isHidden(),true);
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  try{
   await page.locator("#captureSteps [aria-current=step] strong").filter({hasText:"Collecting X Article images in Firefox"}).waitFor();
   assert.equal(await page.locator('progress,[role=progressbar],.meter-track').count(),0);
  }finally{releaseChart();}
  await page.locator("#notice").filter({hasText:"Saved."}).waitFor()
   .catch(async error=>{throw Error(await page.locator("#notice").innerText(),{cause:error});});
  assert.equal(await page.locator(".receipt-label").first().innerText(),"Saved");
  assert.equal(article.url(),tabUrl);
  const fullArticle=home.cli("--collection","biology","library","list").find(item=>item.metadata.title==="A long-form article");
  assert.ok(fullArticle);
  assert.equal(fullArticle.metadata.source_url,tabUrl);
  const note=fs.readFileSync(path.join(root,"home-library",fullArticle.markdown_path),"utf8");
  assert.match(note,/First visible article paragraph[\\]?\./);
  assert.match(note,/Last visible article paragraph[\\]?\./);
  assert.equal(note.match(/!\[Article image\]\(/g)?.length,2);
  assert.deepEqual(fs.readFileSync(path.join(root,"home-state","article-image-requests"),"utf8").trim().split("\n"),[
   "https://pbs.twimg.com/media/FIXTUREcover?format=jpg&name=large",
  ]);
  assert.equal(fs.existsSync(path.join(root,"home-state","article-status-requests")),false);
  assert.doesNotMatch(note,/Short preview|An unrelated reply|Quoted post/);
  const libraryPage=await browser.newPage();
  await libraryPage.goto(home.origin+"/#collection=biology&page=library-page");
  const card=libraryPage.locator("#library-results .library-card").filter({hasText:"A long-form article"});
  const images=card.locator(".rendered-markdown img");
  await images.nth(1).waitFor();
  for(const image of await images.all()){
   await image.scrollIntoViewIfNeeded();
   await image.evaluate(img=>img.decode());
   assert.equal(await image.evaluate(img=>img.naturalWidth),1);
  }
  assert.equal(await images.count(),2);
  assert.equal(await card.locator(".rendered-markdown .markdown-media").count(),0);
  await libraryPage.context().grantPermissions(["clipboard-read","clipboard-write"],{origin:home.origin});
  await card.getByRole("button",{name:"Copy text for A long-form article"}).click();
  await libraryPage.locator("#routine-status").filter({hasText:"Text copied."}).waitFor({state:"attached"});
  const copied=await libraryPage.evaluate(()=>navigator.clipboard.readText());
  assert.match(copied,/First visible article paragraph/);
  assert.match(copied,/Visible caption/);
  assert.match(copied,/Last visible article paragraph/);
  assert.doesNotMatch(copied,/!\[|\/media\/|raw\//);
  await libraryPage.close();
  async function captureAutomatic(url,html,{pageText=false,select=false,overrideMedia=false,stage=false,notice=stage?"Staged.":"Saved."}={}){
   tabUrl=url;
   fixture=html;
   await article.goto(url);
   if(select)await article.locator("p").evaluate(element=>getSelection().selectAllChildren(element));
   await page.reload();
   if(pageText)await pick(mode,"page");
   const override=page.getByLabel("Allow larger media for this capture",{exact:true});
   if(overrideMedia){
    await pick(mode,"url");
    await override.check();
    await page.locator("#largeMediaHint").filter({hasText:"YouTube media up to 248 MiB"}).waitFor();
    assert.match(await page.locator("#largeMediaHint").innerText(),/full video/);
   }
   const count=biologyCaptures.length;
   await page.locator(stage?"#stageSubmit":"#submit").click();
   await page.locator("#notice").filter({hasText:notice}).waitFor()
    .catch(async error=>{throw Error(await page.locator("#notice").innerText(),{cause:error});});
   assert.equal(biologyCaptures.length,count+1);
   const [item]=biologyCaptures.at(-1).items;
   assert.equal(item.locator,url);
   if(overrideMedia)assert.equal(await override.isChecked(),false);
   return item;
  }
  const newsletterUrl="https://newsletter-fixture.substack.com/p/browser-first";
  const bodyMarkup='<div class="available-content"><div class="body markup"><p>Full newsletter visible to Firefox.</p></div></div>';
  await captureAutomatic(newsletterUrl,'<title>Inbox</title>'+bodyMarkup);
  const issues=()=>home.cli("--collection","biology","library","list").filter(item=>item.metadata.source_url===newsletterUrl);
  const [originalIssue]=issues();
  assert.deepEqual(originalIssue.metadata.authors,[]);
  const newsletter=await captureAutomatic(newsletterUrl,
    '<title>Subscriber outlook - by Casey Writer</title>'+bodyMarkup,{pageText:true});
  assert.equal(newsletter.capture_intent,"page");
  assert.equal(newsletter.acquisition_policy,"none");
  assert.equal(newsletter.snapshot.content,"Full newsletter visible to Firefox.");
  assert.equal(newsletter.metadata.title,"Subscriber outlook");
  assert.equal(newsletter.metadata.author,"Casey Writer");
  const savedIssues=issues();
  assert.equal(savedIssues.length,1);
  const [issue]=savedIssues;
  assert.equal(issue.source_id,originalIssue.source_id);
  assert.notEqual(issue.version_id,originalIssue.version_id);
  assert.equal(issue.metadata.title,"Subscriber outlook");
  assert.deepEqual(issue.metadata.authors,["Casey Writer"]);
  const reader=await browser.newPage();
  await reader.goto(home.origin+"/#collection=biology&page=capture-page");
  const receipt=reader.locator(".capture-receipt").filter({hasText:"Subscriber outlook"}).first();
  await receipt.getByRole("button",{name:"Open in Library",exact:true}).click();
  await reader.locator('#library-results .library-card[data-source-id="'+issue.source_id+'"]').filter({hasText:"Full newsletter visible to Firefox."}).waitFor();
  for(const query of ["Subscriber outlook",'from:"Casey Writer"',"site:substack"]){
   const found=await reader.evaluate(q=>call("/api/v2/library/search",{query:q,dashboard_previews:true}),query);
   assert.ok(found.items.some(item=>item.source_id===issue.source_id),query);
  }
  // Opening an exact receipt outside the current results replaces the result set.
  await reader.evaluate(async id=>{
   librarySearch.query="noresultsfortest";
   await library();
   await openCapturedDocument(id);
  },issue.source_id);
  assert.equal(await reader.locator("#library-results .library-card").count(),1);
  assert.equal(await reader.locator("#library-match-count").getAttribute("data-total"),"1");
  await reader.close();
  await page.getByRole("button",{name:"Save again",exact:true}).waitFor();
  assert.equal(await page.getByRole("button",{name:"Send to staging",exact:true}).isDisabled(),true);
  await page.getByRole("button",{name:"Forward",exact:true}).click();
  await page.getByRole("button",{name:"Forward again",exact:true}).waitFor();
  await page.getByRole("button",{name:"Save & forward again",exact:true}).waitFor();
  const paidUrl="https://newsletter-fixture.substack.com/p/paid";
  const paid=await captureAutomatic(paidUrl,'<title>Paid issue</title>'+
    '<script type="application/ld+json">{"@type":"NewsArticle","url":"/p/paid","isAccessibleForFree":false}</script>'+
    '<div class="available-content"><div class="body markup"><h2>Analysis</h2><p>First paragraph</p><p>Second paragraph</p></div></div>');
  assert.equal(biologyCaptures.at(-1).sensitivity,"restricted");
  assert.equal(paid.capture_intent,"page");
  assert.equal(paid.acquisition_policy,"none");
  assert.equal(paid.snapshot.extractor,"substack_dom");
  const paidItem=home.cli("--collection","biology","library","list").find(item=>item.metadata.source_url===paidUrl);
  assert.match(fs.readFileSync(path.join(root,"home-library",paidItem.markdown_path),"utf8"),/## Analysis\n\nFirst paragraph\n\nSecond paragraph/);
  const paidReader=await browser.newPage();
  await paidReader.goto(home.origin+"/#collection=biology&page=library-page");
  const rendered=paidReader.locator('#library-results .library-card[data-source-id="'+paidItem.source_id+'"] .rendered-markdown');
  await rendered.locator("h2").filter({hasText:"Analysis"}).waitFor();
  assert.deepEqual(await rendered.locator("p").allTextContents(),["First paragraph","Second paragraph"]);
  await paidReader.close();
  const selection=await captureAutomatic(newsletterUrl,"<article><p>Explicit selection.</p><div>Outside selection.</div></article>",{select:true});
  assert.equal(selection.capture_intent,"selection");
  assert.equal(selection.acquisition_policy,"none");
  assert.equal(selection.snapshot.content,"Explicit selection.");
  const thread=await captureAutomatic("https://x.com/example/status/44",`<article data-testid="tweet">
   <a href="/example/status/44"><time>Dec 1</time></a><div data-testid="tweetText">Only the focal post is visible.</div>
   <div data-testid="quoteTweet"><div data-testid="tweetText">Quoted text.</div></div></article>
   <article data-testid="tweet"><a href="/other/status/45"><time>Dec 1</time></a>
    <div data-testid="tweetText">A reply by another author.</div></article>`);
  assert.equal(thread.capture_intent,"auto");
  assert.equal(thread.acquisition_policy,"server_if_allowed");
  assert.equal(thread.tweet_snapshot_fallback,true);
  assert.equal(thread.metadata.status_id,"44");
  assert.equal(thread.snapshot.scope,"visible_post");
  assert.equal(thread.snapshot.content,"Only the focal post is visible.");
  const staged=await captureAutomatic("https://x.com/example/status/48",`<article data-testid="tweet">
   <a href="/example/status/48"><time>Today</time></a><div data-testid="tweetText">Focal observation.</div>
   <div role="link"><a href="/other/status/77"><time>Yesterday</time></a>
    <div data-testid="article-cover-image">Quoted article preview</div></div></article>`,{stage:true});
  assert.equal(staged.handling_intent,"stage");
  assert.equal(staged.metadata.status_id,"48");
  assert.equal(staged.snapshot.scope,"visible_post");
  assert.equal(staged.snapshot.content,"Focal observation.");
  await page.reload();
  await page.locator("#captureLookup").filter({hasText:"In staging"}).waitFor();
  const failedTrack=await captureAutomatic("https://x.com/example/status/47",`<article data-testid="tweet">
   <a href="/example/status/47"><time>Dec 1</time></a><div data-testid="tweetText">Video fixture</div></article>`,{notice:"Nothing saved or forwarded."});
  assert.equal(failedTrack.tweet_caption_language,"en");
  assert.equal(await page.locator("#captureProgress").isHidden(),true);
  assert.match(await page.locator("#notice").innerText(),/Video 1 was not downloaded/);
  assert.doesNotMatch(await page.locator("#notice").innerText(),/Pending submissions|Not confirmed/);
  assert.equal((await page.locator("body").innerText()).match(/HTTP 403/g)?.length,1);
  await page.getByRole("button",{name:"Save to library",exact:true}).waitFor();
  assert.equal(await page.locator("#recentReceipts .receipt-detail").filter({hasText:"HTTP 403"}).count(),1);
  // Close the popup while the background owns a second video submission.
  pausedVideo={waiting:Promise.withResolvers(),release:Promise.withResolvers()};
  await page.locator("#submit").click();
  await pausedVideo.waiting.promise;
  const popupUrl=page.url();
  await page.goto("about:blank");
  const pendingVideo=biologyCaptures.at(-1).capture_id;
  assert.ok((await call("pendingCaptures")).some(p=>p.id===pendingVideo&&p.working));
  pausedVideo.release.resolve();
  pausedVideo=undefined;
  for(let i=0;i<100&&(await call("pendingCaptures")).some(p=>p.id===pendingVideo);i++)
   await new Promise(resolve=>setTimeout(resolve,50));
  await page.goto(popupUrl);
  await page.locator("#recentReceipts .receipt-label").first().filter({hasText:"Failed"}).waitFor();
  const failedRow=page.locator("#recentReceipts li").first();
  assert.equal(await failedRow.locator("[title]").getAttribute("title"),pendingVideo);
  await failedRow.locator("summary").click();
  assert.match(await failedRow.innerText(),/HTTP 403/);
  assert.equal(await page.locator("#receiptDetails").isVisible(),false);
  const visiblePost=await captureAutomatic("https://x.com/example/status/46",`<article data-testid="tweet">
   <a href="/example/status/46"><time>Dec 1</time></a><div data-testid="tweetText">The post from Firefox.</div></article>`,
   {notice:"Visible X post saved. Native retrieval was unavailable."});
  assert.equal(visiblePost.snapshot.content,"The post from Firefox.");
  const beforeChannel=biologyCaptures.length;
  tabUrl="https://www.youtube.com/@Creator/videos?view=0";
  tabTitle="Creator - YouTube";
  await page.reload();
  await page.locator("#monitorRetry").waitFor();
  assert.match(await page.locator("#monitorStatus").innerText(),/resolve the YouTube channel/);
  assert.equal(await page.locator("#captureActions").isVisible(),false);
  await page.locator("#monitorRetry").click();
  const follow=page.getByRole("button",{name:"Monitor channel",exact:true});
  await follow.waitFor();
  assert.equal(await page.locator("#pageTitle").innerText(),"Creator");
  assert.equal(await page.getByLabel("Include author thread").count(),0);
  assert.equal(await page.getByRole("group",{name:"Replies"}).count(),0);
  const channelLanguage=page.getByLabel("Caption language override");
  await channelLanguage.fill("fr");
  await page.getByLabel("Monitoring reason (used by classifier)").fill("New research uploads");
  // A changed tab must not save another channel’s draft.
  tabUrl="https://www.youtube.com/@Other";
  await follow.click();
  await page.locator("#monitorStatus").filter({hasText:"The active page changed"}).waitFor();
  tabUrl="https://www.youtube.com/@Creator";
  await follow.click();
  await page.locator("#monitorStatus").filter({hasText:"Saved. Connector remains paused."}).waitFor();
  tabUrl="https://m.youtube.com/channel/UC"+"A".repeat(22)+"/shorts";
  await page.reload();
  await page.getByRole("button",{name:"Save changes",exact:true}).waitFor();
  assert.equal(await channelLanguage.inputValue(),"fr");
  assert.equal(await page.getByLabel("Monitoring reason (used by classifier)").inputValue(),"New research uploads");
  assert.equal(await page.locator("#monitorBadge").innerText(),"Paused");
  assert.equal(biologyCaptures.length,beforeChannel);
  tabTitle="Synthetic reference";
  const video=await captureAutomatic("https://youtu.be/abcdefghijk","<main><h1>Video fixture</h1><p>Visible player text</p></main>");
  assert.equal(video.capture_intent,"link_only");
  assert.equal(video.acquisition_policy,"server_if_allowed");
  assert.equal(video.youtube_audio_fallback,true);
  assert.equal(video.snapshot,undefined);
  assert.equal(video.large_media_override,undefined);
  const largeVideo=await captureAutomatic("https://youtu.be/abcdefghijk","<main><h1>Video fixture</h1></main>",{overrideMedia:true});
  assert.equal(largeVideo.large_media_override,true);
  assert.equal(largeVideo.youtube_audio_fallback,true);
  const fallback=await captureAutomatic("https://example.org/browser-fallback","<main></main>");
  assert.equal(fallback.acquisition_policy,"server_if_allowed");
  assert.equal(fallback.snapshot,undefined);
  await page.reload();
  await page.locator("#saveForwardSubmit:enabled").waitFor();
  await pick(mode,"content");
  await page.locator("#content").fill("Archive and forward this synthetic article.");
  await page.locator("#note").fill("Send this context with the archive.");
  await bookmarkOnSave.check();
  await page.getByRole("button",{name:"Save & forward",exact:true}).click();
  await page.locator("#notice").filter({hasText:/^Saved\. Forward queued\.$/}).waitFor();
  assert.equal(await page.locator(".receipt-label").first().innerText(),"Saved");
  assert.equal(biologyCaptures.at(-1).items[0].handling_intent,"save_and_forward");
  assert.equal(biologyCaptures.at(-1).items[0].bookmark_on_save,true);
  assert.deepEqual(biologyCaptures.at(-1).context,{tags:[],user_context:"Send this context with the archive."});
  assert.equal(await page.locator("#captureVersions").isVisible(),false);
  await page.getByRole("button",{name:"Remember for this container"}).click();
  await page.locator("#containerStatus").filter({hasText:"Container 9 default · Home / biology"}).waitFor();
  await pick(collection,"finance");
  await page.locator("#containerStatus").filter({hasText:"Current choice applies once"}).waitFor();
  await page.reload();
  await page.locator("#submit:enabled").waitFor();
  assert.equal(await chosen(collection),"biology");
  await page.evaluate(()=>sessionStorage.setItem("tabAccess","yes"));
  const rootPost=await captureAutomatic("https://x.com/example/status/790",`<main data-testid="primaryColumn">
   <article data-testid="tweet"><a href="/example/status/790"><time datetime="2025-01-01T00:00:00Z">then</time></a>
   <div data-testid="tweetText">Single root</div></article>
   <article data-testid="tweet"><a href="/example/status/791"><time datetime="2025-01-02T00:00:00Z">later</time></a>
   <div data-testid="tweetText">Only continuation</div></article></main>`);
  assert.equal(rootPost.supplied_tweet.replies[0].status_id,"791");
  assert.equal(await page.locator("#batchPanel").isVisible(),false);
  const singleUrl="https://x.com/example/status/801";
  const single=await captureAutomatic(singleUrl,`<main data-testid="primaryColumn"><article data-testid="tweet">
   <a href="/first/status/798"><time datetime="2024-12-30T00:00:00Z">then</time></a>
   <div data-testid="tweetText">Conversation origin</div></article><article data-testid="tweet">
   <a href="/middle/status/799"><time datetime="2024-12-31T00:00:00Z">then</time></a>
   <div data-testid="tweetText">Visible middle…<a data-testid="tweet-text-show-more-link">Show more</a></div></article><article data-testid="tweet">
   <a href="/other/status/800"><time datetime="2025-01-01T00:00:00Z">then</time></a>
   <div data-testid="tweetText">Earlier parent</div></article><article data-testid="tweet">
   <div data-testid="User-Name"><a href="/example">Example</a></div>
   <div role="group"><button data-testid="retweet" disabled>Repost</button></div>
   <a href="/example/status/801"><time datetime="2025-01-02T00:00:00Z">now</time></a>
   <div data-testid="tweetText">Single specimen</div>
   <div role="link" data-href="/writer/status/786"><div data-testid="User-Name"><div dir="ltr">@writer</div></div>
   <div dir="auto" lang="en">Quoted specimen</div>
   <div role="link" data-href="/i/web/status/785"><span>@inner</span><div lang="en">Nested specimen…</div></div></div></article></main>`);
  assert.equal(await page.locator("#batchPanel").isVisible(),false);
  await page.evaluate(()=>sessionStorage.removeItem("tabAccess"));
  assert.deepEqual(single.supplied_tweet.parents.map(p=>p.status_id),["798","799","800"]);
  assert.equal(single.supplied_tweet.quote.text,"Quoted specimen");
  assert.equal(single.reprocess,true);
  assert.equal(single.supplied_tweet.quote.status_id,"786");
  assert.equal(single.supplied_tweet.nested_quotes[0].status_id,"785");
  assert.equal(single.snapshot,undefined);
  const singleNative=home.cli("--collection","biology","library","list").find(x=>x.metadata.source_url===singleUrl);
  assert.equal(single.metadata.title,undefined);
  assert.equal(singleNative.metadata.title,"Single specimen");
  const singleText=fs.readFileSync(path.join(root,"home-library",singleNative.markdown_path),"utf8");
  assert.ok(singleText.includes("/status/786)")&&singleText.includes("/status/785)"));
  assert.doesNotMatch(singleText,/Show more/);
  assert.match(singleText,/Conversation origin[\s\S]*Visible middle…[\s\S]*Earlier parent[\s\S]*Single specimen[\s\S]*Quoting @writer[\s\S]*Quoted specimen/);
  tabUrl="https://x.com/example/status/802";
  fixture='<main data-testid="primaryColumn"><article data-testid="tweet"><div data-testid="User-Name"><span data-testid="icon-lock"></span></div>'+
   '<a href="/example/status/802"><time datetime="2025-01-01T00:00:00Z">now</time></a>'+
   '<div data-testid="tweetText">Batch specimen</div>'+
   '<div role="link" href="/writer/status/784"><div data-testid="User-Name"><a href="/writer">Writer</a></div>'+
   '<div dir="auto" lang="en">Batch quote</div><span>@inner</span><a href="/inner/status/783">then</a><div lang="en">Nested batch…</div></div></article>'+
   '<article data-testid="tweet"><a href="/example/status/803"><time datetime="2025-01-02T00:00:00Z">later</time></a>'+
   '<div data-testid="tweetText">Batch continuation</div></article></main>';
  await article.goto(tabUrl);
  const duplicates=[1,2].map(id=>({...activeTab(),id}));
  const closed=[];
  global.browser.tabs.query=async q=>q.active?[activeTab()]:duplicates.filter(t=>!closed.includes(t.id));
  global.browser.tabs.get=async id=>duplicates.find(t=>t.id===id);
  global.browser.tabs.remove=async id=>{closed.push(id);tabUrl="https://example.org/article";};
  await page.reload();
  await page.locator("#enableBatch").click();
  await page.locator("#batchHint").filter({hasText:"Access declined"}).waitFor();
  assert.equal(await page.locator("#batchAll").isVisible(),false);
  await page.evaluate(()=>{browser.permissions.request=async()=>true;});
  await page.locator("#enableBatch").click();
  const saveBatch=page.getByRole("button",{name:"Save 1 post",exact:true});
  await saveBatch.waitFor();
  assert.equal(await page.locator("#batchScopes,#batchSelected,#batchAll,#batchReview,#batchOptions,#batchReprocess,#batchSingle,#batchRefresh").count(),0);
  assert.equal(await page.locator("#batchPanel,#batchRows").filter({visible:true}).count(),0);
  assert.equal(session.data.tweetPreview.rows[0].tabs.length,2);
  await page.locator("#tags").fill("synthetic");
  await page.getByRole("button",{name:"Save 1 post",exact:true}).click();
  await page.locator("#batchCounts").filter({hasText:"1 saved"}).waitFor({timeout:8000})
    .catch(async e=>{throw Error(await page.locator("#notice").innerText()+" "+await page.locator("#batchResults").innerText(),{cause:e});});
  assert.equal(biologyCaptures.at(-1).items[0].supplied_tweet.text,"Batch specimen");
  assert.equal(biologyCaptures.at(-1).items[0].supplied_tweet.quote.status_id,"784");
  assert.equal(biologyCaptures.at(-1).items[0].supplied_tweet.nested_quotes[0].status_id,"783");
  assert.equal(biologyCaptures.at(-1).items[0].snapshot,undefined);
  const native=home.cli("--collection","biology","library","list").find(x=>x.metadata.source_url===tabUrl);
  assert.ok(native);
  assert.equal(native.metadata.title,"Batch specimen");
  assert.match(fs.readFileSync(path.join(root,"home-library",native.markdown_path),"utf8"),/Batch specimen[\s\S]*Quoting @writer[\s\S]*Batch quote[\s\S]*Batch continuation/);
  // Saving the same two tabs again without changes rechecks the post
  // without creating another document or version.
  const priorCapture=biologyCaptures.at(-1).capture_id;
  await page.locator("#batchDismiss").click();
  await page.evaluate(()=>sessionStorage.setItem("tabAccess","yes"));
  await page.reload();
  await saveBatch.click({timeout:8000});
  await page.locator("#batchCounts").filter({hasText:"1 unchanged"}).waitFor({timeout:8000})
    .catch(async e=>{throw Error(await page.locator("#notice").innerText()+" "+await page.locator("#batchResults").innerText(),{cause:e});});
  assert.notEqual(biologyCaptures.at(-1).capture_id,priorCapture);
  assert.equal(biologyCaptures.at(-1).items[0].reprocess,true);
  assert.equal(home.cli("--collection","biology","library","versions",native.source_id).length,1);
  await page.locator("#batchDismiss").click();
  // A subsequent save with more context creates a revision on that document.
  fixture=fixture.replace("</main>",'<article data-testid="tweet"><a href="/example/status/804">'+
    '<time datetime="2025-01-03T00:00:00Z">later</time></a><div data-testid="tweetText">New continuation</div></article></main>');
  await article.reload();
  await page.reload();
  await saveBatch.waitFor({timeout:8000});
  assert.equal(await saveBatch.isEnabled(),true);
  assert.equal(session.data.tweetPreview.rows[0].saved,true);
  assert.equal(await page.locator("#batchPanel").isVisible(),false);
  assert.equal(await page.locator("#batchRows").isVisible(),false);
  await saveBatch.click();
  await page.locator("#batchCounts").filter({hasText:"1 saved"}).waitFor({timeout:8000})
    .catch(async e=>{throw Error(await page.locator("#notice").innerText()+" "+await page.locator("#batchResults").innerText(),{cause:e});});
  await page.evaluate(()=>sessionStorage.removeItem("tabAccess"));
  assert.notEqual(biologyCaptures.at(-1).capture_id,priorCapture);
  assert.equal(biologyCaptures.at(-1).items[0].reprocess,true);
  const matching=home.cli("--collection","biology","library","list").filter(x=>x.metadata.source_url===tabUrl);
  assert.deepEqual(matching.map(x=>x.source_id),[native.source_id]);
  const versions=home.cli("--collection","biology","library","versions",native.source_id);
  assert.equal(versions.length,2);
  assert.ok(versions.some(v=>!v.is_current&&v.version_id===native.version_id));
  assert.ok(versions.some(v=>v.is_current&&v.version_id===matching[0].version_id));
  const savedPostsView=await browser.newPage({viewport:{width:1280,height:900}});
  await savedPostsView.goto(home.origin+"/#collection=biology&page=library-page");
  await savedPostsView.locator("#library-page .reader-heading select").selectOption("feed");
  for(const [focal,context] of [["Single root",["Only continuation"]],
      ["Single specimen",["Conversation origin","Visible middle…","Earlier parent","Quoted specimen","@inner","Nested specimen…"]],["Batch specimen",["Batch quote","@inner","Nested batch…","Batch continuation","New continuation"]]]){
    const card=savedPostsView.locator("#library-results .library-card").filter({hasText:focal});
    await card.waitFor({timeout:8000});
    assert.equal(await card.locator("h3").first().innerText(),focal);
    const body=await card.locator(".library-source-body").innerText();
    for(const part of context)assert.ok(body.includes(part),body);
  }
  await savedPostsView.close();
  const originalUrl=tabUrl;
  tabUrl="https://example.org/article";
  await page.reload();
  await page.locator("#submit:enabled").waitFor();
  assert.equal(await page.locator("#batchProgress").isVisible(),false);
  assert.equal(local.data.tweetBatch.rows[0].state,"saved");
  tabUrl=originalUrl;
  await page.reload();
  await page.getByRole("button",{name:"Dismiss",exact:true}).waitFor();
  duplicates[1].url="https://example.org/changed";
  await page.getByRole("button",{name:"Close successfully saved tabs"}).click();
  await page.locator("#notice").filter({hasText:"Closed 1 matching"}).waitFor();
  assert.equal(await page.locator("#batchProgress").isVisible(),false);
  assert.deepEqual(closed,[1]);
  global.browser.tabs.query=async()=>[activeTab()];
  global.browser.tabs.get=async()=>activeTab();
  await page.close();
  for(const [command,handling,outcome] of [["save-article","retain","Saved"],["forward-article","forward","Forward queued"]]){
   tabUrl=`https://example.org/${command}`;
   fixture=`<article><p>Direct shortcut ${handling} from the active tab.</p></article>`;
   await article.goto(tabUrl);
   const count=biologyCaptures.length;
   await commandListener(command,activeTab());
   assert.equal(toolbarTitle,`Docsrc · ${outcome} · Home / biology`);
   assert.equal(biologyCaptures.length,count+1);
   const sent=biologyCaptures.at(-1);
   assert.equal(sent.items[0].locator,tabUrl);
   assert.equal(sent.items[0].handling_intent,handling);
   assert.match(sent.items[0].snapshot.content,/^Direct shortcut/);
   assert.deepEqual(sent.context,{tags:[]});
  }
  await article.close();
  assert.deepEqual(errors,[]);
  globalThis.fetch=originalFetch;
  console.log("Built Firefox Capture: direct shortcuts, popup capture, Save & forward and remembered selection passed.");
 }finally{
  if(browser)await browser.close();
  for(const p of children){
   if(p.exitCode===null){p.kill();await Promise.race([once(p,"exit"),new Promise(r=>setTimeout(r,5000))]);if(p.exitCode===null)p.kill("SIGKILL");}
  }
  fs.rmSync(root,{recursive:true,force:true});
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
