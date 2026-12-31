import test from 'node:test';import assert from 'node:assert/strict';import {readFileSync} from 'node:fs';
import {captureMatch,baseUrl,locator,recognize,richCapabilities,envelope,LIMITS,byteLength,utf8Cut,dashboardUrl,permissionPattern,receipt,validateObservation} from '../dist/js/contracts.js';
import {contentObservation,locatorObservation} from '../dist/js/extraction.js';
const rich=richCapabilities(JSON.parse(readFileSync(new URL('./fixtures/capabilities-v2.json',import.meta.url))));
const id='12345678-1234-4123-8123-123456789abc',now='2026-12-06T06:30:00Z';
function draft(overrides={}){return {destination:'fixture.reference',mode:'url',sensitivity:'unknown',acquisition:'server_if_allowed',note:'',tags:[],confidence:'unassessed',rationale:'',handling:'retain',observation:locatorObservation('https://example.org/article'),confirmed:true,...overrides};}
const build=(d,c=rich)=>envelope(d,c,id,now);
test('Larger media uses server limits and never guesses values for older servers',()=>{
    const caps=JSON.parse(readFileSync(new URL('./fixtures/capabilities-v2.json',import.meta.url)));
    assert.equal(richCapabilities(caps).manualMedia,undefined);
    const mib=1024**2;
    caps.manual_media_limits={packet_bytes:512*mib,artifact_bytes:450*mib,download_bytes:450*mib,audio_minutes:210};
    assert.deepEqual(richCapabilities(caps).manualMedia,{packetMiB:512,fileMiB:450,downloadMiB:450,minutes:210});
    caps.manual_media_limits.audio_minutes=-1;
    assert.throws(()=>richCapabilities(caps),/manual media limit/);
});
test('Bookmark when saved applies to Save and Stage',()=>{
    const caps={...rich,captureBookmarkOnSave:true,destinations:rich.destinations.map(d=>({
        ...d,handling:['retain','stage','forward'],
    }))};
    for(const handling of ['retain','stage'])
        assert.equal(build(draft({handling,bookmarkOnSave:true}),caps).items[0].bookmark_on_save,true);
    assert.equal(build(draft({handling:'forward',bookmarkOnSave:true}),caps).items[0].bookmark_on_save,undefined);
    assert.equal(build(draft({bookmarkOnSave:false}),caps).items[0].bookmark_on_save,undefined);
    assert.throws(()=>build(draft({bookmarkOnSave:true})),/Update the Docsrc server/);
});
test('HTTPS, exact port/path and explicit local HTTP consent',()=>{assert.equal(baseUrl('https://example.org:8443/sink/',false),'https://example.org:8443/sink');assert.equal(permissionPattern('https://example.org:8443/sink'),'https://example.org/*');assert.equal(baseUrl('http://127.0.0.1:8765',true),'http://127.0.0.1:8765');for(const u of ['http://example.org','http://127.0.0.1','https://u:p@example.org','https://example.org?x=y','https://example.org/#x','https://example.org/a/../b','https://example.org/a/%2f'])assert.throws(()=>baseUrl(u,false));assert.throws(()=>dashboardUrl('https://example.org','//evil.org'));assert.throws(()=>dashboardUrl('https://example.org','/capture?token=x'));assert.equal(dashboardUrl('https://example.org:8443/sink','/capture'),'https://example.org:8443/capture');});
test('Unsafe source URL refused; known valid identity retained',()=>{for(const u of ['file:///tmp/foo','about:config','blob:https://example.org/id','https://user:pw@example.org','http://127.0.0.1/x','https://10.0.0.2/x','https://server.local','https://example.org/private/a','https://example.org/?access_token=x','https://example.org/?X-Amz-Signature=x','https://example.org/#token=x','https://example.org/?%74oken=x','https://example.org/patients/123'])assert.throws(()=>locator(u),u);assert.equal(locator('https://www.youtube.com/watch?v=abcdefghijk'),'https://www.youtube.com/watch?v=abcdefghijk');assert.deepEqual(recognize('https://x.com/a/status/42'),{profile:'tweet',id:'42'});assert.equal(recognize('https://x.com/home').profile,'community');assert.deepEqual(recognize('https://youtu.be/abcdefghijk'),{profile:'youtube',id:'abcdefghijk'});assert.equal(recognize('https://example.org/doc.pdf').profile,'pdf');});
test('URL-only retrieval and explicit bookmark are different',()=>{const u=build(draft());assert.equal(u.items[0].acquisition_policy,'server_if_allowed');assert.equal(u.items[0].capture_intent,'link_only');assert.ok(!('snapshot' in u.items[0]));const b=build(draft({mode:'bookmark',acquisition:'none'}));assert.equal(b.items[0].acquisition_policy,'none');assert.throws(()=>build(draft({mode:'url',acquisition:'none'})));});
test('YouTube audio fallback attaches only to a supported public video retrieval',()=>{
    const video=draft({sensitivity:'public',observation:locatorObservation('https://youtu.be/abcdefghijk')});
    const caps={...rich,youtubeAudioFallback:true};
    const fallback={...video,youtubeAudioFallback:true};
    assert.equal(build(fallback,caps).items[0].youtube_audio_fallback,true);
    assert.equal(build(video,caps).items[0].youtube_audio_fallback,undefined);
    assert.throws(()=>build(fallback),/public YouTube URL capture/);
    assert.throws(()=>build({...fallback,sensitivity:'restricted'},caps),/public YouTube URL capture/);
    assert.throws(()=>build({...fallback,observation:draft().observation},caps),/public YouTube URL capture/);
});
test('Captions bind an explicit language to a public X post on a capable server',()=>{
    const post=draft({mode:'auto',sensitivity:'public',observation:locatorObservation('https://x.com/test/status/42')});
    const captioned={...post,tweetCaptionLanguage:'pt-BR'};
    assert.equal(build(captioned).items[0].tweet_caption_language,'pt-BR');
    assert.equal(build(post).items[0].tweet_caption_language,undefined);
    assert.throws(()=>build(captioned,{...rich,tweetCaptions:false}),/unavailable/);
    assert.throws(()=>build({...captioned,tweetCaptionLanguage:'english'}),/language code/);
    assert.throws(()=>build({...captioned,mode:'url',sensitivity:'restricted'}),/individual public X post/);
    assert.throws(()=>build({...captioned,mode:'bookmark',acquisition:'none'}),/individual public X post/);
    assert.throws(()=>build({...captioned,observation:locatorObservation('https://youtu.be/abcdefghijk')}),/individual public X post/);
});
test('Explicit X media selection uses the provider acquisition option',()=>{
    const post=draft({mode:'auto',sensitivity:'public',observation:locatorObservation('https://x.com/test/status/42')});
    for(const tweetMedia of ['all','none'])
        assert.equal(build({...post,tweetMedia}).items[0].metadata.tweet_media,tweetMedia);
    assert.equal(build(post).items[0].metadata.tweet_media,undefined);
    assert.throws(()=>build({...post,tweetMedia:'none',mode:'bookmark',acquisition:'none'}),/individual public X post/);
});
test('Large media is a per-capture option for public X media and YouTube',()=>{
    const caps={...rich,captureLargeMedia:true};
    const post=draft({mode:'url',sensitivity:'public',observation:locatorObservation('https://x.com/test/status/42')});
    const video={...post,observation:locatorObservation('https://youtu.be/abcdefghijk')};
    for(const input of [post,video]){
        assert.equal(build(input,caps).items[0].large_media_override,undefined);
        assert.equal(build({...input,largeMediaOverride:true},caps).items[0].large_media_override,true);
        assert.throws(()=>build({...input,largeMediaOverride:true},rich),/size override/);
    }
    assert.throws(()=>build({...post,tweetMedia:'none',largeMediaOverride:true},caps),/size override/);
    assert.throws(()=>build({...post,mode:'bookmark',acquisition:'none',largeMediaOverride:true},caps),/size override/);
    assert.throws(()=>build({...post,sensitivity:'restricted',largeMediaOverride:true},caps),/size override/);
});
test('Exact content-only and paired input with one logical item',()=>{const content='  exact\n日本語\n',o=contentObservation(content);const d=draft({mode:'content',acquisition:'none',observation:o});const r=build(d);assert.equal(r.items.length,1);assert.equal(r.items[0].text,content);assert.ok(!('locator' in r.items[0]));const pair=draft({mode:'paired',acquisition:'none',observation:contentObservation(content,'https://example.org/article')});assert.equal(build(pair).items[0].locator,'https://example.org/article');assert.equal(build(pair).items[0].text,content);});
test('Assessment, rationale and stage retained; unsupported server rejects',()=>{const d=draft({mode:'bookmark',acquisition:'none',confidence:'low',rationale:'Not checked',handling:'stage'});const r=build(d);assert.deepEqual(r.items[0].user_assessment,{confidence:'low',rationale:'Not checked'});assert.equal(r.items[0].handling_intent,'stage');assert.throws(()=>build({...d,destination:'unauthorized.reference'}));assert.equal(build(draft()).items[0].user_assessment,undefined);});
test('Clinical, private auto, denied destination, and unsupported profile blocked',()=>{assert.throws(()=>build(draft({sensitivity:'clinical'})));assert.throws(()=>build(draft({destination:'clinical'})));assert.throws(()=>build(draft({mode:'auto'})));assert.throws(()=>build(draft({observation:{...draft().observation,privateSignals:true}})));assert.throws(()=>build(draft({destination:'unauthorized.reference'})));assert.throws(()=>build(draft({confirmed:false})));assert.equal(build(draft({observation:locatorObservation('https://x.com/home')})).items[0].acquisition_policy,'server_if_allowed');});
test('Selection exactness, profile identity, limits, Unicode',()=>{const o=locatorObservation('https://x.com/test/status/42');const selection={...o,snapshot:{scope:'selection',format:'text',content:'  hello\n😀  ',extractor:'firefox_selection',extractor_version:'1',truncated:false,warnings:[]}};const d=draft({mode:'selection',acquisition:'none',observation:selection});assert.equal(build(d).items[0].snapshot.content,'  hello\n😀  ');assert.throws(()=>build({...d,observation:{...selection,snapshot:{...selection.snapshot,truncated:true}}}));assert.throws(()=>build({...d,observation:{...selection,metadata:{source_id:'43'}}}));assert.throws(()=>build({...d,observation:{...selection,snapshot:{...selection.snapshot,content:'😀'.repeat(16385)}}}));assert.equal(utf8Cut('😀😀a',5),'😀');assert.equal(byteLength('😀'),4);assert.throws(()=>build(draft({mode:'content',acquisition:'none',observation:contentObservation('x'.repeat(16385))})));});
test('Old and malformed capability protocols rejected',()=>{assert.throws(()=>richCapabilities({protocol_versions:[1],destinations:[]}));assert.throws(()=>richCapabilities({protocol_versions:[2],destinations:[],limits:{}}));});
test('Receipt rejects unsupported shape and wrong binding',()=>{const r=JSON.parse(readFileSync(new URL('./fixtures/partial-status.json',import.meta.url)));assert.throws(()=>receipt({id,principal:'fixture',destination:'fixture.reference',items:[{id}]},'fixture.reference'));assert.throws(()=>receipt(r,'other.reference'));assert.throws(()=>receipt({...r,capture_id:'../../api'},r.destination));assert.throws(()=>receipt(r,r.destination,undefined,'wrong-key',r.items[0].client_item_id));});


