import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {setTimeout as delay} from 'node:timers/promises';
import {makeMock,TOKEN,SECOND_TOKEN} from './mock-server.mjs';
import {DATA_TYPES} from '../dist/js/contracts.js';
import {locatorObservation} from '../dist/js/extraction.js';

function area(){
 const data={};
 return {data,get:async k=>Object.fromEntries((k===null?Object.keys(data):Array.isArray(k)?k:[k]).filter(key=>key in data).map(key=>[key,structuredClone(data[key])])),
  set:async v=>Object.assign(data,structuredClone(v)),
  remove:async k=>{for(const key of Array.isArray(k)?k:[k])delete data[key];},
  clear:async()=>{for(const key of Object.keys(data))delete data[key];}};
}
const local=area(),session=area();let listener,tabRemoved,commandListener,menuListener,activeTab,revoked=false;
const noop={addListener(){}},ext='moz-extension://test/';
const version=JSON.parse(readFileSync(new URL('../dist/manifest.json',import.meta.url),'utf8')).version;
const titles=new Map();
const olderId=crypto.randomUUID();
const olderCapture={id:olderId,profileId:crypto.randomUUID(),base:'http://127.0.0.1:8765',binding:'fixture-binding',
 destination:'biology',body:'{"items":[{"locator":"https://example.org/older","bookmark_on_save":true}]}',requestDigest:'fixture-digest',
 attempts:1,nextAt:0,blocked:true,message:'Earlier version pending'};
local.data.pending=structuredClone(olderCapture);
globalThis.matchMedia=()=>({matches:false});
globalThis.browser={storage:{local,session},runtime:{id:'test',getManifest:()=>({version}),getURL:p=>ext+p,sendMessage:async()=>{},onMessage:{addListener:f=>listener=f},onInstalled:noop},
 action:{setTitle:async ({tabId,title})=>{titles.set(tabId,title);},setBadgeText:async()=>{},setIcon:async()=>{}},
 commands:{onCommand:{addListener:f=>commandListener=f}},
 tabs:{query:async()=>activeTab?[activeTab]:[],get:async()=>activeTab,onRemoved:{addListener:f=>tabRemoved=f}},
 permissions:{getAll:async()=>({data_collection:DATA_TYPES}),contains:async()=>!revoked,remove:async()=>true,onRemoved:noop},menus:{onClicked:{addListener:f=>menuListener=f}}};
await import('../dist/js/background.js');
const sender={id:'test',url:ext+'popup.html'};
async function msg(type,args={}){const r=await listener({type,...args},sender);if(!r.ok)throw Error(r.error);return r.value;}
async function fixture(t,opts={}){const m=makeMock(opts);await new Promise(r=>m.server.listen(0,'127.0.0.1',r));t.after(()=>{m.server.closeAllConnections();m.server.close();});return m;}
const options=m=>({base:'http://127.0.0.1:'+m.server.address().port,development:true,dashboardPath:'/',destination:'',publicDefault:false});
const connect=(m,profile,token='',profileId='')=>msg('saveServer',{profile,options:options(m),token,profileId});
const select=(s,destination)=>msg('remember',{profileId:s.activeProfile,destination});
const draft=(s,key=crypto.randomUUID(),extra={})=>({clientKey:key,destination:s.options.destination,mode:'bookmark',sensitivity:'unknown',
 acquisition:'none',note:'  Private retry reason Ω\n ',tags:[],confidence:'low',rationale:'synthetic assessment',handling:'stage',
 observation:locatorObservation('https://example.org/article'),confirmed:true,...extra});
const send=(s,d=draft(s))=>msg('submit',{draft:d,profileId:s.activeProfile,viewBinding:s.viewBinding});
const refresh=s=>msg('refresh',{profileId:s.activeProfile,viewBinding:s.viewBinding});
const collections=s=>s.capabilities?.destinations.map(d=>d.id)??[];
const clean=()=>msg('disconnect',{discard:true,clear:true});
const savedPending=id=>local.data['pending:'+id];

test('Closing a tab removes only its unsubmitted capture drafts',async()=>{
 await session.set({'capture-draft:1:home':{note:'one'},'capture-draft:1:office':{note:'two'},
  'capture-draft:1:home:author:example':{reason:'author edit'},'capture-draft:12:home':{note:'keep'}});
 tabRemoved(1);
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(session.data['capture-draft:1:home'],undefined);
 assert.equal(session.data['capture-draft:1:office'],undefined);
 assert.equal(session.data['capture-draft:1:home:author:example'],undefined);
 assert.equal(session.data['capture-draft:12:home'].note,'keep');
});

test('Updating preserves the previous pending request byte for byte',async()=>{
 const view=await msg('popupState');
 assert.equal(view.pendingCaptures[0].id,olderId);
 assert.deepEqual(savedPending(olderId),olderCapture);
 assert.equal(local.data.pending,undefined);
 await clean();
});

test('Shortcuts submit the active article directly and preserve a lost receipt for exact retry',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology','finance']});
 m.controls.compatibility.forward=true;
 const view=await select(await connect(m,'Home'),'biology');
 const article={id:9,url:'https://example.org/article'};
 activeTab=article;
 browser.scripting={executeScript:async ({args:[url]})=>[{frameId:0,result:{url,privateSignals:false,
  observed_at:'2026-12-06T06:30:00Z',text:'Visible article body',scope:'article_extract'}}]};
 const draftKey=`capture-draft:${article.id}:${view.viewBinding}`;
 await session.set({[draftKey]:{note:'Unsent private note',tags:'draft-tag'}});
 await session.remove('live:'+view.activeProfile);
 m.controls.loseNext=true;

 await commandListener('save-article',article);
 await commandListener('forward-article',article);
 const bodies=m.requests.map(r=>JSON.parse(r.body));
 assert.deepEqual(bodies.map(b=>b.items[0].handling_intent),['retain','forward']);
 for(const sent of bodies){
  assert.equal(sent.requested_destination,'biology');
  assert.equal(sent.items[0].locator,article.url);
  assert.equal(sent.items[0].snapshot.content,'Visible article body');
  assert.deepEqual(sent.context,{tags:[]});
 }
 assert.deepEqual(session.data[draftKey],{note:'Unsent private note',tags:'draft-tag'});
 const [pending]= (await msg('popupState')).pendingCaptures;
 assert.equal(pending.id,bodies[0].capture_id);
 assert.equal(savedPending(pending.id).body,m.requests[0].body);
 await msg('checkPending',{id:pending.id});
 assert.deepEqual((await msg('popupState')).pendingCaptures,[]);
});

