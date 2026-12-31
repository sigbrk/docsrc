// Generate actual built-client bytes, not hand-authored request examples.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { richCapabilities, envelope, receipt } from '../dist/js/contracts.js';
import { contentObservation, locatorObservation } from '../dist/js/extraction.js';
import { outcome } from '../dist/js/receipt-status.js';
const capabilities=JSON.parse(readFileSync(process.argv[2],'utf8'));
const partial=JSON.parse(readFileSync(process.argv[3],'utf8'));
const caps=richCapabilities({...capabilities,supplied_tweet:true}), destination='fixture.reference';
const time='2026-12-06T12:00:00Z', key='12345678-1234-4123-8123-123456789abc';
const obs=(url)=>({...locatorObservation(url,'Fixture'),observed_at:time});
const snap=(url,scope,content)=>({...obs(url),snapshot:{scope,format:'text',content,extractor:'fixture',extractor_version:'1',truncated:false,warnings:[]}});
const draft=(options)=>({destination,mode:'url',sensitivity:'public',acquisition:'server_if_allowed',note:'Fixture only',tags:['test'],confidence:'medium',rationale:'Synthetic rationale',handling:'retain',observation:obs('https://example.org/article'),confirmed:true,...options});
const cases={
 'url':draft({}),
 'bookmark':draft({mode:'bookmark',acquisition:'none'}),
 'article-hybrid':draft({mode:'auto',observation:{...snap('https://example.org/article','article_extract','Observed article'),profile_hint:'article',warnings:['media_not_archived']}}),
 'selection':draft({mode:'selection',acquisition:'none',observation:snap('https://example.org/article','selection','  Exact selection 😀\n')}),
 'tweet':draft({mode:'page',acquisition:'none',observation:snap('https://x.com/fixture/status/42','visible_post','Focal post only')}),
 'supplied-tweet':draft({mode:'page',acquisition:'none',sensitivity:'restricted',downloadAttachments:true,
  observation:obs('https://x.com/fixture/status/42'),suppliedTweet:{status_id:'42',handle:'fixture',text:'Evidence',
  published_at:time,attachments:[],privacy:'protected'}}),
 'tweet-with-captions':draft({mode:'auto',observation:obs('https://x.com/fixture/status/42'),tweetCaptionLanguage:'en'}),
 'youtube':draft({mode:'auto',observation:obs('https://www.youtube.com/watch?v=abcdefghijk')}),
 'pdf':draft({mode:'auto',observation:obs('https://example.org/fixture.pdf')}),
 'text':draft({mode:'content',acquisition:'none',observation:contentObservation('  Supplied text\n日本語')}),
 'paired':draft({mode:'paired',observation:contentObservation('  Supplied text\n日本語','https://example.org/article')}),
 'stage':draft({mode:'page',sensitivity:'restricted',handling:'stage',acquisition:'none',observation:snap('https://example.org/article','article_extract','Staged snapshot')}),
 'community-selection':draft({mode:'selection',acquisition:'none',observation:snap('https://reddit.com/r/example/comments/123','selection','Forum excerpt')})
};
const parsed=receipt(partial,partial.destination,partial.capture_id,partial.request_key,partial.items[0].client_item_id);
assert.equal(outcome(parsed.items[0],true).label,'Partially saved');
const generated=Object.fromEntries(Object.entries(cases).map(([name,d])=>[name,envelope(d,caps,key,time)]));
process.stdout.write(JSON.stringify(generated));