test('Canonical conversion: supplied text, focal ids, warnings and policy',()=>{
 const mk=(url,scope)=>({...locatorObservation(url),snapshot:{scope,format:'text',content:'Visible text',extractor:'fixture',extractor_version:'1',truncated:false,warnings:['partial_scope']},warnings:['visible_only']});
 const tweet=build(draft({mode:'page',acquisition:'none',observation:mk('https://x.com/user/status/42','visible_post')})).items[0];
 assert.equal(tweet.metadata.status_id,'42');assert.ok(!('source_id' in tweet.metadata));assert.ok(!('warnings' in tweet));assert.deepEqual(tweet.snapshot.warnings,['partial_scope','visible_only']);
 const youtube=build(draft({observation:locatorObservation('https://youtu.be/abcdefghijk')})).items[0];assert.equal(youtube.metadata.video_id,'abcdefghijk');
 for(const u of ['https://x.com/user/statuses/42','https://youtube.com/live/abcdefghijk','http://example.org/a'])assert.equal(build(draft({observation:locatorObservation(u)})).items[0].acquisition_policy,'server_if_allowed');
 assert.throws(()=>build(draft({mode:'content',acquisition:'none',observation:contentObservation('😀'.repeat(4097))})));
 assert.equal(build(draft({destination:'other.reference'})).items[0].acquisition_policy,'server_if_allowed');
 const c=JSON.parse(readFileSync(new URL('./fixtures/capabilities-v2.json',import.meta.url)));assert.throws(()=>richCapabilities({...c,capture_only:false}));assert.throws(()=>richCapabilities({...c,capture_only:undefined}));assert.throws(()=>richCapabilities({...c,destinations:['fixture.reference','fixture.reference']}));
});