test('Container defaults isolate shortcuts, temporary overrides and unavailable servers',async t=>{
 await clean();
 const home=await fixture(t,{trusted:true,collections:['biology','finance']});
 const office=await fixture(t,{trusted:true,collections:['history']});
 home.controls.compatibility.forward=true;
 const article={id:7,url:'https://example.org/article',cookieStoreId:'firefox-container-4'};
 activeTab=article;
 browser.scripting={executeScript:async ({args:[url]})=>[{frameId:0,result:{url,privateSignals:false,
  observed_at:'2026-12-06T06:30:00Z',text:'Visible article body',scope:'article_extract'}}]};
 const view=await select(await connect(home,'Home'),'biology');
 const profileId=view.activeProfile;
 const mapped=await msg('mapContainer',{route:await msg('openRoute'),profileId,viewBinding:view.viewBinding});
 const global=await connect(office,'Office');
 const popup=new Promise(resolve=>{browser.tabs.create=async({url})=>resolve(new URL(url).hash.slice(1));});
 menuListener({menuItemId:'capture-link',linkUrl:'https://example.org/link'},article);
 const context=await popup;
 activeTab={id:8,cookieStoreId:'firefox-default'};
 const route=await msg('openRoute',{context});
 assert.equal((await msg('popupState',{route})).options.destination,'biology');
 assert.equal((await msg('target',{context,route})).url,'https://example.org/link');
 assert.equal((await msg('popupState',{route:await msg('openRoute')})).options.destination,'history');
 activeTab=article;
 const once=await msg('remember',{route:mapped.route,profileId,destination:'finance'});
 const result=await msg('submit',{route:once.route,profileId,viewBinding:once.viewBinding,draft:draft(once)});
 assert.equal(result.last.destination,'finance');
 assert.equal((await msg('popupState')).activeProfile,global.activeProfile);
 const changed=await msg('switchProfile',{route:once.route,id:global.activeProfile});
 assert.equal(changed.options.destination,'history');
 for(const command of ['save-article','forward-article'])await commandListener(command,article);
 assert.deepEqual(home.requests.map(r=>JSON.parse(r.body).requested_destination),['finance','biology','biology']);
 const reopened=await msg('popupState',{route:await msg('openRoute')});
 assert.equal(reopened.options.destination,'biology');
 await msg('removeProfile',{id:profileId});
 await commandListener('save-article',article);
 assert.equal(office.requests.length,0);
 assert.equal((await msg('popupState',{route:await msg('openRoute')})).connected,false);
 await msg('removeMapping',{revision:mapped.route.mapping.revision});
 await assert.rejects(msg('popupState',{route:once.route}),/default changed/);
 await commandListener('save-article',article);
 assert.equal(office.requests.length,1);
});

test('Substack Save rechecks access and never downgrades an unavailable page to URL retrieval',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 await select(await connect(m,'Home'),'biology');
 activeTab={id:9,url:'https://study.substack.com/p/outlook'};
 let unavailable=false,late=false;
 browser.scripting={executeScript:async ({args:[url,mode]})=>{
  if(unavailable)throw Error('injection unavailable');
  return [{frameId:0,result:{url,substackPost:true,privateSignals:mode!=='metadata'||!late,
   observed_at:'2026-12-06T06:30:00Z',...(mode==='metadata'?{}:{text:'## Analysis',scope:'article_extract'})}}];
 }};
 await commandListener('forward-article',activeTab);
 assert.match(titles.get(9),/may be private/i);
 await commandListener('save-article',activeTab);
 late=true;
 await commandListener('save-article',activeTab);
 unavailable=true;
 await commandListener('save-article',activeTab);
 assert.match(titles.get(9),/injection unavailable/i);
 assert.equal(m.requests.length,2);
 for(const request of m.requests){
  const {sensitivity,items:[item]}=JSON.parse(request.body);
  assert.equal(sensitivity,'restricted');
  assert.equal(item.capture_intent,'page');
  assert.equal(item.acquisition_policy,'none');
  assert.equal(item.snapshot.content,'## Analysis');
 }
});

test('Shortcut rejects a changed tab, changed collection, incompatible server and private page',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology','finance']});
 const view=await select(await connect(m,'Home'),'biology');
 const article={id:9,url:'https://example.org/article'};
 activeTab={...article,url:'https://example.org/next'};
 await commandListener('save-article',article);
 assert.match(titles.get(9),/tab changed/i);

 activeTab=article;
 browser.scripting={executeScript:async ({args:[url]})=>[{frameId:0,result:{url,privateSignals:true}}]};
 await commandListener('save-article',article);
 assert.match(titles.get(9),/may be private/i);
 browser.scripting={executeScript:async ({args:[url,mode]})=>{
  if(mode==='auto') await select(view,'finance');
  return [{frameId:0,result:{url,privateSignals:false,observed_at:'2026-12-06T06:30:00Z',
   text:'Visible article body',scope:'article_extract'}}];
 }};
 await commandListener('save-article',article);
 assert.match(titles.get(9),/destination changed/i);

 m.controls.compatibility.capture_contract_revision=3;
 await commandListener('save-article',article);
 assert.match(titles.get(9),/update the Docsrc Firefox add-on/i);
 await commandListener('save-article',{...article,incognito:true});
 assert.equal(m.requests.length,0);
 assert.deepEqual((await msg('popupState')).pendingCaptures,[]);
});

test('Compatibility checks block both directions and keep exact pending bytes if the server changes after discovery',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['reference']});
 const profile=await connect(m,'Home');
 assert.equal(profile.compatibility.serverVersion,'docsrc 0.1.0 (fixture)');
 for(const [revision,update] of [[1,'server'],[3,'extension']]){
  m.controls.compatibility.capture_contract_revision=revision;
  const view=await msg('refreshConnection',{profileId:profile.activeProfile});
  assert.equal(view.connected,false);
  assert.equal(view.compatibility.update,update);
  assert.equal(view.compatibility.serverRevision,revision);
  assert.equal((await msg('popupState')).compatibility.update,update);
  await assert.rejects(send(profile),/authorized collection/);
 }
 assert.equal(m.requests.length,0);
 m.controls.compatibility.capture_contract_revision=2;
 const view=await msg('refreshConnection',{profileId:profile.activeProfile});
 assert.equal(view.connected,true);
 assert.equal(view.compatibility.update,undefined);
 m.controls.compatibility.capture_contract_revision=3;
 const entry=draft(view);
 const result=await send(view,entry);
 assert.equal(result.compatibility.update,'extension');
 assert.match(result.statusMessage,/Update the Docsrc Firefox add-on.*Server docsrc 0\.1\.0.*Replay blocked/);
 assert.ok(result.statusMessage.includes('Firefox add-on '+version));
 assert.equal(result.pendingCaptures[0].blocked,true);
 assert.equal(savedPending(entry.clientKey).body,m.requests[0].body);
 assert.equal(m.requests[0].headers['x-docsrc-capture-contract'],'2');
 assert.equal(m.records.size,0);
});

