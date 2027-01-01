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
        'https://letter.substack.com/p/outlook':'article.html',
        'https://x.com/example/status/42':'tweet.html',
        'https://x.com/alex/status/42':'x-article-reader.html',
        'https://x.com/alex/article/42':'x-article-reader.html',
        'https://x.com/i/article/2134088750091386880':'x-article.html',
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
    result = run('auto', allow_private=False)
    assert result['text'] == 'Newsletter first paragraph.\n\nSecond paragraph.' and not result['privateSignals'], result
    count += 1
    page.set_content("""<title>Inbox</title><article><header><h1>Subscriber <em>outlook</em><span hidden>Hidden</span></h1>
        <div class="byline-names"><a rel="author">Casey Writer<span aria-hidden="true">Hidden</span></a></div><time datetime="2026-11-20">20 Nov</time></header>
        <div class="available-content"><div class="body markup"><p>Full article.</p></div></div></article>
        <article><h1>Recommendation</h1><a rel="author">Other Author</a></article>""")
    result=run('auto')
    assert result['title']=='Subscriber outlook' and result.get('author')=='Casey Writer',result
    assert result['text']=='Full article.' and result['published']=='2026-11-20'
    page.evaluate("""() => document.querySelector('header').insertAdjacentHTML('beforeend','<a rel="author">Second Writer</a>')""")
    assert not run('page').get('author')
    count+=1
    page.goto('https://letter.substack.com/p/outlook')
    body='<div class="available-content"><div class="body markup"><p>Subscriber text.</p></div></div>'
    page.set_content('<title>Market Outlook - by Casey Writer</title><div class="post-header"><h1 class="post-title">Market Outlook</h1></div>'+body+'<article><a rel="author">Recommended Writer</a></article>')
    for mode in ('page','auto'):
        result=run(mode)
        assert result.get('author')=='Casey Writer' and result['title']=='Market Outlook' and result['text']=='Subscriber text.',result
        count+=1
    page.set_content('<title>Inbox</title><script type="application/ld+json">{"@graph":[{"@type":"Article","url":"https://letter.substack.com/p/other","author":{"name":"Other"}},{"@type":"NewsArticle","url":"https://letter.substack.com/p/outlook","headline":"Market Outlook","author":[{"@type":"Person","name":"Casey Writer"}],"datePublished":"2026-12-24","articleBody":"NOT VISIBLE"}]}</script>'+body)
    result=run('page')
    assert result.get('author')=='Casey Writer' and result['published']=='2026-12-24' and result['title']=='Market Outlook' and result['text']=='Subscriber text.',result
    count+=1
    paid='<script type="application/ld+json">{"@type":"NewsArticle","url":"/p/outlook","isAccessibleForFree":false}</script>'
    page.set_content(paid+body.replace('<p>', '<h2>First <em>section</em></h2><p>One</p><p>'))
    assert run('metadata')['privateSignals']
    assert run('page')['text']=='## First section\n\nOne\n\nSubscriber text.'
    page.set_content(paid+body+'<div class="paywall">Subscribe</div>')
    assert 'error' in run('page')
    page.set_content(paid.replace('/outlook','/other')+body)
    assert not run('metadata')['privateSignals']
    page.set_content('<meta property="article:content_tier" content="locked">'+body)
    assert run('metadata')['privateSignals']
    assert 'error' in run('page',limit=6)
    page.set_content(paid+'<main><h1>Only title</h1></main>')
    assert 'error' in run('page')
    page.set_content(paid.replace('false','true')+body)
    assert not run('metadata')['privateSignals']
    count+=8
    page.set_content('<meta name="author" content="Taylor Writer"><meta property="og:title" content="Analysis">'+body)
    result=run('page')
    assert result.get('author')=='Taylor Writer' and result['title']=='Analysis',result
    count+=1
    page.set_content('<div class="post-header"><div class="byline-names"><a href="/@writer">Pat Writer</a></div></div>'+body)
    assert run('page').get('author')=='Pat Writer'
    count+=1
    page.set_content('<meta property="article:author" content="https://substack.com/@casey"><title>Outlook - by Casey Writer</title><article itemprop="articleBody">'+body+'<p>Recommendations</p></article>')
    result=run('page')
    assert result.get('author')=='Casey Writer' and result['text']=='Subscriber text.',result
    count+=1
    page.goto('https://example.org/article')
    page.set_content('<title>Generic - by Unknown</title>'+body)
    assert not run('page').get('author')
    count+=1
    page.goto('https://x.com/example/status/42');r=run('page','tweet','42');assert r['scope']=='visible_post' and r['text']=='Correct focal post 42.';assert 'quoted_posts_replies_thread_media_omitted' in r['warnings'];count+=1
    result=run('auto','tweet','42');assert result['scope']=='visible_post' and result['text']=='Correct focal post 42.';count+=1
    # X can wrap a quoted status in a clickable div without a quoteTweet test ID.
    page.evaluate("""() => {
        const quote = document.querySelector('[role="link"]');
        quote.innerHTML = '<a href="/quoted/status/99"><time>Earlier</time></a>' +
            '<div data-testid="twitterArticlePreview"><div data-testid="article-cover-image">Cover</div>' +
            '<div data-testid="twitter-article-title">Quoted article</div></div>';
    }""")
    assert not run('metadata','tweet','42').get('xArticle')
    for mode in ('auto','page'):
        result=run(mode,'tweet','42')
        assert result['scope']=='visible_post' and result['text']=='Correct focal post 42.', result
        assert result['author']=='@example' and not result.get('xArticle')
        count+=1
    assert 'error' in run('page','tweet','100');count+=1
    page.set_content('''<article data-testid="tweet"><a href="/example/status/42"><time>Now</time></a>
      <div data-testid="User-Name">Example <svg data-testid="icon-lock"></svg></div>
      <div data-testid="tweetText">Text from a protected account.</div></article>''')
    result=run('auto','tweet','42',allow_private=False);assert result['privateSignals'] and 'text' not in result;count+=1
    page.set_content('''<article data-testid="tweet">
      <a href="https://x.com/example/status/42"><time>Nov 1</time></a>
      <div data-testid="tweetText"><div data-testid="longformRichTextComponent">
        A long regular post with <a href="https://x.com/example/status/99">another post</a>,
        <a href="https://x.com.evil.example/i/article/123">a lookalike</a>,
        <a href="https://x.com/i/article/123/status/99">a longer path</a>,
        <a href="http://x.com/i/article/123">an HTTP link</a> and
        <a href="https://t.co/link" title="https://x.com/example/status/123">a shortened post link</a>.
        <span hidden>https://x.com/i/article/11</span>
        <div data-testid="quoteTweet"><a href="https://x.com/i/article/22">quoted article</a></div>
      </div></div></article>
      <article data-testid="tweet"><a href="https://x.com/other/status/99"><time>Nov 1</time></a>
        <div data-testid="tweetText"><a href="https://x.com/i/article/33">replied article</a></div></article>''')
    assert run('page','tweet','42')['scope']=='visible_post';count+=1
    article_url='https://x.com/i/article/2134088750091386880'
    for link in (f'<a href="{article_url}?s=20">Read the article</a>',
                 f'<a href="https://t.co/fixture" title="{article_url}">x.com/i/article/…</a>',
                 f'<span>{article_url}?s=20</span>'):
        page.set_content(f'''<article data-testid="tweet"><a href="https://x.com/example/status/42"><time>Nov 1</time></a>
          <div data-testid="tweetText">Short teaser. {link}</div></article>''')
        result=run('page','tweet','42')
        assert result['scope']=='visible_post' and not result.get('xArticle') and 'Short teaser' in result['text']
        count+=1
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
    page.evaluate('''() => document.querySelector('[data-testid="tweet"] time').remove()''')
    result=run('page','tweet','42')
    assert result['xArticle']=='ready' and result['text']==body
    count+=1
    page.set_content((fixtures/'x-article.html').read_text())
    page.evaluate("""() => {
        const reader = document.querySelector('[data-testid="twitterArticleReadView"]');
        reader.replaceChildren();
        reader.dataset.testid = 'twitterArticlePreview';
    }""")
    result=run('page','tweet','42')
    assert result['xArticle']=='open_required' and 'error' in result and 'text' not in result
    count+=1
    page.goto(article_url)
    page.evaluate('''() => {
        const primary = document.querySelector('[data-testid="primaryColumn"]');
        primary.prepend(primary.querySelector('[data-testid="twitterArticleReadView"]'));
    }''')
    result=run('page','article','2134088750091386880')
    assert result['xArticle']=='ready' and 'Last visible article paragraph.' in result['text'] and 'An unrelated reply' not in result['text']
    page.evaluate('''() => document.querySelector('[data-testid="primaryColumn"]').replaceChildren('Sign in to continue')''')
    result=run('page','article','2134088750091386880')
    assert result['xArticle']=='open_required' and 'error' in result and 'text' not in result;count+=1
    for url, profile in (('https://x.com/alex/status/42', 'tweet'), ('https://x.com/alex/article/42', 'article')):
        page.goto(url)
        meta=run('metadata',profile,'42')
        result=run('auto',profile,'42')
        assert meta['xArticle']=='ready' and meta['title']=='A visible X Article' and meta['author']=='@alex', meta
        body=result['text']
        assert result['scope']=='article_extract' and result['format']=='markdown'
        assert body.index('FIXTUREcover')<body.index('First visible article paragraph.')<body.index('FIXTUREbody')<body.index('Last visible article paragraph.')
        assert not any(x in body for x in ('45 likes', 'An unrelated reply', 'Embedded post', 'Hidden article draft'))
        count+=1
    page.goto('https://x.com/alex/status/42')
    page.evaluate('''() => {
        const img = document.querySelector('[data-article-part="body"] figure img');
        const link = document.createElement('a');
        link.href = '/alex/article/42/media/101?s=20';
        link.setAttribute('role','link');
        img.setAttribute('aria-hidden','true');
        img.src = 'data:,placeholder';
        img.replaceWith(link);
        link.append(img);
    }''')
    result=run('page','tweet','42')
    assert '![Article image](<https://x.com/alex/article/42/media/101>)' in result['text']
    page.evaluate('''() => {document.querySelector('figure a').href='/other/article/77/media/101';}''')
    result=run('page','tweet','42')
    assert '/article/77/media/' not in result['text']
    count+=1
    page.evaluate("""() => document.querySelector('article > a[href="/alex/status/42"]')?.remove()""")
    assert run('page','tweet','42')['xArticle']=='ready';count+=1
    page.evaluate("""() => document.querySelector('[data-article-part="body"]').remove()""")
    result=run('page','tweet','42')
    assert result['xArticle']=='open_required' and 'error' in result and 'text' not in result;count+=1
    page.set_content((fixtures/'video.html').read_text());r=run('auto','youtube','abcdefghijk');assert 'text' not in r and r['author']=='Example channel';assert 'error' in run('page','youtube','abcdefghijk');count+=1
    page.set_content('<main><input type="password"></main>');r=run('auto',allow_private=False);assert 'error' in r and r['privateSignals'] and 'text' not in r;count+=1
    page.goto("https://x.com/example/status/42")
    page.set_content("""<article data-testid="tweet">
        <a href="/example/status/42"><time datetime="2025-01-01T00:00:00Z">today</time></a>
        <div data-testid="User-Name"><a href="/example"><span>Writer</span></a></div>
        <img src="/avatar">
        <div data-testid="tweetPhoto"><img alt="one" src="https://pbs.twimg.com/media/first?format=jpg&amp;name=small"></div>
        <div data-testid="tweetPhoto"><img alt="two" src="https://pbs.twimg.com/media/second.jpg"></div>
        <div data-testid="quoteTweet"><div data-testid="tweetPhoto"><img src="/not-owned"></div></div>
        <div data-testid="card.wrapper"><div data-testid="tweetPhoto"><img src="/card"></div></div>
        <div data-testid="videoPlayer"><video src="blob:https://x.com/local" poster="https://pbs.twimg.com/media/poster.jpg"></video></div>
        <video preload="none" src="https://video.twimg.com/tweet_video/ok.mp4"></video>
        </article><article data-testid="tweet"><div data-testid="tweetPhoto"><img src="/other"></div></article>""")
    post=run('batch','tweet','42')['batchPost']
    assert post['privacy']=='uncertain' and not post['text'] and post['display_name']=='Writer'
    # Public evidence belongs to the visible, matched post and its own author.
    original=page.locator("body").inner_html()
    repost='<div role="group"><button data-testid="retweet">Repost</button></div>'
    for control,expected in [
        (repost,'public'),(repost.replace('retweet','unretweet'),'public'),
        (repost.replace('<button','<button disabled'),'uncertain'),
        (repost.replace('<button','<button aria-disabled="true"'),'uncertain'),
        (repost.replace('<button','<button hidden'),'uncertain'),
        ('<div data-testid="quoteTweet">'+repost+'</div>','uncertain'),
        ('<div role="link">'+repost+'</div>','uncertain'),
        ('<article data-testid="tweet">'+repost+'</article>','uncertain'),
        (repost+repost,'uncertain')]:
        page.set_content(original.replace('</article>',control+'</article>',1))
        assert run('batch','tweet','42')['batchPost']['privacy']==expected,control
        assert run('metadata','tweet','42')['privateSignals']==(expected!='public'),control
        count+=1
    page.set_content(original.replace('</article>',repost+'</article>',1).replace('href="/example"','href="/someone"'))
    assert run('batch','tweet','42')['batchPost']['privacy']=='uncertain'
    page.set_content(original.replace('</article>',repost+'</article>',1).replace('Writer','Writer<svg data-testid="icon-lock"></svg>'))
    assert run('batch','tweet','42')['batchPost']['privacy']=='protected'
    count+=2
    page.set_content(original)
    photos=post['attachments']
    assert [a['kind'] for a in photos]==['photo','photo','video','gif']
    assert photos[0]['url'].endswith('?format=jpg&name=small') and photos[1]['alt']=='two'
    assert not photos[2].get('url') and photos[3]['url'].endswith('ok.mp4')
    count+=1
    page.evaluate("""() => document.querySelector('article').insertAdjacentHTML('beforeend',
        '<div data-testid="tweetText">Something longer</div>')""")
    assert 'error' in run('batch','tweet','42',limit=3)
    page.evaluate("""() => document.querySelector('article').insertAdjacentHTML('beforeend',
        '<a data-testid="tweet-text-show-more-link">Show more</a>')""")
    assert 'Expand' in run('batch','tweet','42')['error']
    count+=1
    def status(i,handle="example"):
        return f'''<article data-testid="tweet"><a href="/{handle}/status/{i}"><time datetime="2025-01-01T00:00:00Z">now</time></a>
          <div data-testid="tweetText">Post {i}</div></article>'''
    def conversation(*posts):
        page.set_content('<main data-testid="primaryColumn"><section role="region">'+''.join(posts)+'</section></main>')
        return run('batch','tweet','42')['batchPost']
    top=conversation(status(42),status(43),status(44),status(45,'commenter'),status(46))
    assert [p['text'] for p in top['replies']]==['Post 43','Post 44']
    reply=conversation(status(40,'first'),status(41,'second'),status(42),status(43))
    assert [p['handle'] for p in reply['parents']]==['first','second'] and not reply.get('replies')
    assert not conversation(status(42),'<h2>More</h2>',status(43)).get('replies')
    assert not conversation(status(42),status(42-1)).get('replies')
    shortened=status(40,'second').replace('Post 40','Visible excerpt…<a data-testid="tweet-text-show-more-link">Show more</a>')
    reply=conversation(status(39,'first'),shortened,status(41,'third'),status(42))
    assert [p['text'] for p in reply['parents']]==['Post 39','Visible excerpt…','Post 41'],reply
    # Virtualized rows may be mounted out of order.
    def row(i):
        return f'<div data-testid="cellInnerDiv" style="position:absolute;transform:translateY({i*150}px)">'+status(i)+'</div>'
    reply=conversation(row(40),row(39),row(41),row(42),row(43))
    assert [p['status_id'] for p in reply['parents']]==['39','40','41'],reply
    assert [p['status_id'] for p in conversation(status(39),'<h2>Gap</h2>',status(41),status(42))['parents']]==['41']
    count+=7
    card='''<div role="link"><a href="/writer/status/31"><time datetime="2024-01-01T00:00:00Z">old</time></a>
      <div data-testid="tweetText">Quoted body</div>
      <div data-testid="tweetPhoto"><img src="https://pbs.twimg.com/media/quote.jpg"></div></div>'''
    quoted=conversation(status(42).replace('</article>',card+'</article>'))
    assert quoted['text']=='Post 42' and not quoted['attachments']
    assert quoted['quote']['text']=='Quoted body' and quoted['quote']['handle']=='writer'
    assert quoted['quote']['attachments'][0]['status_id']=='31'
    assert not conversation(status(42).replace('</article>',card.replace('role="link"','role="link" hidden')+'</article>')).get('quote')
    count+=2
    unrelated=status(43).replace('<div data-testid="tweetText">','<a href="/elsewhere">@elsewhere</a><div data-testid="tweetText">')
    assert not conversation(status(42),unrelated).get('replies')
    assert not conversation(status(42),'<div data-testid="placementTracking">'+status(43)+'</div>').get('replies')
    count+=2
    # A clickable quote can lack the top-level tweetText and timestamp anchor.
    compact='''<div role="link"><div data-testid="User-Name"><div dir="ltr">@writer</div>
      <time datetime="2024-01-01T00:00:00Z">yesterday</time></div>
      <div dir="auto" lang="en">Compact quote <span>@mentioned</span></div></div>'''
    def with_quote(markup):
        return conversation(status(42).replace('</article>',markup+'</article>'))
    assert with_quote(compact)['quote']==dict(handle='writer',text='Compact quote @mentioned')
    assert with_quote(compact.replace('<div dir="ltr">@writer</div>', '<a href="/writer">Writer</a>'))['quote']['handle']=='writer'
    assert not with_quote(compact.replace('role="link"','data-testid="card.wrapper"')).get('quote')
    assert not with_quote(compact.replace('@writer','Writer')).get('quote')
    count+=4
    inner=compact.replace('role="link"', 'role="link" data-href="/i/web/status/21"')
    outer='<div role="link" href="/outer/status/32?s=20"><span>@outer</span><div data-testid="tweetText">Outer…</div>'
    for child in (inner,compact.replace('role="link"','').replace('yesterday</time>', 'yesterday</time><a href="/writer/status/21">source</a>')):
        chain=with_quote(outer+child+'</div>')
        assert chain['quote']==dict(handle='outer',status_id='32',text='Outer…'),chain
        assert chain['nested_quotes'][0]['status_id']=='21' and chain['nested_quotes'][0]['text']=='Compact quote @mentioned'
    assert not with_quote(compact+compact).get('quote')
    for href in ('https://other.invalid/writer/status/21','/wrong/status/21','/writer/status/99'):
        assert 'status_id' not in with_quote(compact.replace('role="link"',f'role="link" href="{href}"'))['quote']
    assert 'status_id' not in with_quote(compact.replace('Compact quote','<a href="/writer/status/21">Mention</a>'))['quote']
    wrapped='<a href="/writer/status/21/photo/1">'+compact.replace(' lang="en"','')+'</a>'
    assert with_quote(wrapped)['quote']['status_id']=='21'
    assert 'status_id' not in with_quote(compact.replace('role="link"','role="link" data-href="/writer/status/21" data-url="/writer/status/22"'))['quote']
    chain=with_quote(outer+compact+'</div>')
    assert 'status_id' not in chain['nested_quotes'][0]
    count+=10
    browser.close()
print(f'{count} offline DOM fixture checks passed in Chromium (not Firefox).')