test('A private capture reason keeps exact whitespace and requires no assessment', () => {
  const note = "  ε\n<script>literal</script>  ";
  const request = build(draft({note}));
  assert.equal(request.context.user_note, note);
  assert.equal(request.items[0].user_assessment, undefined);
  assert.equal(build(draft({note:" \n "})).context.user_note, undefined);
  assert.throws(() => build(draft({note:"a".repeat(2001)})), /Capture reason exceeds/);
  assert.equal(build(draft({note, confidence:"low", rationale:"Separate judgment"})).items[0].user_assessment.rationale, "Separate judgment");
});

test('HTTP LAN is opt-in and limited to literal private IPv4 addresses',()=>{
  for(const host of ['10.1.2.3','172.16.0.8','172.31.255.254','192.168.1.50','localhost','127.0.0.1']){
    const url='http://'+host+':8765';
    assert.equal(baseUrl(url,true),url);
    assert.throws(()=>baseUrl(url,false));
    assert.equal(permissionPattern(baseUrl(url,true)),'http://'+host+'/*');
  }
  for(const host of ['0.0.0.0','8.8.8.8','172.15.0.1','172.32.0.1','192.169.0.1','169.254.1.2','100.64.0.1','example.org','server.local','[::1]'])
    assert.throws(()=>baseUrl('http://'+host+':8765',true));
});