test('An older server can accept supported captures but cannot receive forwarded context',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['reference']});
 m.controls.compatibility={forward:true,capture_user_context:false};
 const view=await connect(m,'Older server');
 assert.equal(view.connected,true);
 assert.equal(view.compatibility.serverVersion,undefined);
 assert.equal(view.compatibility.serverRevision,undefined);
 await assert.rejects(send(view,draft(view,undefined,{handling:'forward'})),/Update Docsrc to forward User context/);
 assert.equal(m.requests.length,0);
 m.controls.nextStatus=422;
 const result=await send(view);
 assert.match(result.statusMessage,/does not report capture compatibility.*Update and restart Docsrc.*Server version unavailable/);
 assert.equal(result.pendingCaptures[0].blocked,true);
});

test('A slow capture exposes verified phase history and elapsed time to a reopened popup', {timeout:10000},async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['reference']});
 let release, phase='captions', observedBinding;
 const held=new Promise(resolve=>{release=resolve;});
 m.controls.beforeSubmit=()=>held;
 m.controls.capturePhase=binding=>{observedBinding=binding;return phase;};
 const view=await connect(m,'Home');
 const entry=draft(view,undefined,{handling:'retain',mode:'url',sensitivity:'public',acquisition:'server_if_allowed',
  observation:locatorObservation('https://x.com/fixture/status/42')});
 const result=send(view,entry);
 async function expectPhase(message){
  const deadline=Date.now()+4000;
  while(Date.now()<deadline){
   const item=(await msg('popupState')).pendingCaptures.find(p=>p.id===entry.clientKey);
   if(item?.message===message){
    assert.equal(item.working,true);assert.equal(item.operation,'Save');
    return item.progress;
   }
   await delay(20);
  }
  assert.fail('Missing current phase '+message);
 }
 try{
  const first=await expectPhase('Looking for captions…');
  assert.equal(first.phase,'captions');
  assert.deepEqual(first.phases,['captions']);
  assert.ok(first.startedAt<=Date.now());
  assert.equal(observedBinding,createHash('sha256').update(m.requests[0].body).digest('hex'));
  const retrieval=['acquiring','captions','media','preparing_audio','transcribing'];
  phase={phase:'transcribing',phases:retrieval};
  assert.deepEqual(await expectPhase('Transcribing with Whisper…'),{...first,...phase});
  phase={phase:'saving',phases:[...retrieval,'saving']};
  assert.deepEqual(await expectPhase('Saving to library…'),{...first,...phase});
 }finally{release();}
 assert.equal((await result).completedCapture,entry.clientKey);
 assert.deepEqual((await msg('popupState')).pendingCaptures,[]);
 assert.equal(m.requests.length,1);
});

test('Server-dependent collections, remembered choice per server and explicit first choice',async t=>{
 await clean();
 const home=await fixture(t,{trusted:true,collections:['biology','finance']});
 const office=await fixture(t,{trusted:true,collections:['history','physics']});
 let s=await connect(home,'Home');const homeId=s.activeProfile;
 assert.deepEqual(collections(s),['biology','finance']);
 assert.equal(s.options.destination,'');assert.equal(s.viewBinding,undefined);
 await assert.rejects(send(s),/Choose an authorized collection/);
 s=await select(s,'finance');assert.equal(s.options.destination,'finance');
 const old=s;const result=await send(s);
 assert.equal(result.last.destination,'finance');assert.equal(home.requests[0].path,'/api/v2/collections/finance/captures');
 assert.equal(home.requests[0].headers.authorization,undefined);
 assert.equal(home.requests[0].headers['x-docsrc-installation'],s.options.installationId);
 s=await connect(office,'Office');const officeId=s.activeProfile;
 assert.deepEqual(collections(s),['history','physics']);assert.equal(s.options.destination,'');
 await assert.rejects(select(s,'finance'),/not authorized/);
 s=await select(s,'history');
 await assert.rejects(send(old),/Destination changed/);
 s=await send(s);assert.equal(s.last.destination,'history');
 s=await msg('switchProfile',{id:homeId});assert.equal(s.options.destination,'finance');assert.equal(s.last.destination,'finance');
 s=await select(s,'biology');assert.deepEqual(s.recent,[]);await send(s);
 s=await msg('switchProfile',{id:officeId});assert.equal(s.options.destination,'history');
 // Simulate full browser restart: persisted settings survive; trust needs no token.
 await session.clear();
 s=await msg('state');assert.equal(s.options.destination,'history');assert.equal(s.connected,true);
 s=await msg('switchProfile',{id:homeId});assert.equal(s.options.destination,'biology');assert.deepEqual(collections(s),['biology','finance']);
 // Discovery is fresh. A removed remembered collection cannot silently retarget.
 home.controls.collections=['finance','chemistry'];
 s=await msg('state');assert.deepEqual(collections(s),['chemistry','finance']);assert.equal(s.options.destination,'');
 await assert.rejects(send(s),/Choose an authorized collection/);
 s=await select(s,'chemistry');assert.equal(s.options.destination,'chemistry');
 await clean();
});

test('A new collection reveals display names and keeps the remembered collection ID',async t=>{
 await clean();
 const finance='22222222-3333-4444-8888-999999999999';
 const m=await fixture(t,{trusted:true,collections:[finance]});
 m.controls.collectionNames={[finance]:'Finance Library'};
 const before=await connect(m,'Research Server');
 assert.equal(before.options.destination,finance);
 m.controls.collections.push('health');
 const after=await msg('state');
 assert.deepEqual(after.capabilities.destinations.map(({id,label})=>[id,label]),[[finance,'Finance Library'],['health','health']]);
 assert.equal(after.profiles[0].label,'Research Server');
 assert.equal(after.options.destination,finance);
 assert.equal(after.viewBinding,before.viewBinding);
 assert.equal((await send(after)).last.destination,finance);
 assert.equal(m.requests[0].path,'/api/v2/collections/'+finance+'/captures');
 await clean();
});

