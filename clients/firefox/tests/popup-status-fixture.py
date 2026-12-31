"""Offline popup UI smoke with mocked extension messaging in Chromium, not Firefox."""
from pathlib import Path
import os
import base64
import re
from functools import lru_cache
from playwright.sync_api import sync_playwright, expect

root = Path(__file__).resolve().parents[1] / 'dist'
capabilities = {
    'version': 2, 'captureTags': True, 'captureBookmarkOnSave': True, 'destinations': [{'id': 'fixture.reference', 'label': 'Fixture',
    'profiles': ['generic', 'content'], 'intents': ['link_only', 'content_only'],
    'acquisition': ['none'], 'assessment': False, 'handling': ['retain','stage'],
    'sensitivity': ['unknown', 'restricted', 'public']}], 'limits': {},
}
entry = {'id': '12345678-1234-4123-8123-123456789abc', 'destination': 'fixture.reference',
         'checkedAt': 1765000000000, 'stale': False,
         'outcome': {'label': 'Submitted', 'detail': 'Accepted by server; awaiting processing.'},
         'items': [{'id': 'abcdefab-1234-4123-8123-123456789abc', 'kind': 'url', 'state': 'queued'}]}
state = {'connected': True, 'viewBinding':'fixture-binding', 'activeProfile':'fixture', 'capabilities': capabilities, 'recent': [entry], 'last': entry,
         'options': {'destination': 'fixture.reference', 'publicDefault': False}}
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.environ.get('CAPTURE_TEST_CHROMIUM','/usr/bin/chromium'), headless=True, args=['--no-sandbox'])
    page = browser.new_page()
    messages = []
    rejection = 'YouTube caption download failed (HTTP 429). Retry later.'
    def send(message):
        messages.append(message['type'])
        if message['type'] == 'target':
            return {'ok': True, 'value': {'mode': 'bookmark', 'url': 'https://example.org/article', 'title': 'Fixture'}}
        if message['type'] == 'captureTags':
            assert message['viewBinding']=='fixture-binding' and message['profileId']=='fixture'
            return {'ok':True,'value':{'tags':['research/ai','finance','research'],'truncated':False}}
        if message['type'] == 'submit':
            draft=message['draft']
            assert draft['note']=='Draft survives refresh' and draft['tags']==['research/ai','finance']
            assert draft['confidence']=='unassessed' and draft['rationale']=='' and draft['handling']=='stage'
            assert draft['bookmarkOnSave'] is True
            if messages.count('submit') == 1:
                failed = {**entry, 'id':draft['clientKey'], 'rejected':True, 'stale':False,
                          'items':[], 'outcome':{'label':'Failed','detail':'Stage · '+rejection}}
                return {'ok':True,'value':{**state,'last':failed,'recent':[failed],'submissionError':rejection}}
            return {'ok':True,'value':{**state,'completedCapture':draft['clientKey']}}
        if message['type'] == 'refresh':
            entry.update(outcome={'label': 'Saved', 'detail': 'Bookmark committed; no source retrieval.'})
            entry['items'][0]['state'] = 'registered'
        return {'ok': True, 'value': state}
    page.expose_function('fixtureMessage', send)
    # Use an in-memory DOM and real compiled ESM. Browser policy blocks even
    # intercepted HTTPS navigation in this test environment.
    html = (root/'popup.html').read_text()
    html = re.sub(r'<script[^>]*src="js/popup.js"[^>]*></script>', '', html)
    page.route('**/*', lambda route: route.abort())
    page.set_content(html)
    page.add_style_tag(content='\n'.join((root/name).read_text() for name in ('ui.css','style.css')))
    page.evaluate("""() => {
        let onMessage, pending=[];
        globalThis.setPending=entries=>{
            pending=entries;
            onMessage({type:'outboxChanged'},{id:'fixture'});
        };
        globalThis.browser={runtime:{id:'fixture',onMessage:{addListener:fn=>onMessage=fn},sendMessage:message=>{
            if (message.type==='pendingCaptures') return Promise.resolve({ok:true,value:pending});
            return fixtureMessage(message);
        }}};
        if (!crypto.randomUUID) Object.defineProperty(crypto, 'randomUUID', {value:()=> '12345678-1234-4123-8123-123456789abc'});
    }""")
    @lru_cache(None)
    def module_url(filename):
        source = (root/'js'/filename).read_text()
        source = re.sub(r"from ['\"]\./([^'\"]+)['\"]", lambda m: "from '" + module_url(m[1]) + "'", source)
        return 'data:text/javascript;base64,' + base64.b64encode(source.encode()).decode()
    page.evaluate('url => import(url)', module_url('popup.js'))
    expect(page.locator('.receipt-label')).to_have_text('Saved')
    expect(page.locator('#capturePanel')).to_be_visible()
    assert messages.count('popupState') == messages.count('target') == messages.count('refreshConnection') == messages.count('refresh') == 1, messages
    expect(page.locator('#tags')).to_be_visible()
    expect(page.locator('#note')).to_be_visible()
    expect(page.locator('#note')).to_have_accessible_description(re.compile('Forward and Save & forward share it'))
    expect(page.get_by_text('Save and Stage keep this private.', exact=False)).to_have_count(0)
    bookmark=page.locator('#annotations #bookmarkOnSave')
    expect(bookmark).to_be_visible()
    assert bookmark.evaluate("input => Boolean(input.compareDocumentPosition(document.getElementById('tags')) & Node.DOCUMENT_POSITION_FOLLOWING)")
    bookmark.check()
    page.emulate_media(reduced_motion='no-preference')
    page.evaluate("""() => {
        globalThis.fixtureCapture={
            id:'inflight',label:'Video fixture',destination:'fixture.reference',base:'http://127.0.0.1:8765',
            attempts:1,nextAt:0,blocked:false,working:true,operation:'Save and bookmark',
            progress:{startedAt:Date.now()},message:'Waiting for Docsrc…'
        };
        setPending([fixtureCapture]);
    }""")
    expect(page.locator('#captureSteps [aria-current=step] strong')).to_have_text('Waiting for Docsrc')
    expect(page.locator('#captureOperation')).to_have_text('Save and bookmark')
    expect(page.locator('#captureProgress progress')).to_have_count(0)
    for phase, label in [('saving','Saving to library'),('forwarding','Queuing for forwarding')]:
        page.evaluate("""([phase,label])=>{
            fixtureCapture.progress.phase=phase;
            fixtureCapture.progress.phases=['preparing',phase];
            fixtureCapture.message=label+'…';
            setPending([fixtureCapture]);
        }""",[phase,label])
        expect(page.locator('#captureSteps strong')).to_have_text(['Waiting for Docsrc',label])
        expect(page.locator('#captureSteps [aria-current=step] strong')).to_have_text(label)
    page.emulate_media(reduced_motion='reduce')
    page.set_viewport_size({"width":300,"height":300})
    page.evaluate("""() => {
        fixtureCapture.progress.phase='transcribing';
        fixtureCapture.progress.phases=['preparing','acquiring','captions','media','preparing_audio','transcribing'];
        fixtureCapture.message='Transcribing with Whisper…';
        setPending([fixtureCapture]);
    }""")
    expect(page.locator('#capturePhase')).to_have_text('Transcribing with Whisper…')
    expect(page.locator('#captureSteps [aria-current=step] strong')).to_have_text('Transcribing with Whisper')
    expect(page.locator('#captureSteps [aria-current=step]')).to_be_in_viewport()
    expect(page.locator('#captureSteps strong')).to_have_text([
        'Waiting for Docsrc','Retrieving source','Looking for captions','Downloading media',
        'Preparing audio for Whisper','Transcribing with Whisper'])
    expect(page.locator('#captureSteps [data-tone=good]')).to_have_count(5)
    expect(page.locator('#captureOperation')).to_have_text('Save and bookmark')
    assert page.evaluate("document.documentElement.scrollWidth===innerWidth")
    assert page.locator('#captureSteps').evaluate("""list => {
        const rows=[...list.children];
        return rows.every((row,i) => i===0 || row.offsetTop>rows[i-1].offsetTop);
    }""")
    elapsed=page.locator('#captureElapsed').text_content()
    page.wait_for_function('before => document.getElementById("captureElapsed").textContent!==before', arg=elapsed)
    page.evaluate("""() => {
        delete fixtureCapture.progress.phase;
        fixtureCapture.message='Confirming receipt…';
        setPending([fixtureCapture]);
    }""")
    expect(page.locator('#captureSteps li').last).to_have_attribute('data-tone','neutral')
    expect(page.locator('#capturePhase')).to_be_visible()
    expect(page.locator('#capturePhase')).to_have_text('Confirming receipt…')
    page.set_viewport_size({"width":440,"height":650})
    page.evaluate('() => setPending([])')
    expect(page.locator('#captureProgress')).to_be_hidden()
    page.locator('#note').fill('Draft survives refresh')
    entry['stale'] = True
    page.locator('#refresh').click()
    expect(page.locator('.receipt-label')).to_have_text('Status unavailable')
    expect(page.locator('.receipt-detail')).to_contain_text('Last known: Saved')
    expect(page.locator('#note')).to_have_value('Draft survives refresh')
    assert messages.count('refresh') == 2, messages
    page.locator('#tags').fill('research/a')
    expect(page.locator('#tagSuggestions')).to_be_visible()
    page.locator('#tags').press('ArrowDown')
    page.locator('#tags').press('Enter')
    expect(page.locator('#tags')).to_have_value('research/ai, ')
    page.locator('#tags').fill('research/ai, fin')
    page.get_by_role('option',name='finance',exact=True).click()
    expect(page.locator('#tags')).to_have_value('research/ai, finance, ')
    assert messages.count('captureTags')==1
    expect(page.locator('#stageSubmit')).to_have_text('Send to staging')
    page.locator('#stageSubmit').click()
    expect(page.locator('#notice')).to_have_text(rejection)
    expect(page.locator('#captureProgress')).to_be_hidden()
    assert page.locator('body').inner_text().count('HTTP 429') == 1
    expect(page.locator('#note')).to_have_value('Draft survives refresh')
    page.locator('#stageSubmit').click()
    expect(page.locator('#notice')).to_have_text('Capture submitted.')
    expect(page.locator('#note')).to_have_value('')
    assert messages[-1]=='submit',messages
    # Exercise the compiled scope resolver and popup with a sidebar selection
    # that excludes the active (and only natively highlighted) post.
    page.evaluate("""async ([batchUrl,popupUrl])=>{
        const {scopes}=await import(batchUrl);
        const {setupBatch}=await import(popupUrl);
        const tabs=[1,2,3].map(id=>({id,windowId:8,url:'https://x.com/test/status/'+id}));
        browser.permissions={contains:async()=>true};
        browser.tabs={query:async q=>q.active||q.highlighted?[tabs[0]]:tabs};
        browser.runtime.sendMessage=async (m,request)=>{
            // Deliver the response on a later task, like Firefox messaging.
            await new Promise(resolve=>setTimeout(resolve,0));
            if(request)return {version:1,tabIds:window.selection||[2,3]};
            if(m.type==='batchStatus')return {ok:true,value:{batch:window.result,canDismiss:true,canClose:false,running:false}};
            if(m.type==='batchDismiss'){window.dismissed=m.id;window.result=null;return {ok:true};}
            if(m.type==='batchStart'){
                window.submission=m;
                window.result={id:m.id,media:true,rows:[2,3].map(status=>({tabs:[{status}],state:'saved',label:'Fixture'}))};
                return {ok:true};
            }
            const {selected,all}=await scopes(undefined,m.selected!==false);
            if(m.type==='batchCounts')return {ok:true,value:{selected:selected.length,all:all.length}};
            if(m.type==='batchPreview')return {ok:true,value:{id:'preview',activeTab:1,rows:(m.selected?selected:all)
                .map(tab=>({tabs:[tab],binding:window.mixed&&tab.id===3?'other':'fixture',
                    label:window.mixed&&tab.id===3?'Other':'Fixture',attachments:[],supported:true,
                    saved:tab.id===1,privacy:tab.id===3?'protected':tab.id===2?'public':'uncertain'}))}};
        };
        await setupBatch(true,()=>document.querySelector('#tweetMedia').dispatchEvent(new Event('input')));
    }""", [module_url('batch.js'),module_url('batch-popup.js')])
    expect(page.locator('#batchScopes,#batchSelected,#batchAll')).to_have_count(0)
    expect(page.locator('#include0')).to_have_text('Remove')
    expect(page.locator('#include1')).to_have_text('Remove')
    expect(page.locator('#submit')).to_have_text('Save 2 posts')
    expect(page.locator('#batchReview input[type=checkbox]')).to_have_count(0)
    expect(page.locator('#batchRows')).not_to_contain_text('I confirm')
    expect(page.locator('#batchReview')).to_be_visible()
    page.evaluate('window.selection=[1,2,3]')
    page.locator('#batchRefresh').click()
    expect(page.locator('#include2')).to_be_attached()
    expect(page.locator('#submit')).to_have_text('Save 2 posts')
    page.locator('#batchReview summary').click()
    page.locator('#batchReprocess').click()
    expect(page.locator('#submit')).to_have_text('Save 3 posts')
    page.locator('#include1').click()
    page.locator('#include2').click()
    expect(page.locator('#stageSubmit')).to_have_text('Stage 1 post')
    page.locator('#include0').click()
    expect(page.locator('#submit')).to_be_disabled()
    page.evaluate('window.mixed=true;window.selection=[2,3]')
    page.locator('#batchRefresh').click()
    expect(page.locator('#batchRows h3')).to_have_text(['Fixture','Other'])
    expect(page.locator('#include0')).to_be_visible()
    expect(page.locator('#include0')).to_have_text('Include')
    expect(page.locator('#include1')).to_have_text('Include')
    expect(page.locator('#submit')).to_be_disabled()
    page.locator('#include1').click()
    expect(page.locator('#submit')).to_have_text('Save 1 post')
    expect(page.locator('#submit')).to_be_enabled()
    page.evaluate('window.mixed=false')
    page.locator('#batchRefresh').click()
    expect(page.locator('#submit')).to_have_text('Save 2 posts')
    page.locator('#submit').click()
    page.wait_for_function('!!window.submission')
    assert page.evaluate('submission.included')==[True,True]
    assert not page.evaluate("'choices' in submission")
    assert page.evaluate('submission.options.handling')=='retain'
    expect(page.locator('#batchDismiss')).to_be_visible()
    expect(page.locator('#batchClose')).to_be_hidden()
    page.locator('#batchDismiss').click()
    expect(page.locator('#batchProgress')).to_be_hidden()
    assert page.evaluate('window.dismissed')=='preview'
    expect(page.locator('#batchPanel')).to_be_hidden()
    browser.close()
print('Offline popup fixture passed: bookmark placement, progress ladder, preserved draft and receipt refresh (Chromium).')
