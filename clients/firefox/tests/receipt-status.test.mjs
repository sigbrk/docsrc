import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {outcome,redactReceipt} from '../dist/js/receipt-status.js';
import {receipt} from '../dist/js/contracts.js';
const raw=JSON.parse(readFileSync(new URL('./fixtures/partial-status.json',import.meta.url)));
const parse=(r=raw)=>receipt(r,'health.reference',undefined,'example-article-1','article');
const partial=parse().items[0];
const version_id=partial.version_id;
const item=(extra={})=>({...partial,...extra});
const label=(extra={},requested=true)=>outcome(item(extra),requested).label;
test('Exact upstream partial fixture is accepted without legacy fields or rationale',()=>{
 assert.equal(label(),'Partially saved');assert.equal(parse().request_key,raw.request_key);
 assert.throws(()=>receipt(raw,'health.reference',undefined,'wrong-key','article'));assert.throws(()=>receipt(raw,'other.reference',undefined,raw.request_key,'article'));
 const initial={...raw,items:[{...raw.items[0],processing_state:'queued',reference_state:'not_saved',native_commit_verified:false,coverage:null,source_version_id:null,revision:null,retrieval_state:'requested'}]};assert.equal(parse(initial).items[0].coverage,null);assert.equal(outcome(parse(initial).items[0],true).label,'Submitted');
});
test('Queued, leased, staged, review and failed remain distinct',()=>{
 const noCommit={reference_state:'not_saved',native_commit_verified:false,version_id:null,coverage:null,retrieval_state:'requested'};
 assert.equal(label({...noCommit,state:'queued'}),'Submitted');
 assert.match(outcome(item({...noCommit,state:'queued',reason:'caption_provider_unavailable'} )).detail,/automatic retry/);assert.equal(label({...noCommit,state:'leased'}),'Processing');assert.equal(label({...noCommit,state:'needs_review'}),'Review required');assert.equal(label({...noCommit,state:'needs_review',disposition:'staged',reference_state:'staged'}),'Staged');assert.equal(label({...noCommit,state:'failed'}),'Failed');assert.equal(label({...noCommit,state:'needs_reconciliation',reference_state:'unknown'}),'Status unknown');
});
test('Saved and partial depend on explicit native commit proof and retrieval state',()=>{
 const saved={reference_state:'saved',coverage:'server_page_text',retrieval_state:'complete'};
 assert.equal(label(saved),'Saved');assert.equal(label({...saved,already_saved:true}),'Already saved');assert.equal(label({...saved,native_commit_verified:false}),'Status unknown');assert.equal(label({...saved,version_id:null}),'Status unknown');assert.equal(label({...saved,state:'leased'}),'Status unknown');assert.equal(label({...saved,coverage:'metadata_only'}),'Status unknown');assert.equal(label({...saved,coverage:'link_only'}),'Status unknown');assert.equal(label({...saved,retrieval_state:'not_requested'}),'Status unknown');assert.equal(label({...saved,retrieval_state:'not_requested',coverage:'link_only'},false),'Saved');assert.equal(label({retrieval_state:'complete',coverage:'response_only'}),'Partially saved');assert.equal(label({native_commit_verified:false}),'Status unknown');
});
test('Archiving X Article images does not require remote retrieval of the saved body',()=>{
 const article={reference_state:'saved',accepted_scope:'article_extract',coverage:'partial',retrieval_state:'not_requested'};
 assert.equal(label(article,false),'Saved');
 assert.equal(label(article,true),'Saved'); // Receipts retained before the wait fix.
 assert.equal(label({...article,native_commit_verified:false},false),'Status unknown');
 assert.equal(label({...article,accepted_scope:'visible_post'},true),'Status unknown');
});
test('Terminal dispositions override historical registration',()=>{
 assert.equal(label({reference_state:'withdrawn'}),'Withdrawn');assert.equal(label({reference_state:'unavailable'}),'Unavailable');assert.equal(label({retention:'deleted'}),'Deleted');assert.equal(label({disposition:'filtered'}),'Filtered');assert.equal(label({state:'dismissed'}),'Dismissed');assert.equal(label({reference_state:'vault_not_applicable',native_commit_verified:false}),'Registered');
});
test('Receipt history redacts arbitrary content and preserves canonical status',()=>{
 const r={...parse(),title:'secret title',items:[{...partial,user_assessment:{confidence:'low',rationale:'private rationale'},content:'private source'}]};const safe=redactReceipt(r);assert.equal(safe.items[0].user_assessment.confidence,'low');assert.equal(safe.items[0].reference_state,'partially_saved');assert.ok(!JSON.stringify(safe).includes('private'));assert.ok(!JSON.stringify(safe).includes('secret'));
});

test('Confirmations distinguish queued and acknowledged forwards without reporting absent video',()=>{
 const forward=item({handling_intent:'forward',disposition:'forwarded',reference_state:'vault_not_applicable',
    native_commit_verified:false,delivery_state:'pending',video_results:[{video:'not_detected',captions:['no_video']}]});
 assert.equal(outcome(forward).message,'Forward queued.');
 assert.equal(outcome(forward).detail,'');
 assert.equal(outcome({...forward,delivery_state:'acknowledged'}).message,'Forwarded.');
 assert.match(outcome({...forward,delivery_state:'waiting'}).message,/Waiting for consumer.*Route/);
 const combined=item({reference_state:'saved',retrieval_state:'complete',handling_intent:'save_and_forward',delivery_state:'pending'});
 assert.equal(outcome(combined).message,'Saved. Forward queued.');
 assert.equal(outcome({...combined,already_saved:true,delivery_state:'acknowledged'}).message,'Already saved. Forwarded.');
 assert.match(outcome({...combined,delivery_state:'waiting'}).message,/Saved.*Waiting for consumer/);
 assert.match(outcome({...combined,native_commit_verified:false}).message,/Status unknown/);
});