test('One server with several independent scoped capture tokens',async t=>{
 await clean();
 const m=await fixture(t,{collections:['biology','finance','private'],tokens:{
  [TOKEN]:{principal:'capture-bio',collection:'biology'},[SECOND_TOKEN]:{principal:'capture-fin',collection:'finance'}
 }});
 let s=await connect(m,'Secure',TOKEN);const id=s.activeProfile;
 assert.deepEqual(collections(s),['biology']);assert.equal(s.options.destination,'biology');
 s=await connect(m,'Secure',SECOND_TOKEN,s.activeProfile);
 assert.equal(s.activeProfile,id);assert.equal(s.profiles.length,1);assert.deepEqual(collections(s),['biology','finance']);
 assert.equal(s.options.destination,'biology');
 await send(s);
 s=await select(s,'finance');await send(s);
 assert.equal(m.requests[0].headers.authorization,'Bearer '+TOKEN);
 assert.equal(m.requests[1].headers.authorization,'Bearer '+SECOND_TOKEN);
 assert.equal(m.requests[1].headers['x-docsrc-principal'],'capture-fin');
 assert.ok(!JSON.stringify(local.data).includes(TOKEN));assert.ok(!JSON.stringify(local.data).includes(SECOND_TOKEN));
 await session.clear();s=await msg('state');assert.equal(s.connected,false);
 // Re-entering the other collection token must not silently change the saved choice.
 s=await connect(m,'Secure',TOKEN,s.activeProfile);assert.equal(s.options.destination,'');assert.deepEqual(collections(s),['biology']);
 s=await connect(m,'Secure',SECOND_TOKEN,s.activeProfile);assert.equal(s.options.destination,'finance');
 await clean();
});

test('Renaming and editing the dashboard path preserve receipts, grants and pending request bytes offline',async t=>{
 await clean();
 const m=await fixture(t,{collections:['biology','finance'],tokens:{
  [TOKEN]:{principal:'capture-bio',collection:'biology'},[SECOND_TOKEN]:{principal:'capture-fin',collection:'finance'}
 }});
 let s=await connect(m,'finance',TOKEN);
 const id=s.activeProfile;
 s=await connect(m,'finance',SECOND_TOKEN,id);
 s=await send(s);
 const receipt=s.last.id;
 const savedBinding=s.viewBinding;
 const key=crypto.randomUUID();
 m.controls.loseNext=true;
 await send(s,draft(s,key));
 const pending=structuredClone(savedPending(key));
 const checks=m.discoveries.length;
 m.controls.capabilityStatus=503;
 s=await msg('saveServer',{profileId:id,profile:'Home server',token:'',options:{...options(m),dashboardPath:'/workspace'}});
 assert.equal(m.discoveries.length,checks);
 assert.equal(s.activeProfile,id);
 assert.equal(s.profiles[0].label,'Home server');
 assert.equal(s.options.destination,'biology');
 assert.equal(s.viewBinding,savedBinding);
 assert.equal(s.dashboard,options(m).base+'/workspace#collection=biology');
 assert.equal(s.last.id,receipt);
 assert.deepEqual(collections(s),['biology','finance']);
 assert.deepEqual(savedPending(key),pending);
 await msg('checkPending',{id:key});
 assert.equal(savedPending(key),undefined);
 await clean();
});

test('A verified address change keeps history and reuses only explicitly entered tokens',async t=>{
 await clean();
 const tokens={
  [TOKEN]:{principal:'capture-bio',collection:'biology'},[SECOND_TOKEN]:{principal:'capture-fin',collection:'finance'}
 };
 const original=await fixture(t,{collections:['biology','finance'],tokens});
 const moved=await fixture(t,{collections:['biology','finance'],tokens,installationId:original.controls.installationId});
 const unrelated=await fixture(t,{collections:['biology','finance'],tokens});
 let s=await connect(original,'Server',TOKEN);
 const id=s.activeProfile;
 s=await connect(original,'Server',SECOND_TOKEN,id);
 s=await send(s);
 const biologyReceipt=s.last.id;
 s=await select(s,'finance');
 s=await send(s);
 const financeReceipt=s.last.id;
 for(const [key,record] of original.records)moved.records.set(key,record);
 await assert.rejects(connect(unrelated,'Server',TOKEN,id),/different Docsrc installation/);
 await assert.rejects(connect(moved,'Server','',id),/Enter a capture token/);
 assert.equal((await msg('popupState')).options.base,options(original).base);
 s=await connect(moved,'Renamed server',TOKEN,id);
 assert.equal(s.activeProfile,id);
 assert.equal(s.options.destination,'');
 assert.deepEqual(collections(s),['biology']);
 assert.deepEqual(moved.discoveries.map(d=>d.principal),['capture-bio']);
 s=await select(s,'biology');
 assert.equal(s.last.id,biologyReceipt);
 s=await refresh(s);
 assert.equal(s.last.stale,false);
 s=await connect(moved,'Renamed server',SECOND_TOKEN,id);
 s=await select(s,'finance');
 assert.equal(s.last.id,financeReceipt);
 await clean();
});

