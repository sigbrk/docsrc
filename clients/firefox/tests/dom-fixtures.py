"""Offline DOM qualification in Chromium only. Does NOT test Firefox WebExtension APIs."""
from pathlib import Path
import subprocess
from playwright.sync_api import sync_playwright

root=Path(__file__).resolve().parents[1]
source=subprocess.check_output(['node','--input-type=module','-e',"import {readPage} from './dist/js/extraction.js'; process.stdout.write(readPage.toString())"],cwd=root,text=True)
fixtures=root/'tests'/'fixtures'
count=0
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path='/usr/bin/chromium',headless=True,args=['--no-sandbox'])
    page=browser.new_page()
    mapping={
        'https://example.org/article':'article.html',
        'https://x.com/example/status/42':'tweet.html',
        'https://www.youtube.com/watch?v=abcdefghijk':'video.html',
    }
    requests=[]
    def route(r):
        requests.append(r.request.url)
        if r.request.url in mapping:r.fulfill(status=200,content_type='text/html',body=(fixtures/mapping[r.request.url]).read_text())
        else:r.abort()
    page.route('**/*',route)
    def run(mode,profile='generic',source_id='',limit=1048576,allow_private=True,expected=None):
        start=len(requests)
        result=page.evaluate(f'args => ({source})(...args)',[expected or page.url,mode,profile,source_id,limit,allow_private])
        assert len(requests)==start, 'unexpected extractor network traffic'
        return result
    page.set_content((fixtures/'article.html').read_text())
    r=run('page');assert 'Example heading' in r['text'] and 'visible' in r['text'] and '42' in r['text'];assert not any(x in r['text'] for x in ('NAV_SECRET','HIDDEN_SECRET','DISPLAY_SECRET','INPUT_SECRET','TEXTAREA_SECRET','ARIA_SECRET','SCRIPT_SECRET','FOOTER_SECRET'));assert 'script' in r['text'];assert r['scope']=='article_extract';count+=1
    page.evaluate("""() => {const range=document.createRange();range.selectNodeContents(document.getElementById('excerpt'));getSelection().removeAllRanges();getSelection().addRange(range)}""")
    r=run('selection');assert r['text']=='Exact selected 😀 text.';assert not r['truncated'];count+=1
    r=run('selection',limit=5);assert 'error' in r;count+=1
    r=run('page',limit=12);assert r['truncated'] and len(r['text'].encode())<=12;count+=1
    r=run('page',expected='https://example.org/wrong');assert 'error' in r;count+=1
    page.evaluate("""() => {const f=document.createElement('input');f.type='password';document.body.appendChild(f)}""");assert 'visible' in run('page',allow_private=False)['text'];assert not run('page')['privateSignals'];count+=1
    page.set_content('<article><div class="available-content"><div class="body markup"><p>Newsletter first paragraph.</p><p>Second paragraph.</p></div></div></article><article>Recommendation</article><div role="dialog"><input type="password"></div><div data-testid="paywall">Subscribe</div><div contenteditable="true">Unsent comment</div>')
    result = run('page', allow_private=False)
    assert result['text'] == 'Newsletter first paragraph.\n\nSecond paragraph.' and not result['privateSignals'], result
    count += 1
    page.set_content((fixtures/'tweet.html').read_text());r=run('page','tweet','42');assert r['scope']=='visible_post' and r['text']=='Correct focal post 42.';assert 'quoted_posts_replies_thread_media_omitted' in r['warnings'];count+=1
    assert 'error' in run('page','tweet','100');count+=1
    page.set_content('''<article data-testid="tweet">
      <a href="https://x.com/example/status/42"><time>Nov 1</time></a>
      <div data-testid="tweetText"><div data-testid="longformRichTextComponent">
        A long regular post with an <a href="https://x.com/i/article/99">article link</a>.
      </div></div></article>''')
    assert run('page','tweet','42')['scope']=='visible_post';count+=1
    page.set_content((fixtures/'x-article.html').read_text())
    meta=run('metadata','tweet','42')
    assert meta['xArticle']=='ready' and meta['title']=='A long-form article' and meta['author']=='@alex'
    result=run('page','tweet','42')
    body=result['text']
    assert result['scope']=='article_extract' and result['format']=='markdown' and result['published']=='2026-11-01T10:00:00Z'
    assert body.index('FIXTUREcover')<body.index('First visible article paragraph.')<body.index('FIXTUREbody')<body.index('Last visible article paragraph.')
    assert 'Visible caption.' in body and 'format=jpg&name=large' in body
    assert not any(value in body for value in ('Short preview','Another reader','Unrelated article','Unsent draft',
                                                'Quoted post','Hidden body','secret','unapproved.png'))
    count+=1
    page.evaluate("""() => {
        const reader = document.querySelector('[data-testid="twitterArticleReadView"]');
        reader.replaceChildren();
        reader.dataset.testid = 'twitterArticlePreview';
    }""")
    result=run('page','tweet','42')
    assert result['xArticle']=='open_required' and 'error' in result and 'text' not in result
    count+=1
    page.set_content((fixtures/'video.html').read_text());r=run('metadata','youtube','abcdefghijk');assert 'text' not in r and r['author']=='Example channel';assert 'error' in run('page','youtube','abcdefghijk');count+=1
    browser.close()
print(f'{count} offline DOM fixture checks passed in Chromium (not Firefox).')
