import test from 'node:test';import assert from 'node:assert/strict';
import {makeMock,TOKEN} from './mock-server.mjs';
import {DATA_TYPES,envelope} from '../dist/js/contracts.js';
import {discover,request,send,status,retryDelay,ApiError} from '../dist/js/api.js';
import {locatorObservation} from '../dist/js/extraction.js';
let permitted=true,consent=true;
globalThis.browser={permissions:{getAll:async()=>({data_collection:consent?DATA_TYPES:[]}),contains:async()=>permitted}};
async function fixture(t){
 const m=makeMock();await new Promise(r=>m.server.listen(0,'127.0.0.1',r));t.after(()=>{m.server.closeAllConnections();m.server.close();});
 const opts={base:'http://127.0.0.1:'+m.server.address().port,development:true,dashboardPath:'/',destination:'fixture.reference',publicDefault:false};
 const caps=await discover(opts,TOKEN);Object.assign(opts,{installationId:caps.installationId,principalId:caps.principalId});
 return {...m,opts,caps};
}
const id='12345678-1234-4123-8123-123456789abc',dest='fixture.reference';
function body(caps){return JSON.stringify(envelope({destination:dest,mode:'url',sensitivity:'unknown',acquisition:'server_if_allowed',
 note:'',tags:[],confidence:'unassessed',rationale:'',handling:'retain',observation:locatorObservation('https://example.org/article'),confirmed:true},caps,id,'2026-12-06T06:30:00Z'));}
test('Current-only discovery; no old API fallback',async t=>{
 const m=await fixture(t);assert.equal(m.caps.version,2);m.controls.capabilityStatus=404;
 await assert.rejects(discover(m.opts,TOKEN),e=>e.status===404);
 assert.equal(m.discoveries.length,2);
 await assert.rejects(request(m.opts,TOKEN,'/api/v1/client'),/Disallowed/);
});
test('Pinned collection HTTP, lost 202, immutable replay and conflict',async t=>{
 const m=await fixture(t),b=body(m.caps);m.controls.loseNext=true;
 await assert.rejects(send(m.opts,TOKEN,b,dest));const r=await send(m.opts,TOKEN,b,dest);
 assert.equal(m.records.size,1);assert.equal(m.requests[0].body,m.requests[1].body);
 assert.equal(m.requests[0].path,'/api/v2/collections/fixture.reference/captures');
 assert.equal(m.requests[0].headers.cookie,undefined);assert.equal(r.items[0].retrieval_state,'requested');
 assert.equal((await status(m.opts,TOKEN,r.id,dest,id)).id,r.id);
 const changed=JSON.parse(b);changed.context.user_note='changed';
 await assert.rejects(send(m.opts,TOKEN,JSON.stringify(changed),dest),e=>e instanceof ApiError&&e.status===409);
 await assert.rejects(send({...m.opts,installationId:undefined},TOKEN,b,dest),/Missing verified/);
 await assert.rejects(send(m.opts,TOKEN,b,'other.reference'),/binding conflict/);
});
test('Permission, consent, bad token, arbitrary route and Retry-After',async t=>{
 const m=await fixture(t);permitted=false;await assert.rejects(discover(m.opts,TOKEN),/permission/);permitted=true;
 consent=false;await assert.rejects(discover(m.opts,TOKEN),/consent/);consent=true;
 await assert.rejects(discover(m.opts,'incorrect'),e=>e.status===401);
 await assert.rejects(request(m.opts,TOKEN,'/api/v1/bridge/claim','{}'),/Disallowed/);
 m.controls.nextStatus=429;await assert.rejects(send(m.opts,TOKEN,body(m.caps),dest),e=>e.status===429&&e.retryAfter===2000);
 assert.equal(retryDelay('5'),5000);assert.equal(retryDelay('nonsense'),0);
});
test('Malformed 202 does not count as durable receipt',async t=>{
 const m=await fixture(t),b=body(m.caps);m.controls.malformedReceipt=true;
 await assert.rejects(send(m.opts,TOKEN,b,dest));assert.equal(m.records.size,1);
 assert.equal((await send(m.opts,TOKEN,b,dest)).id,[...m.records.values()][0].receipt.capture_id);
});
test('Public X Article image archival gets time to finish before pending reconciliation',async t=>{
 const m=await fixture(t);
 const delays=[],originalSetTimeout=globalThis.setTimeout;
 t.mock.method(globalThis,'setTimeout',(handler,delay,...args)=>{
  if(String(handler).includes('controller.abort()'))delays.push(delay);
  return originalSetTimeout(handler,delay,...args);
 });
 await send(m.opts,TOKEN,body(m.caps),dest);
 const article=JSON.parse(body(m.caps));
 article.capture_id='12345678-1234-4123-8123-123456789abd';
 article.sensitivity='public';
 Object.assign(article.items[0],{locator:'https://x.com/fixture/status/42',capture_intent:'page',profile_hint:'tweet',metadata:{status_id:'42'},
  snapshot:{scope:'article_extract',format:'markdown',extractor:'x_article_dom',extractor_version:'1',content:'Visible article.',truncated:false,warnings:[]}});
 await send(m.opts,TOKEN,JSON.stringify(article),dest);
 assert.deepEqual(delays,[20000,120000]);
});