test('Durable lost-response retry across restart, original server and collection fences',async t=>{
 await clean();
 const first=await fixture(t,{trusted:true,collections:['biology','finance']});
 const other=await fixture(t,{trusted:true,collections:['biology']});
 let s=await connect(other,'Other');const otherId=s.activeProfile;
 s=await connect(first,'First');s=await select(s,'biology');
 const key=crypto.randomUUID(),d=draft(s,key);
 assert.equal(listener({type:'state'},{id:'test',url:'https://example.org'}),undefined);
 first.controls.loseNext=true;
 s=await send(s,d);
 assert.deepEqual(s.pendingCaptures.map(p=>p.id),[key]);assert.equal(first.records.size,1);
 const frozen=savedPending(key);
 assert.equal(JSON.parse(frozen.body).context.user_note,d.note);
 assert.ok(!JSON.stringify(local.data).includes(TOKEN));
 s=await send(s,draft(s,crypto.randomUUID(),{note:'Another biology capture'}));
 assert.equal(s.pendingCaptures.length,1);
 first.controls.nextStatus=409;
 s=await select(s,'finance');
 const failed=await send(s);
 const otherPending=failed.pendingCaptures.find(x=>x.id!==key);
 assert.ok(otherPending.blocked);
 await assert.rejects(connect(other,'First','',failed.activeProfile),/pending submissions/);
 s=await msg('switchProfile',{id:otherId});
 s=await send(s);
 assert.equal(s.pendingCaptures.length,2);
 await session.clear();
 s=await msg('switchProfile',{id:failed.activeProfile});assert.equal(s.options.destination,'finance');
 assert.equal(savedPending(key).body,frozen.body);
 savedPending(key).nextAt=0;
 s=await msg('retry',{id:key});assert.equal(s.completedCapture,key);
 assert.equal(s.options.destination,'finance');assert.deepEqual(s.pendingCaptures.map(p=>p.id),[otherPending.id]);
 assert.equal(first.requests.length,3);assert.equal(other.requests.length,1);
 assert.equal(savedPending(key),undefined);assert.equal(savedPending(otherPending.id).destination,'finance');
 s=await select(s,'biology');
 await send(s,d);assert.equal(first.requests.length,3);
 await assert.rejects(send(s,{...d,note:'changed'}),/key conflict/);
 s=await msg('discard',{id:otherPending.id,confirmed:true});
 assert.deepEqual(s.pendingCaptures,[]);
 await clean();
});

test('Pending credential must be re-entered after restart; no wrong-principal fallback',async t=>{
 await clean();
 const m=await fixture(t,{collections:['biology','finance'],tokens:{
  [TOKEN]:{principal:'capture-bio',collection:'biology'},[SECOND_TOKEN]:{principal:'capture-fin',collection:'finance'}
 }});
 let s=await connect(m,'Secure',TOKEN);
 m.controls.loseNext=true;s=await send(s);
 const key=s.pendingCaptures[0].id;
 await session.clear();s=await msg('state');
 assert.equal(s.connected,false);assert.equal(s.pendingCaptures[0].id,key);
 s=await connect(m,'Secure',SECOND_TOKEN,s.activeProfile);
 s=await select(s,'finance');await send(s);
 await assert.rejects(msg('checkPending',{id:key}),/original server and collection/);
 s=await connect(m,'Secure',TOKEN,s.activeProfile);
 savedPending(key).nextAt=0;s=await msg('retry',{id:key});
 assert.deepEqual(s.pendingCaptures,[]);assert.equal(s.options.destination,'finance');assert.equal(m.requests.length,2);
 await clean();
});

test('A blocked capture can verify the exact receipt without resending',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 const s=await connect(m,'Capture status');
 m.controls.loseNext=true;
 const pending=await send(s),id=pending.pendingCaptures[0].id;
 savedPending(id).blocked=true;
 const recorded=m.records.get(id),original=recorded.body;
 recorded.body=original+' ';
 await assert.rejects(msg('checkPending',{id}),/different request/);
 assert.equal(m.requests.length,1);
 assert.ok(savedPending(id));
 recorded.body=original;
 recorded.receipt.items[0].processing_state='needs_reconciliation';
 const unresolved=await msg('checkPending',{id});
 assert.match(unresolved.statusMessage,/no confirmed result/);
 assert.equal(unresolved.pendingCaptures[0].id,id);
 recorded.receipt.items[0].processing_state='needs_review';
 const settled=await msg('checkPending',{id});
 assert.deepEqual(settled.pendingCaptures,[]);
 assert.equal(settled.last.id,id);
 assert.equal(settled.last.outcome.label,'Staged');
 assert.equal(settled.statusMessage,'Staged.');
 assert.equal(m.requests.length,1);
 await clean();
});

test('Checking an unfinished forward enables only exact retry after Docsrc confirms it is idle',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 m.controls.compatibility.forward=true;
 const view=await connect(m,'Capture status');
 m.controls.captureRetryError={status:422,code:'capture_source_unavailable',detail:'Docsrc could not retrieve this X post.'};
 let result=await send(view,draft(view,crypto.randomUUID(),{handling:'forward',note:''}));
 const [entry]=result.pendingCaptures,id=entry.id;
 assert.equal(entry.blocked,true);
 const {body,receipt}=m.records.get(id),item=receipt.items[0];
 Object.assign(item,{processing_state:'needs_reconciliation',reason_code:'capture_in_progress',
   reference_state:'vault_not_applicable',disposition:'forwarded'});
 result=await msg('checkPending',{id});
 assert.match(result.statusMessage,/still processing this forward/);
 assert.equal(result.pendingCaptures[0].blocked,true);
 assert.equal(m.requests.length,1);

 Object.assign(item,{reason_code:'not_finalized',retryable:true});
 result=await msg('checkPending',{id});
 assert.match(result.statusMessage,/Retry same request/);
 assert.equal(result.pendingCaptures[0].blocked,false);
 assert.equal(m.requests.length,1);
 savedPending(id).nextAt=0;
 delete m.controls.captureRetryError;
 m.controls.beforeSubmit=()=>Object.assign(item,{processing_state:'registered',reason_code:null,retryable:false,
   source_version_id:crypto.randomUUID(),delivery_state:'pending'});
 result=await msg('retry',{id});
 assert.equal(m.requests.length,2);
 assert.equal(m.requests[1].body,body);
 assert.equal(result.last.outcome.label,'Forward queued');
 assert.equal(result.statusMessage,'Forward queued.');
 assert.deepEqual(result.pendingCaptures,[]);
 await clean();
});

test('An explicit forwarding capacity error remains visible after checking status',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 m.controls.compatibility.forward=true;
 const view=await connect(m,'Capture status');
 const detail='Waiting for consumer is full. Route waiting forwards in Consumers.';
 m.controls.captureRetryError={status:429,code:'waiting_capacity_exceeded',detail};
 let result=await send(view,draft(view,crypto.randomUUID(),{handling:'forward',note:''}));
 assert.ok(result.statusMessage.includes(detail));
 const [{id}]=result.pendingCaptures;
 Object.assign(m.records.get(id).receipt.items[0],{processing_state:'needs_reconciliation',reason_code:'not_finalized',
   disposition:'forwarded',reference_state:'vault_not_applicable',retryable:true});
 result=await msg('checkPending',{id});
 assert.match(result.statusMessage,/Waiting for consumer is full.*Retry same request/);
 assert.equal(result.pendingCaptures[0].blocked,false);
 assert.equal(m.requests.length,1);
 await clean();
});

