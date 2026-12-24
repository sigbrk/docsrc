/* Synthetic current-contract HTTP fixture. No real archive/provider retrieval. */
import {createServer} from 'node:http';
import {createHash,randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const caps=JSON.parse(readFileSync(new URL('./fixtures/capabilities-v2.json',import.meta.url),'utf8'));
export const TOKEN='fixture-only-not-a-real-secret-0000000000';
export const SECOND_TOKEN='fixture-second-not-a-real-secret-000000';
export function makeMock({trusted=false,collections=['fixture.reference','other.reference'],tokens,installationId=randomUUID().replaceAll('-','')}={}){
 const records=new Map(),requests=[],statusRequests=[],discoveries=[];
 const controls={loseNext:false,nextStatus:0,malformedReceipt:false,statusError:0,collections:[...collections],installationId,capabilityStatus:0,
  compatibility:{server_version:'docsrc 0.1.0 (fixture)',capture_contract_revision:2}};
 const grants=tokens??{[TOKEN]:{principal:'capture-fixture',collection:collections[0]}};
 const server=createServer(async(req,res)=>{
  function reply(status,value,headers={}){res.writeHead(status,{'Content-Type':'application/json','Cache-Control':'no-store',...headers});res.end(JSON.stringify(value));}
  const anonymous=trusted&&req.headers.authorization===undefined&&req.headers['x-docsrc-client']==='1';
  const credential=typeof req.headers.authorization==='string'&&req.headers.authorization.startsWith('Bearer ')?grants[req.headers.authorization.slice(7)]:undefined;
  if(!anonymous&&!credential)return reply(401,{detail:'authentication_required'});
  const principal=anonymous?'trusted-capture':credential.principal;
  const allowed=anonymous?controls.collections:controls.collections.filter(c=>c===credential.collection);
  const pinned=req.headers['x-docsrc-installation'];
  if(pinned!==undefined&&pinned!==controls.installationId||req.headers['x-docsrc-principal']!==undefined&&req.headers['x-docsrc-principal']!==principal)
    return reply(409,{detail:'destination_changed'});
  let path=req.url,collection;
  if(path==='/api/v2/capabilities'&&req.method==='GET'){
    discoveries.push({principal});
    await controls.beforeCapabilities?.();
    if(controls.capabilityStatus)return reply(controls.capabilityStatus,{detail:'fixture_unavailable'});
    return reply(200,{...caps,destinations:allowed,destination_profiles:allowed.map(id=>({
      ...caps.destination_profiles[0],id,display_name:controls.collectionNames?.[id]})),
      capture_progress:!!controls.capturePhase,dashboard_path:'/',installation_id:controls.installationId,
      principal_id:principal,authentication:trusted?'trusted':'required',...controls.compatibility});
  }
  const match=/^\/api\/v2\/collections\/([^/]+)(\/.*)$/.exec(path);
  if(!match)return reply(404,{detail:'not_found'});
  collection=decodeURIComponent(match[1]);
  if(!allowed.includes(collection))return reply(403,{detail:'collection_scope'});
  if(pinned!==controls.installationId||req.headers['x-docsrc-principal']!==principal)return reply(409,{detail:'missing_pin'});
  path='/api/v2'+match[2];
  if(req.method==='GET'&&/^\/api\/v2\/captures\/by-request\/[0-9a-f-]+\?progress=1$/.test(path)&&controls.capturePhase){
    const binding=req.headers['x-docsrc-capture-binding'];
    const progress=controls.capturePhase(binding);
    return reply(200,typeof progress==='string'||progress===null?{phase:progress}:progress,{'X-Docsrc-Capture-Binding':binding});
  }
  if(req.method==='GET'&&/^\/api\/v2\/captures\/(?:by-request\/)?[0-9a-f-]+$/.test(path)){
    statusRequests.push(path);
    await controls.beforeStatus?.();
    if(controls.statusError)return reply(controls.statusError,{detail:'synthetic_status_error'});
    const id=path.split('/').at(-1);
    const r=records.get(id);
    if(!r||r.collection!==collection||r.principal!==principal)return reply(404,{detail:'capture_not_found'});
    const binding=req.headers['x-docsrc-capture-binding'];
    if(binding&&binding!==createHash('sha256').update(r.body).digest('hex'))
      return reply(409,{detail:'This capture ID is already bound to a different request.'},{'X-Docsrc-Error':'capture_id_conflict'});
    return reply(200,r.receipt,binding?{'X-Docsrc-Capture-Binding':binding}:{});
  }
  if(req.method!=='POST'||path!=='/api/v2/captures')return reply(404,{detail:'not_found'});
  const chunks=[];let size=0;for await(const c of req){size+=c.length;if(size>2097152)return reply(413,{detail:'too_large'});chunks.push(c);}
  const body=Buffer.concat(chunks).toString('utf8');requests.push({path:req.url,body,headers:req.headers});
  await controls.beforeSubmit?.(body);
  const revision=req.headers['x-docsrc-capture-contract'],serverRevision=controls.compatibility.capture_contract_revision;
  if(revision!==undefined&&serverRevision!==undefined&&revision!==String(serverRevision))
    return reply(409,{detail:'Incompatible capture contract.',...controls.compatibility},{'X-Docsrc-Error':'capture_contract_mismatch'});
  if(controls.captureRejection)return reply(409,{detail:controls.captureRejection},{'X-Docsrc-Error':'capture_rejected'});
  if(controls.nextStatus){const s=controls.nextStatus;controls.nextStatus=0;return reply(s,{detail:'synthetic_failure'},s===429?{'Retry-After':'2'}:{});}
  let request;try{request=JSON.parse(body);}catch{return reply(422,{detail:'invalid'});}
  const item=request.items?.[0];
  if(request.schema_version!==2||!item||request.requested_destination!==collection||request.sensitivity==='clinical')return reply(422,{detail:'invalid'});
  const old=records.get(request.capture_id);
  if(old&&(old.body!==body||old.principal!==principal||old.collection!==collection))return reply(409,{detail:'conflict'});
  let r=old?.receipt;
  if(!r){
    const now=new Date().toISOString(),stage=item.handling_intent==='stage',state=stage||request.sensitivity!=='public'?'needs_review':'queued';
    r={schema:'CaptureStatus/v2',capture_id:request.capture_id,request_key:request.capture_id,destination:collection,received_at:now,
       items:[{item_id:randomUUID(),client_item_id:item.item_id,processing_state:state,handling_intent:item.handling_intent,
          disposition:stage?'staged':'retained',reference_state:stage?'staged':'not_saved',already_saved:false,publication_state:'unknown',
          accepted_scope:item.snapshot?.scope||(item.text?'supplied_text':'locator_only'),assessment:{confidence:item.user_assessment?.confidence||'unassessed'},
          retrieval_state:item.acquisition_policy==='server_if_allowed'?'requested':'not_requested',coverage:null,reason_code:null,native_commit_verified:false,
          retryable:false,source_version_id:null,delivery_state:'not_released',updated_at:now,payload_available:true,retention:'available',revision:1}]};
    records.set(request.capture_id,{body,receipt:r,collection,principal});
  }
  if(controls.loseNext){controls.loseNext=false;return req.socket.destroy();}
  if(controls.captureRetryError){
    const {status,code,detail}=controls.captureRetryError;
    return reply(status,{detail},{'X-Docsrc-Error':code});
  }
  if(controls.malformedReceipt){controls.malformedReceipt=false;return reply(202,{id:r.capture_id});}
  return reply(202,r,{Location:'/api/v2/captures/'+r.capture_id});
 });return {server,records,requests,statusRequests,discoveries,controls};
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
 const {server}=makeMock({trusted:true});
 server.listen(8765,'127.0.0.1',()=>console.log('SYNTHETIC ONLY: http://127.0.0.1:8765. No actual vault or retrieval.'));
}
