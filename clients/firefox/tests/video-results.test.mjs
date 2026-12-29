import test from 'node:test';
import assert from 'node:assert/strict';
import {videoResults,videoSteps} from '../dist/js/video-results.js';
import {redactReceipt,outcome} from '../dist/js/receipt-status.js';

test('video and caption diagnostics are independent and exclude provider data',()=>{
    const item={state:'registered',handling_intent:'retain',reference_state:'saved',native_commit_verified:true,
        version_id:'fixture',coverage:'partial',retention:'available',disposition:'retained',retrieval_state:'complete',
        video_results:[{video:'skipped',captions:['retrieved'],url:'private'},
            {video:'downloaded',captions:['download_failed','private'],http_status:403,debug:'private'}]};
    const clean=redactReceipt({items:[item]}).items[0];
    assert.doesNotMatch(JSON.stringify(clean),/private/);
    assert.deepEqual(videoSteps(clean.video_results).map(s=>s.tone),['neutral','good','good','warn']);
    assert.equal(outcome(clean,true).label,'Saved');
    assert.match(outcome(clean,true).detail,/Captions detected, but the download failed. HTTP 403/);
    assert.equal(videoResults([{video:'failed',captions:['constructor']}]),undefined);
    assert.deepEqual(videoSteps(videoResults([{video:'not_detected',captions:['no_video']}])),[]);
    assert.equal(videoSteps(videoResults([{video:'not_detected',captions:['inventory_unavailable']}]))[0].tone,'warn');
});

test('broadcast replay outcomes are distinct from missing video attachments',()=>{
    const steps=videoSteps(videoResults([{video:'broadcast',captions:['broadcast_not_ended']}]));
    assert.equal(steps[0].text,'X broadcast detected');
    assert.equal(steps[1].tone,'warn');
    assert.match(steps[1].text,/replay available/);
});

test('retained speech with suspect timestamps is a visible warning',()=>{
    const steps=videoSteps(videoResults([{video:'broadcast',captions:['transcribed','timing_warning']}]));
    assert.equal(steps[1].tone,'warn');
    assert.match(steps[1].text,/Transcribed.*Operations.*Capture diagnostics/);
});