test('A confirmed save rejection explains the blocker and leaves the popup usable',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 const s=await connect(m,'Save failure');
 m.controls.captureRejection='The Library version history location is occupied.';
 const request=draft(s,crypto.randomUUID(),{handling:'retain',sensitivity:'public'});
 const rejected=await send(s,request);
 assert.equal(rejected.submissionError,m.controls.captureRejection);
 assert.deepEqual(rejected.pendingCaptures,[]);
 const reopened=await refresh(await msg('popupState'));
 assert.equal(reopened.last.id,request.clientKey);
 assert.equal(reopened.last.outcome.label,'Failed');
 assert.equal(reopened.last.outcome.detail,'Save · '+m.controls.captureRejection);
 assert.equal(reopened.last.stale,false);
 assert.equal(savedPending(request.clientKey),undefined);
 assert.doesNotMatch(JSON.stringify(session.data),/Private retry reason|synthetic assessment|example.org\/article/);
 assert.equal((await send(s,request)).submissionError,m.controls.captureRejection);
 assert.equal(m.statusRequests.length,0);
 assert.equal(m.requests.length,1);
 m.controls.captureRejection=undefined;
 const next=await send(s,draft(s,crypto.randomUUID(),{handling:'retain',sensitivity:'public'}));
 assert.equal(next.last.outcome.label,'Submitted');
 const mixed=await refresh(next);
 assert.deepEqual(mixed.recent.map(e=>e.outcome.label),['Submitted','Failed']);
 assert.equal(m.statusRequests.length,1);
 await clean();
});

test('A stalled save does not hold up another submission', {timeout:5000},async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 const s=await connect(m,'Independent saves');
 const key=crypto.randomUUID(),firstRequest=Promise.withResolvers(),release=Promise.withResolvers();
 m.controls.beforeSubmit=body=>{
  if(JSON.parse(body).capture_id===key){firstRequest.resolve();return release.promise;}
 };
 t.after(()=>release.resolve());
 const stalled=send(s,draft(s,key));
 await firstRequest.promise;
 assert.equal((await msg('popupState')).pendingCaptures[0].working,true);
 const done=await send(s);
 assert.equal(done.last.outcome.label,'Staged');
 assert.deepEqual(done.pendingCaptures.map(p=>p.id),[key]);
 release.resolve();
 assert.deepEqual((await stalled).pendingCaptures,[]);
 await clean();
});

test('Recent receipt status remains bounded, scoped and stale-safe',async t=>{
 await clean();
 const m=await fixture(t,{collections:['biology']});
 let s=await connect(m,'Fixture',TOKEN);
 const keys=[],drafts=[];
 for(let n=0;n<6;n++){
  const key=crypto.randomUUID();keys.push(key);drafts.push(draft(s,key,{sensitivity:'public',handling:'retain'}));
  s=await send(s,drafts.at(-1));assert.equal(s.last.outcome.label,'Submitted');
 }
 assert.equal(s.recent.length,5);
 const latest=m.records.get(keys.at(-1)).receipt.items[0];
 latest.processing_state='leased';s=await refresh(s);assert.equal(s.last.outcome.label,'Processing');assert.equal(m.statusRequests.length,5);
 Object.assign(latest,{processing_state:'registered',reference_state:'saved',native_commit_verified:true,source_version_id:crypto.randomUUID(),coverage:'link_only',delivery_state:'pending'});
 s=await refresh(s);assert.equal(s.last.outcome.label,'Saved');
 const checked=s.last.checkedAt;m.controls.statusError=503;
 s=await refresh(s);assert.equal(s.last.stale,true);assert.equal(s.last.checkedAt,checked);
 m.controls.statusError=0;s=await refresh(s);assert.equal(s.last.stale,false);
 await send(s,drafts[1]);assert.equal(m.requests.length,6);
 revoked=true;await assert.rejects(send(s),/permission/);revoked=false;
 m.controls.statusError=401;s=await refresh(s);assert.equal(s.connected,false);assert.deepEqual(s.recent,[]);
 await clean();assert.deepEqual(local.data,{});assert.deepEqual(session.data,{});
});

test('A changed installation at the same address fails closed',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 let s=await connect(m,'Home');const old=s;
 m.controls.installationId=crypto.randomUUID().replaceAll('-','');
 s=await msg('state');assert.equal(s.connected,false);assert.deepEqual(collections(s),[]);
 await assert.rejects(send(old),/Choose an authorized collection/);
 s=await connect(m,'Renamed Home','',old.activeProfile);
 assert.equal(s.options.installationId,old.options.installationId);assert.equal(s.connected,false);
 s=await connect(m,'New installation');assert.equal(s.options.destination,'biology');
 assert.notEqual(s.options.installationId,old.options.installationId);
 assert.equal(s.profiles.length,2);
 await clean();
});

test('Slow popup searches leave state and submission available and preserve newer captures', {timeout:5000},async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology','finance']});
 let view=await connect(m,'Home');
 view=await select(view,'biology');
 view=await send(view);
 const first=view.last.id;
 const capabilities=Promise.withResolvers(),capabilityStarted=Promise.withResolvers();
 const status=Promise.withResolvers(),statusStarted=Promise.withResolvers();
 m.controls.beforeCapabilities=()=>{capabilityStarted.resolve();return capabilities.promise;};
 m.controls.beforeStatus=()=>{statusStarted.resolve();return status.promise;};
 t.after(()=>{capabilities.resolve();status.resolve();});
 const checking=msg('refreshConnection',{profileId:view.activeProfile});
 const checkingReceipt=refresh(view);
 await Promise.all([capabilityStarted.promise,statusStarted.promise]);
 assert.equal((await msg('popupState')).viewBinding,view.viewBinding);
 view=await send(view);
 const second=view.last.id;
 status.resolve();
 assert.deepEqual((await checkingReceipt).recent.map(r=>r.id),[second,first]);
 await select(view,'finance');
 capabilities.resolve();
 assert.equal((await checking).options.destination,'finance');
 await clean();
});