test('Nested tag paths are captured and profile retrieval is blocked',()=>{
    const tags=['research/ai','macro/énergie','research/ai'];
    assert.deepEqual(build(draft({tags})).context.tags,['research/ai','macro/énergie']);
    for(const tag of ['a//b','/a','a/','a,b','a b','a\x00b','a'.repeat(513)])
        assert.throws(()=>build(draft({tags:[tag]})),/valid tag paths/);
    for(const url of ['https://x.com/Example','https://x.com/Example/media?foo=1','https://www.youtube.com/@Creator/videos'])
        assert.throws(()=>build(draft({observation:locatorObservation(url)})),/Author profiles are monitored/);
    assert.equal(build(draft({observation:locatorObservation('https://x.com/Example/status/123')})).items[0].acquisition_policy,'server_if_allowed');
});

test('History checks bind to the collection and distinguish a threshold from a model verdict',()=>{
    const item={collection:'finance',saved:false,forwarding:'none',seen:true,status:'staged',seen_at:now,
        assessment:{assessed_at:now,rationale:'A synthetic reply.',
            proposed:{relevance:{label:'irrelevant',confidence:.94}},
            effective:{relevance:{label:'uncertain',confidence:.94}}}};
    const match=captureMatch(item,'finance');
    assert.equal(match.status,'staged');
    assert.deepEqual(match.assessment.lines,['Relevance · uncertain · proposed irrelevant (94% confidence)']);
    assert.equal(match.assessment.rationale,'A synthetic reply.');
    assert.throws(()=>captureMatch(item,'other'));
    assert.throws(()=>captureMatch({...item,status:'saved'},'finance'));
    assert.equal(captureMatch({collection:'finance',saved:false,forwarding:'none'},'finance').seen,undefined);
    item.assessment.proposed.relevance.confidence=2;
    assert.throws(()=>captureMatch(item,'finance'));
});

test('Older servers keep the public route without a batch snapshot downgrade',()=>{
 const observation=locatorObservation('https://x.com/fixture/status/42');
 const supplied=draft({mode:'page',sensitivity:'restricted',acquisition:'none',observation,downloadAttachments:true,
  suppliedTweet:{status_id:'42',handle:'fixture',text:'Focal',published_at:now,attachments:[],privacy:'protected'}});
 assert.throws(()=>build(supplied),/updated server/);
 const caps={...rich,suppliedTweet:true};
 assert.throws(()=>build({...supplied,sensitivity:'public'},caps),/Restricted posts/);
 assert.throws(()=>build({...supplied,acquisition:'server_if_allowed'},caps),/Restricted posts/);
 const item=build(supplied,caps).items[0];
 assert.equal(item.supplied_tweet.text,'Focal');
 assert.equal(item.download_attachments,true);
 assert.equal(item.snapshot,undefined);
 const publicItem=build(draft({observation,sensitivity:'public',tweetMedia:'all'})).items[0];
 assert.equal(publicItem.acquisition_policy,'server_if_allowed');
 assert.equal(publicItem.tweet_snapshot_fallback,undefined);
 assert.equal(publicItem.snapshot,undefined);
});

test('Only genuine page titles travel with the capture',()=>{
    const title=(url,label)=>build(draft({observation:locatorObservation(url,label)})).items[0].metadata?.title;
    const site='https://example.org/article';
    assert.equal(title(site,'Article headline'),'Article headline');
    assert.equal(title(site,'   '),undefined);
    assert.equal(title(site,site),undefined);
    assert.equal(title('https://x.com/fixture/status/42','Fixture on X'),undefined);
});
