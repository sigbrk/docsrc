import test from 'node:test';
import assert from 'node:assert/strict';
import {monitorProfile, profileTitle, monitoringPath, monitoringResult} from '../dist/js/monitoring.js';
import {request} from '../dist/js/api.js';

test('Only supported X author profiles are detected',()=>{
    for(const url of ['https://x.com/MixedCase','https://twitter.com/MixedCase/with_replies?lang=en','https://mobile.twitter.com/MixedCase/media']){
        const p=monitorProfile(url);
        assert.equal(p.url,'https://x.com/MixedCase');
        assert.equal(monitoringPath(p),'/api/v2/monitoring/twitter/MixedCase');
    }
    for(const url of ['https://x.com/home','https://x.com/i/bookmarks','https://x.com/Example/status/123','https://example.com/Example','https://x.com:123/Example','https://x.com@evil.com/Example','https://x.com/%41bc','https://x.com/premium']){
        assert.equal(monitorProfile(url),undefined,url);
    }
});
test('YouTube channel aliases and tabs route to monitoring, individual videos stay captures',()=>{
    const id='UC'+'aB'.repeat(11);
    for(const path of ['@Creator','@Caf%C3%A9','user/Creator','c/Creator','channel/'+id]){
        const url='https://www.youtube.com/'+path;
        for(const tab of ['','/videos','/shorts','/streams','/posts','/about']){
            const profile=monitorProfile('https://m.youtube.com/'+path+tab+'/?view=0#section');
            assert.equal(profile?.kind,'youtube',path+tab);
            assert.equal(profile.url,url);
            assert.equal(monitoringPath(profile),'/api/v2/monitoring/youtube');
            assert.equal(profileTitle('(2) Channel name - YouTube',profile),'Channel name');
        }
    }
    for(const path of ['watch?v=abcdefghijk','shorts/abcdefghijk','live/abcdefghijk','playlist?list=foo',
        'channel/fake','feed/subscriptions','@','@bad%2Fname','@bad%','@name/videos/extra','user/','c/..']){
        assert.equal(monitorProfile('https://youtube.com/'+path),undefined,path);
    }
    for(const host of ['youtube.com.evil.org','user@youtube.com','youtube.com:8123','youtu.be'])
        assert.equal(monitorProfile('https://'+host+'/@Creator'),undefined);
});
test('Author display name and handle appear once in the shared source heading',()=>{
    const p=monitorProfile('https://x.com/Example');
    assert.equal(profileTitle('(1) Example Writer (@Example) / X',p),'Example Writer · @Example');
    assert.equal(profileTitle('@example / X',p),'@Example');
    assert.equal(profileTitle('Example',p),'@Example');
});
test('Monitoring rejects arbitrary routes and missing destination binding',async()=>{
    const opts={base:'http://127.0.0.1:8765',development:true,destination:'reference',dashboardPath:'/',publicDefault:false};
    await assert.rejects(request(opts,'','/api/v2/capture-tags'),/Missing verified/);
    await assert.rejects(request(opts,'','/api/v2/capture-tags','{}'),/body limit/);
    await assert.rejects(request(opts,'','/api/v2/connectors/configure','{}'),/Disallowed/);
    await assert.rejects(request(opts,'','/api/v2/monitoring/youtube','{}'),/Missing verified/);
    await assert.rejects(request(opts,'','/api/v2/monitoring/youtube/other','{}'),/Disallowed/);
    await assert.rejects(request(opts,'','/api/v2/monitoring/twitter/Author'),/Missing verified/);
    await assert.rejects(request(opts,'','/api/v2/monitoring/twitter/Author/status'),/Disallowed/);
    await assert.rejects(request(opts,'','/api/v2/monitoring/twitter/Author','x'.repeat(131073)),/body limit/);
});
test('Channel settings bind the resolved ID to the requested profile and collection',()=>{
    const channel_id='UC'+'a'.repeat(22);
    const p=monitorProfile('https://youtube.com/channel/'+channel_id);
    const response={schema:'AuthorMonitoring/v1',kind:'youtube',collection:'reference',generation:null,revision:null,
        queued:false,monitored:false,connector_enabled:null,locator:p.url,default_language:'en',
        account:{channel_id,enabled:true,priority:false,language:null,monitoring_reason:''},
        parent_policy:{admission:'review',archive:'all',delivery_enabled:true},min_interval_seconds:3600,max_interval_seconds:86400};
    assert.equal(monitoringResult(response,p,'reference'),response);
    assert.throws(()=>monitoringResult(response,p,'other'),/mismatched/);
    assert.throws(()=>monitoringResult(response,monitorProfile('https://youtube.com/@different'),'reference'),/mismatched/);
    for(const id of [channel_id.toUpperCase(),'@Creator','invalid']){
        assert.throws(()=>monitoringResult({...response,account:{...response.account,channel_id:id}},p,'reference'),/mismatched/);
    }
});
test('Monitoring refuses mismatched identity or collection',()=>{
    const p=monitorProfile('https://x.com/Author');
    const response={schema:'AuthorMonitoring/v1',kind:'twitter',collection:'reference',generation:null,revision:null,
       queued:false,monitored:false,connector_enabled:null,account:{author_url:p.url,enabled:true,priority:false,monitoring_reason:''},
       parent_policy:{admission:'review',archive:'all',delivery_enabled:true},min_interval_seconds:900,max_interval_seconds:5400,
       priority_count:0,priority_author_limit:5};
    assert.equal(monitoringResult(response,p,'reference'),response);
    assert.throws(()=>monitoringResult(response,p,'other'),/mismatched/);
    assert.throws(()=>monitoringResult({...response,account:{...response.account,author_url:'https://x.com/Other'}},p,'reference'),/mismatched/);
    const withPriority={...response,account:{...response.account,research_priority:'experimental'},
        source_choices:[{id:'a'.repeat(32),revision:1,name:'Source',monitoring_reason:'',aliases:[],endpoints:[],research_priority:'high'}]};
    assert.equal(monitoringResult(withPriority,p,'reference'),withPriority);
    assert.throws(()=>monitoringResult({...withPriority,account:{...withPriority.account,research_priority:'low'}},p,'reference'),/Invalid/);
    assert.throws(()=>monitoringResult({...withPriority,source_choices:[{...withPriority.source_choices[0],research_priority:'low'}]},p,'reference'),/Invalid/);
});