test('Batch scopes exclude private tabs and profiles, keep duplicate associations',async()=>{
 const query=browser.tabs.query, calls=[];
 const tabs=['fixture/status/42','i/web/status/42','home','author','user/status/45','x/status/46'].map((path,id)=>({
   id,windowId:8,cookieStoreId:'firefox-default',incognito:id===4,url:'https://x.com/'+path}));
 try {
  browser.tabs.query=async q=>{calls.push(q);return q.active?[tabs[0]]:q.highlighted?tabs.slice(0,2):tabs;};
  const counts=await msg('batchCounts');
  assert.deepEqual(counts,{selected:2,all:3});
  assert.ok(calls.some(q=>q.windowId===8&&q.highlighted));
 } finally {browser.tabs.query=query;}
});

test('Arcbery selection is window scoped, optional and independent of native highlights',async t=>{
 const {scopes}=await import('../dist/js/batch.js');
 const {query}=browser.tabs,{sendMessage}=browser.runtime;
 t.after(()=>{browser.tabs.query=query;browser.runtime.sendMessage=sendMessage;});
 const tabs=[1,2,3,4,5,6].map(id=>({id,windowId:id===5?9:8,incognito:id===6,
   url:'https://x.com/author'+(id===4?'':'/status/'+id),cookieStoreId:'store-'+id}));
 browser.tabs.query=async q=>q.active?[tabs[0]]:q.highlighted?tabs.slice(0,2):tabs;
 let request;
 browser.runtime.sendMessage=async (...args)=>{request=args;return {version:1,tabIds:[3,2,4]};};
 const result=await scopes();
 assert.deepEqual(request,['workspace-preview-dev@local.invalid',{action:'getTabSelection',version:1,windowId:8}]);
 assert.deepEqual(result.selected.map(t=>t.store),['store-2','store-3']);
 assert.deepEqual(result.all.map(t=>t.id),[1,2,3]);
 request=undefined;
 assert.deepEqual((await scopes(undefined,false)).all,result.all);
 assert.equal(request,undefined);
 browser.runtime.sendMessage=async()=>({version:1,tabIds:[3,4]});
 assert.deepEqual(await msg('batchCounts'),{selected:1,all:3});
 const invalid=[[],[3],[3,3],[3,'2'],[3,5],[3,6],[3,99]].map(tabIds=>({version:1,tabIds}));
 for(const reply of [undefined,{version:2,tabIds:[2,3]},...invalid]){
   browser.runtime.sendMessage=async()=>reply;
   assert.deepEqual((await scopes()).selected.map(t=>t.id),[1,2]);
 }
 for(const unavailable of [async()=>{throw Error('missing');},()=>new Promise(()=>{})]){
   browser.runtime.sendMessage=unavailable;
   assert.deepEqual((await scopes()).selected.map(t=>t.id),[1,2]);
 }
});

test('Completed results belong to the original live tabs and dismiss without closing or losing receipts',async t=>{
 const original={...browser.tabs},removed=[];
 const tab={id:51,windowId:8,store:'work',url:'https://x.com/example/status/51',status:'51'};
 const live={...tab,cookieStoreId:tab.store};
 const batch={id:'completed',options:{media:true},rows:[{state:'saved',tabs:[tab]}]};
 await local.set({tweetBatch:batch});
 await session.set({tweetSession:batch.id});
 t.after(async()=>{browser.tabs=original;await local.remove('tweetBatch');await session.remove('tweetSession');});
 browser.tabs.query=async()=>[live];
 browser.tabs.get=async()=>live;
 browser.tabs.remove=async id=>removed.push(id);
 const status=()=>msg('batchStatus',{route:{tabId:live.id}});
 assert.equal((await status()).canClose,true);
 for(const patch of [{id:52},{windowId:9},{cookieStoreId:'other'},{incognito:true},{url:'https://example.org/'}]){
   const before={...live};
   Object.assign(live,patch);
   assert.equal((await status()).batch,undefined);
   Object.assign(live,before,{incognito:false});
 }
 await session.remove('tweetSession');
 assert.equal((await status()).batch,undefined);
 await session.set({tweetSession:batch.id});
 await assert.rejects(msg('batchDismiss',{id:'stale'}));
 await assert.rejects(msg('batchClose',{id:'stale'}));
 assert.deepEqual(local.data.tweetBatch,batch);
 const before={...local.data};
 delete before.tweetBatch;
 await msg('batchDismiss',{id:batch.id});
 assert.deepEqual(local.data,before);
 assert.equal(session.data.tweetSession,undefined);
 assert.equal((await status()).batch,undefined);
 assert.deepEqual(removed,[]);
});

test('Batch preserves container bindings, deduplicates, reconciles a lost reply and closes only matching saves',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology','finance']});
 m.controls.compatibility.supplied_tweet=true;
 const original={...browser.tabs};
 t.after(()=>{browser.tabs=original;});
 const tabs=[1,2,3,4].map(id=>({id,windowId:1,cookieStoreId:id===3?'work':'personal',
   url:'https://x.com/example/status/'+(id===4?'44':'42')}));
 const removed=[];
 browser.tabs.query=async q=>q.active?[activeTab]:tabs;
 browser.tabs.get=async id=>tabs.find(t=>t.id===id);
 browser.tabs.remove=async id=>removed.push(id);
 activeTab=tabs[2];
 const finance=await select(await connect(m,'Home'),'finance');
 await msg('mapContainer',{route:await msg('openRoute'),profileId:finance.activeProfile,viewBinding:finance.viewBinding});
 await select(finance,'biology');
 activeTab=tabs[0];
 browser.scripting={executeScript:async ({args:[url,,,status_id]})=>[{frameId:0,result:{url,observed_at:new Date().toISOString(),
    batchPost:{status_id,handle:'example',privacy:status_id==='44'?'public':'protected',published_at:'2025-01-01T12:00:00Z',
      text:'Synthetic',attachments:[]}}}]};
 const route=await msg('openRoute');
 const preview=await msg('batchPreview',{route,selected:false});
 assert.deepEqual(preview.rows.map(r=>[r.tabs.length,r.route.destination]),[[2,'biology'],[1,'finance'],[1,'biology']]);
 async function settled(){
  for(let i=0;i<200;i++){
   const {batch,running}=await msg('batchStatus');
   if(!running)return batch.rows;
   await delay(10);
  }
  assert.fail('batch timed out');
 }
 m.controls.loseNext=true;
 await msg('batchStart',{route,id:preview.id,included:[true,true,true],
   options:{handling:'retain',note:'',tags:[],media:true,captions:'',large:false,bookmark:false,reprocess:false}});
 const rows=await settled();
 assert.equal(m.requests.length,3,JSON.stringify(rows));
 const captures=m.requests.map(r=>JSON.parse(r.body));
 assert.deepEqual(captures.map(c=>c.sensitivity),['restricted','restricted','public']);
 assert.deepEqual(captures.map(c=>c.requested_destination),['biology','finance','biology']);
 assert.ok(captures.every(c=>c.items[0].reprocess===true));
 assert.equal(captures[0].items[0].download_attachments,true);
 assert.equal(captures[2].items[0].acquisition_policy,'server_if_allowed');
 assert.equal(captures[2].items[0].metadata.tweet_media,'all');
 assert.equal(captures[2].items[0].supplied_tweet,undefined);
 assert.ok(captures.every(c=>!c.items[0].snapshot&&!c.items[0].tweet_snapshot_fallback));
 assert.equal(rows[0].state,'pending');
 await assert.rejects(msg('batchDismiss',{id:preview.id}),/pending/);
 const key=captures[0].capture_id;
 assert.equal(savedPending(key).body,m.requests[0].body);
 Object.assign(m.records.get(key).receipt.items[0],{processing_state:'registered',reference_state:'saved',coverage:'partial',
    source_version_id:crypto.randomUUID(),native_commit_verified:true,accepted_scope:'supplied_tweet',tweet_status_id:'42',missing_attachments:[]});
 await msg('batchRetry');
 assert.deepEqual((await settled()).map(r=>r.state),['saved','unverified','unverified']);
 assert.equal(m.requests.length,3);
 tabs[1].cookieStoreId='work';
 await msg('batchClose',{id:preview.id});
 assert.deepEqual(removed,[1]);
 await session.clear();
 await assert.rejects(msg('batchClose',{id:preview.id}),/restarted/);
 await clean();
});

