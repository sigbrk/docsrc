"""Offline popup UI smoke with mocked extension messaging in Chromium, not Firefox."""
from pathlib import Path
import os
import base64
import re
from functools import lru_cache
from playwright.sync_api import sync_playwright, expect

root = Path(__file__).resolve().parents[1] / 'dist'
capabilities = {
    'version': 2, 'captureTags': True, 'destinations': [{'id': 'fixture.reference', 'label': 'Fixture',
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
    page.add_style_tag(content=(root/'ui.css').read_text()+'\n'+(root/'style.css').read_text())
    page.evaluate("""() => {
        globalThis.browser={runtime:{sendMessage:message=>fixtureMessage(message)}};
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
    expect(page.locator('#sourcePanel')).to_be_hidden()
    assert messages[-1]=='submit',messages
    browser.close()
print('Offline popup fixture passed: reopening refresh, stale display, preserved draft (mock messaging, Chromium).')
