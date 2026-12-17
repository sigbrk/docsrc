import { monitorProfile } from './author-profile.js';
import { locator, recognize, utf8Cut, validateObservation, LIMITS, type Observation, type Target, type Mode, type Snapshot, type Bounds } from './contracts.js';
/* Self-contained function: Firefox serializes it into an isolated content world.
   No imports, network access, HTML serialization, cloned DOM, or remote libraries. */
export function readPage(expectedUrl: string, mode: 'metadata' | 'selection' | 'page', profile: string, sourceId: string, limit: number, allowPrivate = true) {
    if (location.href !== expectedUrl || window.top !== window)
        return { error: 'The selected page navigated or is not a top-level frame.' };
    const title = document.title.slice(0, 512);
    const language = document.documentElement.lang.slice(0, 32);
    const skip = 'script,style,noscript,template,iframe,frame,object,embed,canvas,svg,video,audio,source,track,img,picture,form,input,textarea,select,button,[contenteditable],[hidden],[inert],[aria-hidden="true"],nav,aside,footer,header,[role="navigation"],[role="banner"],[role="dialog"],[role="complementary"],[role="menu"],[role="toolbar"],dialog';
    function visible(el: Element): boolean { for (let node: Element | null = el; node; node = node.parentElement) {
        if (node.matches(skip))
            return false;
        const s = getComputedStyle(node);
        if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse' || s.opacity === '0' || s.contentVisibility === 'hidden')
            return false;
    } return true; }
    // A subscription dialog and a comment editor can coexist with a readable article.
    const articleBodies = Array.from(document.querySelectorAll('[itemprop="articleBody"], .available-content .body.markup, article .body.markup')).filter(visible);
    const privateSignals = !!document.querySelector('input[type="password"]') &&
        !articleBodies.length && !Array.from(document.querySelectorAll('article')).some(visible);
    const meta = { url: location.href, title, language, privateSignals, observed_at: new Date().toISOString() };
    if (mode === 'page' && privateSignals && !allowPrivate)
        return { ...meta, error: 'Potentially private page. Auto extraction is disabled; choose Restricted under Capture options.' };
    const enc = new TextEncoder();
    if (mode === 'metadata') {
        const selection = getSelection();
        const channel = profile === 'youtube' ? document.querySelector('#owner ytd-channel-name a, #upload-info ytd-channel-name a') : null;
        return { ...meta, selectionAvailable: !!selection && !selection.isCollapsed, author: channel && visible(channel) ? (channel.textContent || '').slice(0, 128) : '' };
    }
    if (mode === 'selection') {
        const sel = getSelection();
        if (!sel || sel.rangeCount !== 1 || sel.isCollapsed || !sel.anchorNode || !sel.focusNode)
            return { ...meta, error: 'No exact top-frame selection.' };
        const range = sel.getRangeAt(0), root = range.commonAncestorContainer;
        const el = root.nodeType === Node.ELEMENT_NODE ? root as Element : root.parentElement;
        if (!el || !visible(el))
            return { ...meta, error: 'Selection includes a hidden, editable or unsupported region.' };
        // Inspect intersected elements with a bounded traversal before serializing selection.
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
        let n: Node | null = root;
        let count = 0;
        while (n) {
            if (++count > 12000)
                return { ...meta, error: 'Selection crosses too many DOM elements.' };
            if (n.nodeType === Node.ELEMENT_NODE && range.intersectsNode(n) && !visible(n as Element))
                return { ...meta, error: 'Selection intersects a hidden, editable or unsupported region.' };
            n = walker.nextNode();
        }
        const text = sel.toString();
        if (!text.trim() || enc.encode(text).length > limit)
            return { ...meta, error: 'Selection is empty or exceeds the exact-selection limit. Select a smaller excerpt.' };
        if (location.href !== expectedUrl)
            return { ...meta, error: 'Page changed during extraction.' };
        return { ...meta, text, scope: 'selection', warnings: [], truncated: false };
    }
    if (profile === 'pdf' || profile === 'youtube')
        return { ...meta, error: 'This profile supports locator/metadata or explicit selected text, not whole-page extraction.' };
    let root: Element | null = null;
    let scope = 'article_extract';
    const warnings = ['partial_extract', 'images_figures_supplements_not_archived', 'formatting_links_equations_may_be_lost'];
    if (profile === 'tweet') {
        // Only an article with its own focal timestamp/permalink, not a quote or feed's first post.
        const articles = Array.prototype.slice.call(document.querySelectorAll('article[data-testid="tweet"]'), 0, 100) as Element[];
        const matches = articles.filter(a => (Array.prototype.slice.call(a.querySelectorAll('a[href] > time'), 0, 40) as Element[]).some(time => { const link = time.parentElement; if (!link || !visible(time) || time.closest('article') !== a || link.parentElement?.closest('[role="link"], [data-testid="quoteTweet"]'))
            return false; try {
            const url = new URL((link as HTMLAnchorElement).href, location.href);
            return ['x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'].includes(url.hostname) && url.pathname.match(/\/(?:status|statuses)\/(\d+)(?:\/|$)/)?.[1] === sourceId;
        }
        catch {
            return false;
        } }));
        if (matches.length !== 1)
            return { ...meta, error: 'Focal post could not be uniquely matched. Select the exact post text or use URL-only.' };
        const a = matches[0]!;
        const texts = (Array.prototype.slice.call(a.querySelectorAll('[data-testid="tweetText"]'), 0, 40) as Element[]).filter(e => e.closest('article') === a && !e.closest('[role="link"], [data-testid="quoteTweet"]') && visible(e));
        if (texts.length !== 1)
            return { ...meta, error: 'Focal post text is ambiguous. Select the exact text or use URL-only.' };
        root = texts[0]!;
        scope = 'visible_post';
        warnings.push('quoted_posts_replies_thread_media_omitted');
    }
    else {
        const nodes = document.querySelectorAll('article, main, [role="main"]');
        if (!articleBodies.length && nodes.length > 30)
            return { ...meta, error: 'Too many article candidates. Use selection or URL-only.' };
        const candidates = Array.from(nodes).filter(visible);
        // Multiple separate articles are ambiguous (e.g. timeline); don't scrape them.
        const articles = candidates.filter(e => e.tagName === 'ARTICLE' && !e.parentElement?.closest('article'));
        if (articleBodies.length === 1) root = articleBodies[0]!;
        else if (articles.length === 1)
            root = articles[0]!;
        else if (articles.length === 0) {
            const mains = candidates.filter(e => e.tagName === 'MAIN' || e.getAttribute('role') === 'main');
            if (mains.length === 1)
                root = mains[0]!;
        }
        if (!root && !candidates.length) root = document.body;
        if (!root)
            return { ...meta, error: 'No unique readable article region. Use selection or explicit URL-only.' };
    }
    let bytes = 0, truncated = false, visited = 0;
    const parts: string[] = [];
    function append(text: string) { if (!text || truncated)
        return; const len = enc.encode(text).length; if (bytes + len <= limit) {
        parts.push(text);
        bytes += len;
        return;
    } let end = 0; for (const cp of text) {
        const b = enc.encode(cp).length;
        if (bytes + b > limit)
            break;
        end += cp.length;
        bytes += b;
    } parts.push(text.slice(0, end)); truncated = true; }
    const blocks = new Set(['P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'BLOCKQUOTE', 'PRE', 'TR', 'TD', 'TH', 'DIV', 'SECTION', 'BR']);
    // Skip excluded subtrees entirely; don't read values/attributes or hidden node text.
    const stack: Array<{
        node: Node;
        exit: boolean;
    }> = [{ node: root, exit: false }];
    while (stack.length && !truncated) {
        const next = stack.pop()!;
        if (++visited > 24000) {
            truncated = true;
            warnings.push('dom_node_limit');
            break;
        }
        const node = next.node;
        if (next.exit) {
            if (blocks.has((node as Element).tagName))
                append(['TD', 'TH'].includes((node as Element).tagName) ? '\t' : '\n');
            continue;
        }
        if (node.nodeType === Node.TEXT_NODE) {
            const parent = node.parentElement;
            if (parent && visible(parent)) {
                const raw = node.nodeValue || '';
                append(raw.slice(0, limit + 1));
                if (raw.length > limit + 1)
                    truncated = true;
            }
            continue;
        }
        if (node.nodeType !== Node.ELEMENT_NODE || !visible(node as Element))
            continue;
        const e = node as Element;
        if (blocks.has(e.tagName))
            append('\n');
        stack.push({ node, exit: true });
        let count = 0;
        for (let child = node.lastChild; child; child = child.previousSibling) {
            if (++count > 12000 || stack.length > 24000) {
                truncated = true;
                warnings.push('dom_node_limit');
                break;
            }
            stack.push({ node: child, exit: false });
        }
    }
    const text = parts.join('').replace(/\n{3,}/g, '\n\n').trim();
    if (!text)
        return { ...meta, error: 'No visible text extracted.' };
    if (truncated)
        warnings.push('snapshot_truncated');
    if (location.href !== expectedUrl)
        return { ...meta, error: 'Page changed during extraction.' };
    return { ...meta, text, scope, warnings, truncated };
}
export function locatorObservation(raw: string, title = '', privateSignals = false): Observation { const url = locator(raw), r = recognize(url); return { locator: url, observed_at: new Date().toISOString(), profile_hint: r.profile, metadata: { ...(title ? { title: utf8Cut(title, LIMITS.title) } : {}), ...(r.id ? { source_id: r.id } : {}) }, warnings: [], privateSignals }; }
export function contentObservation(content: string, raw?: string, title = ''): Observation { const o = raw ? locatorObservation(raw, title) : { observed_at: new Date().toISOString(), profile_hint: 'content' as const, metadata: {}, warnings: [], privateSignals: false }; return validateObservation({ ...o, snapshot: { scope: 'content_only', format: 'text', content, extractor: 'user_supplied', extractor_version: '1', truncated: false, warnings: [] } }, LIMITS); }
async function tabLocator(tab: Tab): Promise<string> {
    try { return locator(tab.url); }
    catch (error) {
        if (!tab.url || tab.id === undefined) throw error;
        // Email links can carry private tokens. Use a published canonical only when it
        // identifies the same article, and validate it independently before transmission.
        const current = new URL(tab.url);
        const result = await browser.scripting.executeScript({
            target: { tabId: tab.id, frameIds: [0] }, world: 'ISOLATED',
            func: (expected: string) => location.href === expected
                ? document.querySelector<HTMLLinkElement>('link[rel~="canonical"]')?.href || '' : '',
            args: [tab.url],
        });
        if (!result[0]?.result) throw Error('Open the public article link or paste the text under Capture options.');
        const canonical = new URL(locator(result[0].result));
        if (current.username || current.password || current.origin !== canonical.origin ||
            current.pathname !== canonical.pathname || current.pathname === '/') throw error;
        return canonical.href;
    }
}
export async function inspectTab(tab: Tab, mode: Mode, frame = 0): Promise<Target> { if (tab.incognito || tab.id === undefined || frame !== 0)
    return { mode, error: 'Private windows and subframes are not supported.' }; if (!tab.url)
    return { mode, error: 'The tab does not expose a locator. Use authorized content-only input.' }; try {
    const profile=monitorProfile(tab.url);
    if(profile) return {tabId:tab.id,url:profile.url,title:utf8Cut(tab.title||'',LIMITS.title),mode};
    const o = locatorObservation(await tabLocator(tab), tab.title || '');
    const t: Target = { tabId: tab.id, url: o.locator, title: o.metadata.title, mode, observation: o };
    try {
        const results = await browser.scripting.executeScript({ target: { tabId: tab.id, frameIds: [0] }, func: readPage, args: [tab.url, 'metadata', o.profile_hint, o.metadata.source_id || '', 0, true], world: 'ISOLATED' });
        const r = results[0]?.result;
        if (results.length === 1 && r && 'url' in r && r.url === tab.url && !('error' in r && r.error)) {
            o.privateSignals = r.privateSignals;
            t.privateSignals = r.privateSignals;
            if ('selectionAvailable' in r)
                t.selectionAvailable = r.selectionAvailable;
        }
    }
    catch { /* Firefox viewers/restricted tabs can still expose a safe locator. */ }
    return t;
}
catch (e) {
    return { mode, error: (e as Error).message };
} }
export async function extract(target: Target, mode: Mode, sensitivity: string, limits: Bounds = LIMITS): Promise<Observation> {
    if (!target.url || target.tabId === undefined || target.linkTarget)
        throw Error('No selected top-level page; use URL or content input.');
    const tab = await browser.tabs.get(target.tabId);
    if (tab.incognito || !tab.url || await tabLocator(tab) !== target.url)
        throw Error('Selected tab navigated or closed. Reopen capture.');
    if (monitorProfile(target.url)) throw Error('Open Docsrc on the author profile to monitor it, or open an individual post to capture it.');
    const base = locatorObservation(target.url, target.title);
    const selected = mode === 'selection';
    const profile = base.profile_hint;
    const metadataOnly = mode === 'auto' && (profile === 'youtube' || profile === 'pdf');
    if (mode === 'auto' && sensitivity !== 'public')
        throw Error('Unknown/restricted auto capture is disabled. Choose explicit preview or URL mode.');
    let r;
    try {
        const results = await browser.scripting.executeScript({ target: { tabId: target.tabId, frameIds: [0] }, func: readPage, args: [tab.url, metadataOnly ? 'metadata' : selected ? 'selection' : 'page', profile, base.metadata.source_id || '', selected ? limits.selection : limits.snapshot, mode !== 'auto'], world: 'ISOLATED' });
        if (results.length !== 1 || results[0]?.frameId !== 0 || !results[0].result)
            throw Error();
        r = results[0].result;
    }
    catch {
        if (mode === 'auto') {
            const current = await browser.tabs.get(target.tabId);
            if (current.url === tab.url && !current.incognito)
                return { ...base, warnings: ['viewer_dom_unavailable'] };
        }
        throw Error('Page injection unavailable. Select a safe locator or enter permitted content.');
    }
    if ('error' in r && r.error && (mode !== 'auto' || !('url' in r) || r.privateSignals))
        throw Error(r.error);
    if (!('url' in r) || r.url !== tab.url || !('observed_at' in r))
        throw Error('Page observation mismatch.');
    const current = await browser.tabs.get(target.tabId);
    if (current.url !== tab.url || current.incognito)
        throw Error('Selected page changed.');
    const meta = { ...base.metadata, ...(r.title ? { title: utf8Cut(r.title, limits.title) } : {}), ...(r.language ? { language: r.language } : {}), ...('author' in r && r.author ? { author: utf8Cut(r.author, 128) } : {}) };
    const obs: Observation = { ...base, metadata: meta, observed_at: r.observed_at, privateSignals: r.privateSignals, warnings: [] };
    if ('text' in r && typeof r.text === 'string') {
        obs.snapshot = { scope: r.scope as Snapshot['scope'], format: 'text', content: r.text, extractor: selected ? 'firefox_selection' : 'bounded_semantic_dom', extractor_version: '0.1.0', truncated: !!r.truncated, warnings: r.warnings || [] };
        if (profile === 'generic' && !selected)
            obs.profile_hint = 'article';
    }
    return validateObservation(obs, limits);
}
