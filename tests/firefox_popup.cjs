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
    subscription=delivery.create_subscription(lib,actor,"finance","fixture-tweets","from_now")["id"]
    packet=DocumentPacket(DocumentIdentity("tweet_status","12345"),
        DocumentMetadata("Synthetic reference","https://x.com/fixture/status/12345"),
        b"Fixture tweet",(),"full_text",Provenance("fixture",datetime.now(timezone.utc)))
    transient.admit(lib,actor,"finance",packet,{})
    leased=delivery.pull(lib,subscription)
    event=leased["event"]
    delivery.acknowledge(lib,subscription,event["id"],leased["lease_id"],"b"*32,
        event["event_digest"],event["manifest_digest"])
`,state],{encoding:"utf8",timeout:20000});
  assert.equal(seed.status,0,seed.stderr);
 }
 const process=spawn(python,[...prefix,"serve","--port","0"],{stdio:"ignore"});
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
  let listener;
  let tabUrl="https://example.org/article";
  const ext="moz-extension://fixture/",noop={addListener(){}};
  global.browser={storage:{local,session},runtime:{id:"fixture",getURL:p=>ext+p,sendMessage:async()=>{},onMessage:{addListener:f=>listener=f},onInstalled:noop},
   permissions:{getAll:async()=>({data_collection:DATA_TYPES}),contains:async()=>true,remove:async()=>true,onRemoved:noop},
   menus:{onClicked:noop},tabs:{query:async()=>[{id:1,url:tabUrl,title:"Synthetic reference"}]}};
  await import(pathToFileURL(path.join(dist,"js/background.js")).href);
  const sender={id:"fixture",url:ext+"popup.html"};
  const call=async(type,args={})=>{
   const result=await listener({type,...args},sender);
   if(!result.ok)throw Error(result.error);
   return result.value;
  };
  const connect=(name,origin)=>call("connect",{profile:name,token:"",options:{
   base:origin,development:true,dashboardPath:"/",destination:"",publicDefault:false}});
  let s=await connect("Home",home.origin);const homeId=s.activeProfile;
  s=await call("remember",{profileId:homeId,destination:"finance"});
  s=await connect("Office",office.origin);const officeId=s.activeProfile;
  await call("remember",{profileId:officeId,destination:"history"});
  const originalFetch=globalThis.fetch;
  let pausedDiscovery,pausedLookup,dropReceipt=false,recordTweetDrafts=false;
  const tweetDrafts=[];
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
   const response=await originalFetch(input,init);
   if(String(input)===home.origin+"/api/v2/capabilities"&&response.ok){
    return Response.json({...await response.json(),tweet_captions:true});
   }
   if(dropReceipt&&init?.method==="POST"&&String(input)===home.origin+"/api/v2/collections/biology/captures"&&response.status===202){
    dropReceipt=false;
    await response.body?.cancel();
    throw Error("Fixture lost the save response after commit");
   }
   return response;
  };
  browser=await chromium.launch({headless:true,executablePath:process.env.CAPTURE_TEST_CHROMIUM||undefined,args:["--no-proxy-server"]});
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
  await page.addInitScript(()=>{globalThis.browser={runtime:{sendMessage:message=>globalThis.fixtureMessage(message)}};});
  await page.route("https://extension.fixture/**",route=>{
   const name=new URL(route.request().url()).pathname.slice(1);
   if(!/^(popup\.html|style\.css|ui\.css|icon\.svg|js\/[a-z-]+\.js)$/.test(name))return route.abort();
   const mime=name.endsWith(".js")?"application/javascript":name.endsWith(".css")?"text/css":name.endsWith(".svg")?"image/svg+xml":"text/html";
   return route.fulfill({status:200,contentType:mime,body:fs.readFileSync(path.join(dist,name))});
  });
  const warm=pauseDiscovery();
  await page.goto("https://extension.fixture/popup.html");
  const server=page.getByLabel("Server",{exact:true}),collection=page.getByLabel("Collection",{exact:true});
  await warm.waiting.promise;
  await page.getByRole("button",{name:"Save to library",exact:true}).and(page.locator(":enabled")).waitFor({timeout:5000});
  const positions=await page.evaluate(()=>["submit","tags","note","destinationPanel","captureOptions","sourcePreview"]
   .map(id=>document.getElementById(id).getBoundingClientRect().top));
  assert.equal(positions[0]<60,true);
  assert.deepEqual(positions,[...positions].sort((a,b)=>a-b));
  assert.equal(await page.locator("#note").isVisible(),true);
  await page.locator("#note").fill("Draft while the server is slow");
  await collection.waitFor({state:"visible"});
  const values=()=>collection.locator("option").evaluateAll(opts=>opts.map(o=>o.value));
  assert.deepEqual(await values(),["history","physics"]);
  assert.equal(await collection.inputValue(),"history");
  assert.equal(await server.inputValue(),officeId);
  pausedDiscovery=undefined;warm.release.resolve();
  await server.selectOption(homeId);
  await page.waitForFunction(()=>document.getElementById("destination").value==="finance");
  assert.deepEqual(await values(),["biology","finance"]);
  await collection.selectOption("biology");
  await page.waitForFunction(()=>document.getElementById("submit").disabled===false&&document.getElementById("destination").value==="biology");
  const feed=home.cli("--collection","biology","consumers","create","browser-forward","--backfill","from_now");
  await page.locator("#captureOptions summary").click();
  await page.locator("#mode").selectOption("content");
  await page.locator("#content").fill("Synthetic browser content routed to biology.");
  dropReceipt=true;
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  await page.locator("#notice").filter({hasText:"Check this capture under Pending submissions."}).waitFor();
  await page.reload();
  await page.locator("#pendingPanel").waitFor();
  assert.equal(await page.locator("#pendingDisclosure").getAttribute("open"),null);
  assert.equal(home.cli("--collection","biology","library","list").length,1);
  assert.equal(home.cli("--collection","finance","library","list").length,0);
  assert.equal(office.cli("--collection","history","library","list").length,0);
  assert.equal(home.cli("--collection","biology","consumers","list").items.find(s=>s.id===feed.id).counts.pending??0,0);
  await page.locator("#captureOptions summary").click();
  await page.locator("#mode").selectOption("content");
  await page.locator("#content").fill("Forward only from the browser popup.");
  await page.getByRole("button",{name:"Forward",exact:true}).click();
  await page.locator(".receipt-label").filter({hasText:/^Forward queued$/}).waitFor();
  await page.locator("#pendingDisclosure summary").click();
  await page.getByRole("button",{name:"Check status",exact:true}).click();
  await page.locator(".receipt-label").filter({hasText:"Saved"}).waitFor();
  assert.equal(await page.locator("#pendingPanel").isHidden(),true);
  assert.equal(home.cli("--collection","biology","library","list").length,1);
  assert.equal(home.cli("--collection","biology","consumers","list").items.find(s=>s.id===feed.id).counts.pending,1);
  home.cli("--collection","biology","add","--bookmark","https://example.org/article");
  pausedLookup=Promise.withResolvers();
  await page.reload();
  await page.locator("#captureOptions summary").click();
  await page.locator("#mode").selectOption("bookmark");
  await page.getByRole("button",{name:"Send to staging",exact:true}).click();
  await page.getByText("This item is already saved in the Library. You can still forward it.",{exact:true}).waitFor();
  assert.equal(await page.locator("#pendingPanel").isHidden(),true);
  const lookupGate=pausedLookup;pausedLookup=undefined;lookupGate.resolve();
  await page.getByRole("button",{name:"Save again",exact:true}).waitFor();
  await page.getByRole("button",{name:"Forward again",exact:true}).waitFor();
  assert.match(await page.locator("#captureLookup").textContent(),/Already saved · Forward queued/);
  assert.equal(await page.getByRole("button",{name:"Send to staging",exact:true}).isDisabled(),true);
  await collection.selectOption("finance");
  await page.locator("#captureLookup").waitFor({state:"hidden"});
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isEnabled(),true);
  tabUrl="https://mobile.twitter.com/renamed/status/12345?s=20";
  await page.reload();
  await page.locator("#captureLookup").filter({hasText:/^Already forwarded$/}).waitFor();
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).isEnabled(),true);
  await page.locator("#captureOptions summary").click();
  const media=page.getByLabel("Include images and videos",{exact:true});
  assert.equal(await media.isChecked(),true);
  await page.locator("#mode").selectOption("url");
  const language=page.getByLabel("Video caption language",{exact:true});
  assert.equal(await language.inputValue(),"en");
  recordTweetDrafts=true;
  const saveTweet=page.getByRole("button",{name:"Save to library",exact:true});
  await saveTweet.click();
  await page.locator("#notice").filter({hasText:"Fixture recorded the tweet draft"}).waitFor();
  assert.equal(tweetDrafts[0].tweetCaptionLanguage,"en");
  await language.fill("");
  await saveTweet.click();
  await page.locator("#notice").filter({hasText:"Fixture recorded the tweet draft"}).waitFor();
  assert.equal(tweetDrafts.length,2);
  assert.equal(tweetDrafts[1].tweetCaptionLanguage,undefined);
  recordTweetDrafts=false;
  await media.uncheck();
  await collection.selectOption("biology");
  await page.locator("#captureLookup").filter({hasText:/^No forward recorded$/}).waitFor();
  tabUrl="https://example.org/article";
  await page.reload();
  await page.getByRole("button",{name:"Save again",exact:true}).waitFor();
  await server.selectOption(officeId);
  await page.waitForFunction(()=>document.getElementById("destination").value==="history");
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
  await page.waitForFunction(()=>document.getElementById("destination").value==="history");
  assert.equal(await page.locator("#note").inputValue(),"Draft during first connection");
  await server.selectOption(homeId);
  await page.waitForFunction(()=>document.getElementById("destination").value==="biology");
  const destination=page.locator("#activeDestination");
  assert.equal(await destination.textContent(),home.origin);
  assert.equal(await destination.getAttribute("title"),"Collection ID: biology");
  assert.equal(await server.locator("option:checked").textContent(),"Home");
  const old=home.cli("--collection","biology","library","list").find(item=>item.coverage!=="bookmark");
  const plan=home.cli("--collection","biology","delete",old.source_id,"--plan");
  assert.equal(home.cli("--collection","biology","delete",old.source_id,"--confirm",plan.digest).status,"completed");
  await page.reload();
  await page.locator("#captureOptions summary").click();
  await page.locator("#mode").selectOption("content");
  const deletedText="Synthetic browser content routed to biology.";
  await page.locator("#content").fill(deletedText);
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  await page.locator("#notice").filter({hasText:"Capture submitted."}).waitFor();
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
  const articlePost="https://x.com/alex/status/42", readerUrl="https://x.com/i/article/2134088750091386880";
  tabUrl=articlePost;
  const fixture=fs.readFileSync(path.resolve(__dirname,"../clients/firefox/tests/fixtures/x-article.html"),"utf8");
  const teaser=`<article data-testid="tweet"><a href="${articlePost}"><time>Nov 1</time></a>
   <div data-testid="tweetText">Short preview. <a href="https://t.co/fixture" title="${readerUrl}?s=20">x.com/i/article/…</a></div></article>`;
  await article.route("**/*",route=>{
   const url=route.request().url();
   return url===articlePost||url===readerUrl?route.fulfill({contentType:"text/html",body:url===articlePost?teaser:fixture}):route.abort();
  });
  await article.goto(tabUrl);
  global.browser.tabs.get=async()=>({id:1,url:tabUrl,title:"Alex on X"});
  let navigations=0,articleAccess=true;
  global.browser.tabs.update=async(id,{url,active})=>{
   assert.equal(id,1);assert.equal(url,readerUrl);assert.equal(active,true);
   navigations++;
   articleAccess=false;
   await article.goto(url);
   await article.evaluate(()=>{
    const primary=document.querySelector('[data-testid="primaryColumn"]');
    primary.prepend(primary.querySelector('[data-testid="twitterArticleReadView"]'));
   });
   tabUrl=url;
   return {id,url};
  };
  global.browser.scripting={executeScript:async({func,args,world})=>{
   assert.equal(world,"ISOLATED");
   if(!articleAccess)throw Error("Firefox revoked activeTab on document navigation");
   return [{frameId:0,result:await article.evaluate(`(${func.toString()})(...${JSON.stringify(args)})`)}];
  }};
  await page.reload();
  await page.getByRole("button",{name:"Open X Article",exact:true}).waitFor();
  assert.equal(await page.getByRole("button",{name:"Save to library",exact:true}).count(),0);
  for(const url of ["https://x.com/alex/status/99","https://x.com/i/article/99","https://x.com.evil.example/i/article/2134088750091386880"])
   await assert.rejects(call("openArticle",{tabId:1,page:articlePost,article:url}),/linked X Article changed/);
  assert.equal(navigations,0);
  await page.evaluate(()=>{window.close=()=>{};});
  await page.getByRole("button",{name:"Open X Article",exact:true}).click();
  await article.waitForURL(readerUrl);
  await page.waitForFunction(()=>!document.querySelector("#openArticle").disabled);
  assert.equal(navigations,1);
  assert.ok(!home.cli("--collection","biology","library","list").some(item=>item.metadata.title==="A long-form article"));
  articleAccess=true; // Opening the toolbar popup again on the reader grants access to the new document.
  await page.reload();
  await page.locator("#sourcePreview summary").click();
  await page.locator("#sourceKind").filter({hasText:/^X Article$/}).waitFor();
  await page.locator("#captureOptions summary").click();
  assert.equal(await page.locator("#tweetMediaOption").isHidden(),true);
  await page.getByLabel("Sensitivity",{exact:true}).selectOption("restricted");
  await page.getByRole("button",{name:"Save to library",exact:true}).click();
  await page.locator("#notice").filter({hasText:"Capture submitted."}).waitFor();
  assert.equal(navigations,1);
  const fullArticle=home.cli("--collection","biology","library","list").find(item=>item.metadata.title==="A long-form article");
  assert.ok(fullArticle);
  assert.equal(fullArticle.metadata.source_url,readerUrl);
  const note=fs.readFileSync(path.join(root,"home-library",fullArticle.markdown_path),"utf8");
  assert.match(note,/First visible article paragraph[\\]?\./);
  assert.match(note,/Last visible article paragraph[\\]?\./);
  assert.match(note,/https:\/\/pbs\.twimg\.com\/media\/FIXTUREbody\.png/);
  assert.doesNotMatch(note,/Short preview|Another reader|Unrelated article/);
  await article.close();
  assert.deepEqual(errors,[]);
  globalThis.fetch=originalFetch;
  console.log("Built capture popup: two real servers, saved and forward-only routing, and remembered collection selection passed.");
 }finally{
  if(browser)await browser.close();
  for(const p of children){
   if(p.exitCode===null){p.kill();await Promise.race([once(p,"exit"),new Promise(r=>setTimeout(r,5000))]);if(p.exitCode===null)p.kill("SIGKILL");}
  }
  fs.rmSync(root,{recursive:true,force:true});
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