test('Batch keeps uncertain posts restricted and refuses changed privacy before dispatch',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 m.controls.compatibility.supplied_tweet=true;
 const original={...browser.tabs},scripting=browser.scripting;
 t.after(()=>{browser.tabs=original;browser.scripting=scripting;});
 const tabs=[51,52].map(id=>({id,windowId:1,cookieStoreId:'personal',url:'https://x.com/example/status/'+id}));
 browser.tabs.query=async q=>q.active?[tabs[0]]:tabs;
 browser.tabs.get=async id=>tabs.find(tab=>tab.id===id);
 let privacy='public';
 browser.scripting={executeScript:async ({args:[url,,,status_id]})=>[{frameId:0,result:{url,observed_at:new Date().toISOString(),
    batchPost:{status_id,handle:'example',privacy:status_id==='51'?privacy:'uncertain',published_at:'2025-01-01T12:00:00Z',
      text:'Synthetic',attachments:[]}}}]};
 await connect(m,'Home');
 const route=await msg('openRoute');
 const preview=await msg('batchPreview',{route,selected:true});
 assert.deepEqual(preview.rows.map(r=>r.privacy),['public','uncertain']);
 privacy='protected';
 await msg('batchStart',{route,id:preview.id,included:[true,true],
   options:{handling:'retain',note:'',tags:[],media:true,captions:'',large:false,bookmark:false,reprocess:false}});
 for(let i=0;i<200&&(await msg('batchStatus')).running;i++)await delay(10);
 const {batch,running}=await msg('batchStatus');
 assert.equal(running,false);
 assert.equal(batch.rows[0].state,'failed');
 assert.match(batch.rows[0].message,/Post changed/);
 assert.equal(m.requests.length,1);
 const capture=JSON.parse(m.requests[0].body);
 assert.equal(capture.sensitivity,'restricted');
 assert.equal(capture.items[0].acquisition_policy,'none');
 assert.equal(capture.items[0].supplied_tweet.status_id,'52');
 assert.equal(capture.items[0].supplied_tweet.privacy,'uncertain');
 await clean();
});

test('A restarted background reconciles lost receipts without inspecting recycled tabs or resending',async t=>{
 await clean();
 const m=await fixture(t,{trusted:true,collections:['biology']});
 m.controls.compatibility.supplied_tweet=true;
 const original={...browser.tabs};
 t.after(()=>{browser.tabs=original;});
 const tabs=[42,43].map(id=>({id,windowId:1,cookieStoreId:'personal',url:'https://x.com/example/status/'+id}));
 browser.tabs.query=async q=>q.active?[tabs[0]]:tabs;
 browser.tabs.get=async id=>tabs.find(tab=>tab.id===id);
 browser.scripting={executeScript:async ({args:[url,,,status_id]})=>[{frameId:0,result:{url,observed_at:new Date().toISOString(),
    batchPost:{status_id,handle:'example',privacy:'protected',published_at:'2025-01-01T12:00:00Z',
      text:'Synthetic',attachments:[]}}}]};
 await connect(m,'Home');
 const route=await msg('openRoute');
 const preview=await msg('batchPreview',{route,selected:true});
 m.controls.loseNext=true;
 tabs[1].url='https://example.org/changed';
 await msg('batchStart',{route,id:preview.id,included:[true,true],
   options:{handling:'retain',note:'',tags:[],media:true,captions:'',large:false,bookmark:false,reprocess:false}});
 async function settled(){
  for(let i=0;i<200;i++){
   await delay(10);
   const {batch,running}=await msg('batchStatus');
   if(!running)return batch.rows;
  }
  assert.fail('batch timed out');
 }
 assert.deepEqual((await settled()).map(r=>r.state),['pending','failed']);
 const id=JSON.parse(m.requests[0].body).capture_id;
 Object.assign(m.records.get(id).receipt.items[0],{processing_state:'registered',reference_state:'partially_saved',coverage:'partial',
  source_version_id:crypto.randomUUID(),native_commit_verified:true,accepted_scope:'supplied_tweet',tweet_status_id:'42',missing_attachments:['video']});
 await session.clear();
 await import('../dist/js/background.js?batch-restart');
 assert.deepEqual((await settled()).map(r=>r.state),['partial','failed']);
 assert.equal(savedPending(id),undefined);
 assert.equal(m.requests.length,1);
 assert.equal(m.statusRequests.length,1);
 await msg('batchRetry');
 assert.ok((await settled()).every(r=>/restarted/.test(r.message)));
 assert.equal(m.requests.length,1);
 await clean();
});
