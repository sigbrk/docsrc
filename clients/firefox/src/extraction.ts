import { monitorProfile } from './author-profile.js';
import { captureLocator, recognize, xArticleId, utf8Cut, validateObservation, LIMITS, type Observation, type Target, type Mode, type Snapshot, type Bounds, type FocalPost, type ThreadPost, type QuotePost } from './contracts.js';
/* Self-contained function: Firefox serializes it into an isolated content world.
   No imports, network access, HTML serialization, cloned DOM, or remote libraries. */
export function readPage(expectedUrl: string, mode: 'batch' | 'metadata' | 'selection' | 'page' | 'auto', profile: string, sourceId: string, limit: number, allowPrivate = true, restricted = false) {
    if (location.href !== expectedUrl || window.top !== window)
        return { error: 'The selected page navigated or is not a top-level frame.' };
    const title = document.title.trim().slice(0, 512);
    const language = document.documentElement.lang.slice(0, 32);
    const skip = 'script,style,noscript,template,iframe,frame,object,embed,canvas,svg,video,audio,source,track,form,input,textarea,select,button,[contenteditable]:not([contenteditable="false"]),[hidden],[inert],[aria-hidden="true"],nav,aside,footer,[role="navigation"],[role="banner"],[role="dialog"],[role="complementary"],[role="menu"],[role="toolbar"],dialog';
    function visible(el: Element): boolean { return readable(el); }
    function readable(el: Element, articleHeader?: Element): boolean { for (let node: Element | null = el; node; node = node.parentElement) {
        if (node.matches(skip) || node.tagName === 'HEADER' && node !== articleHeader || mode === 'selection' && node.matches('img,picture'))
            return false;
        const s = getComputedStyle(node);
        if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse' || s.opacity === '0' || s.contentVisibility === 'hidden')
            return false;
    } return true; }
    // A subscription dialog and a comment editor can coexist with a readable article.
    const articleBodies = Array.from(document.querySelectorAll('[itemprop="articleBody"], .available-content .body.markup, article .body.markup')).filter(visible);
    const substackPost = profile === 'generic' && /^\/p\/[\w-]+\/?$/.test(location.pathname) &&
        (location.hostname.endsWith('.substack.com') || !!document.head.querySelector('meta[name="generator" i][content="Substack" i]') ||
         !!document.querySelector('.post-header') && !!document.querySelector('.available-content .body.markup'));
    const tweet = 'article[data-testid="tweet"]';
    const embedded = '[role="link"], [data-testid="quoteTweet"]';
    const xHosts = ['x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'];
    function articleId(href: string): string | undefined {
        try {
            const url = new URL(href);
            if (url.protocol === 'https:' && !url.port && !url.username && !url.password && xHosts.includes(url.hostname))
                return url.pathname.match(/^\/[A-Za-z0-9_]{1,15}\/article\/([0-9]{1,25})\/?$/)?.[1];
        } catch { /* A rendered label may be ordinary text. */ }
    }
    function statusId(href: string): string | undefined {
        try {
            const url = new URL(href);
            return xHosts.includes(url.hostname) ? url.pathname.match(/\/(?:status|statuses)\/(\d+)(?:\/|$)/)?.[1] : undefined;
        } catch { return undefined; }
    }
    function focalLink(post: Element): HTMLAnchorElement | undefined {
        const timestamps = Array.from(post.querySelectorAll('a[href] > time')).slice(0, 40);
        for (const time of timestamps) {
            const link = time.parentElement as HTMLAnchorElement;
            if (!visible(time) || time.closest(tweet) !== post || link.parentElement?.closest(embedded)) continue;
            if (statusId(link.href) === sourceId) return link;
        }
    }
    const matches = profile === 'tweet' && mode !== 'selection'
        ? Array.from(document.querySelectorAll(tweet)).slice(0, 100).filter(post => focalLink(post))
        : [];
    const focal = matches.length === 1 ? matches[0] : undefined;
    const focalRegion = focal?.closest('[data-testid="cellInnerDiv"]') || focal;
    const readerSelector = '[data-testid="twitterArticleReadView"]';
    const articleBodySelector = '[data-testid="twitterArticleRichTextView"], [data-article-part="body"]';
    const richTextSelector = '[data-testid="longformRichTextComponent"]';
    const articleTitleSelector = '[data-testid="twitter-article-title"], [data-testid="twitterArticleTitle"], [data-article-part="title"]';
    const articleCard = '[data-testid="twitterArticlePreview"], [data-testid="article-cover-image"]';
    const directArticle = profile === 'article' && !!sourceId && articleId(location.href) === sourceId;
    function articleOwner(node: Element): Element | null {
        const nearest = node.closest('article');
        // X can render the full reader as an <article> inside the owning post.
        // Other nested articles can be quotes and keep their own boundaries.
        return nearest?.matches(readerSelector) ? nearest.parentElement?.closest('article') || null : nearest;
    }
    // Quoted posts can be role="link" containers without a quoteTweet ID.
    // Their article cards and reader content belong to the quoted status.
    function ownVisible(region: Element, selector: string): Element[] {
        return Array.from(region.querySelectorAll(selector)).filter(node =>
            (!node.closest(tweet) || node.closest(tweet) === focal) && !node.closest(embedded) && visible(node));
    }
    const primary = document.querySelector('[data-testid="primaryColumn"]') || document.querySelector('main, [role="main"]');
    function onlyBody(nodes: Element[]): Element | undefined {
        const roots = nodes.filter(node => !nodes.some(other => other !== node && other.contains(node)));
        return roots.length === 1 ? roots[0] : undefined;
    }
    const focalReaders = focalRegion ? ownVisible(focalRegion,readerSelector) : [];
    const focalScope = focalReaders.length === 1 ? focalReaders[0] : focalRegion;
    const focalBodies = focalScope && focalReaders.length <= 1
        ? ownVisible(focalScope,articleBodySelector+','+richTextSelector).filter(node =>
            (!articleOwner(node) || articleOwner(node) === focal) &&
            !node.closest('[data-testid="tweetText"]') && (node.matches(articleBodySelector) ||
                focalReaders.length === 1 || ownVisible(focalScope,articleTitleSelector).length > 0)) : [];
    const focalBody = onlyBody(focalBodies);
    // The current X reader can use an ordinary status URL and semantic article
    // markup without data-testid="tweet", a timestamp, or a separate reader wrapper.
    const primaryReaders = [];
    const headings = primary && (profile === 'tweet' || directArticle) && mode !== 'selection' && !focalBody
        ? primary.querySelectorAll(articleTitleSelector) : [];
    if (primary && headings.length) {
        const readerInterior = articleBodySelector+','+richTextSelector;
        const statusLinks = Array.from(primary.querySelectorAll<HTMLAnchorElement>('a[href*="/status/"]')).filter(link =>
            /^\/(?:[A-Za-z0-9_]{1,15}|i\/web)\/status\/[0-9]{1,25}\/?$/.test(link.pathname) &&
            !link.closest(readerInterior) && !link.parentElement?.closest(embedded) && visible(link));
        const focalOwners = statusLinks.filter(link => statusId(link.href) === sourceId).map(articleOwner);
        for (const heading of headings) {
            const owner = articleOwner(heading);
            if (!visible(heading) || heading.closest(embedded) || owner?.parentElement?.closest('article')) continue;
            const region = heading.closest(readerSelector) || owner || heading.closest(readerInterior)?.parentElement || heading.parentElement;
            if (!region || !primary.contains(region)) continue;
            const ownNodes = Array.from(region.querySelectorAll(readerInterior)).filter(node =>
                articleOwner(node) === owner && !node.closest(embedded) && !node.closest('[data-testid="tweetText"]') && visible(node));
            const links = statusLinks.filter(link => owner ? articleOwner(link) === owner : region.contains(link));
            const matchesPage = links.some(link => statusId(link.href) === sourceId);
            if (!directArticle && !matchesPage && (links.length || focal || focalOwners.length)) continue;
            primaryReaders.push({region,heading,body:onlyBody(ownNodes),owner,matchesPage});
        }
    }
    const matchedReaders = primaryReaders.filter(reader => reader.matchesPage);
    const standaloneReaders = primaryReaders.filter(reader => !reader.owner);
    const readers = matchedReaders.length ? matchedReaders : directArticle && standaloneReaders.length ? standaloneReaders : primaryReaders;
    const primaryReader = readers.length === 1 ? readers[0] : undefined;
    const xBody = focalBody || primaryReader?.body;
    const articleRegion = focalBody ? focalScope : primaryReader?.region;
    const articleTitle = xBody && articleRegion ? (primaryReader?.heading ||
        ownVisible(articleRegion,articleTitleSelector+', h1')[0])?.textContent?.trim() : undefined;
    const xArticle = xBody ? 'ready' as const : (directArticle || readers.length || focalReaders.length || focalBodies.length ||
        focalRegion && ownVisible(focalRegion,articleCard).length) ? 'open_required' as const : undefined;
    const postLink = focal && focalLink(focal);
    const byline = (postLink?.pathname || location.pathname).match(/^\/([A-Za-z0-9_]{1,15})\/(?:status|article)\//)?.[1];
    const published = postLink?.querySelector('time')?.dateTime;
    const protectedPost = !!focal && Array.from(focal.querySelectorAll('[data-testid="User-Name"] [data-testid="icon-lock"]'))
        .some(lock => lock.closest(tweet) === focal && !lock.closest(embedded) && !!lock.parentElement && visible(lock.parentElement));
    function publicAction(focal:Element,byline:string){
        const authors=ownVisible(focal,'[data-testid="User-Name"]');
        const author=authors[0];
        // X disables reposting for protected posts. Require a positive action on
        // this status, with the matching author. Never infer public from no lock.
        const authorMatches=authors.length===1&&Array.from(author!.querySelectorAll<HTMLAnchorElement>('a[href]'))
            .some(a=>a.origin===location.origin&&a.pathname.toLowerCase()==='/'+byline.toLowerCase()&&visible(a));
        const reposts=Array.from(focal.querySelectorAll('[data-testid="retweet"],[data-testid="unretweet"]'))
            .filter(node=>node.closest('article')===focal&&!node.closest(embedded+', [data-testid="card.wrapper"], [data-testid="tweetText"]'));
        const repost=reposts.length===1?reposts[0]:undefined;
        return !!(authorMatches&&repost?.matches('button,[role="button"]')&&
            focal.contains(repost.closest('[role="group"]'))&&repost.parentElement&&visible(repost.parentElement)&&
            !repost.closest('[hidden],[inert],[aria-hidden="true"],[aria-disabled="true"],[disabled],:disabled')&&
            repost.checkVisibility({opacityProperty:true,visibilityProperty:true})&&getComputedStyle(repost).pointerEvents!=='none');
    }
    // Apply the same evidence to the popup default and batch acquisition.
    const canRepost=!!(focal&&byline&&!xArticle&&!protectedPost&&publicAction(focal,byline));
    const uncertainPost=!!(postLink&&published&&!xArticle&&!canRepost);
    const newsletter = substackPost ? substackMetadata() : undefined;
    const paywall = substackPost && Array.from(document.querySelectorAll(
        '.paywall, .paywall-content, [data-testid="paywall"]')).some(e =>
        !e.closest('blockquote, [role="comment"]') && visible(e));
    const subscriber = substackPost && (paywall || newsletter?.restricted ||
        !!document.querySelector('meta[itemprop="isAccessibleForFree"][content="false" i], meta[property="article:content_tier"][content="locked" i]') ||
        Array.from(document.querySelectorAll('.paywall-jump, .post-header .paid-badge, .post-header [data-testid="paid-post"], .post-header [aria-label="Paid" i]'))
            .some(e => readable(e, e.closest('header') || undefined)));
    const privateSignals = subscriber || protectedPost || uncertainPost || (!!document.querySelector('input[type="password"]') &&
        !articleBodies.length && !Array.from(document.querySelectorAll('article')).some(visible));
    const meta = { url: location.href, title: articleTitle?.slice(0,512) || title, language, privateSignals,
        xArticle, substackPost, observed_at: new Date().toISOString(),
        ...((postLink || xBody) && byline && byline !== 'i' ? { author: '@'+byline } : {}),
        ...(published && Number.isFinite(Date.parse(published)) ? { published } : {}) };
    if ((mode === 'page' || mode === 'auto') && paywall)
        return { ...meta, error: 'Only a Substack preview is visible. Open the full article or select an excerpt.' };
    if ((mode === 'page' || mode === 'auto') && privateSignals && !allowPrivate && !subscriber)
        return { ...meta, error: 'Potentially private page. Auto extraction is disabled; choose Restricted under Capture options.' };
    // Keep each text, timestamp and attachment with its nearest post or quote.
    const boundary='article,[role="link"]:not(a),[data-testid="quoteTweet"],[data-testid="card.wrapper"]';
    function owned(post:Element,element:Element){
        return element.closest(boundary)===post;
    }
    function own(post:Element,selector:string){
        return Array.from(post.querySelectorAll(selector)).filter(e=>owned(post,e)&&visible(e));
    }
    function attachmentsFor(focal:Element,sourceId:string,requireLink=false){
        const attachments:FocalPost['attachments']=[];
        for(const element of focal.querySelectorAll('[data-testid="tweetPhoto"],[data-testid="videoPlayer"],video')) {
            if(!owned(focal,element) || element.closest('[data-testid="UserAvatar-Container"]') ||
               element.parentElement?.closest('[data-testid="tweetPhoto"],[data-testid="videoPlayer"]') ||
               !element.parentElement || !visible(element.parentElement)) continue;
            const link=element.closest<HTMLAnchorElement>('a[href]');
            if(requireLink&&!link || link&&statusId(link.href)!==sourceId) continue;
            if(!(element instanceof HTMLVideoElement)&&!visible(element)) continue;
            const video=element instanceof HTMLVideoElement?element:element.querySelector('video');
            if(video || element.matches('[data-testid="videoPlayer"]') || element.querySelector('[data-testid="videoPlayer"]')){
                const url=[video?.currentSrc,video?.src,...Array.from(element.querySelectorAll('source'),s=>s.src)]
                    .find(u=>u&&/^https:\/\/video\.twimg\.com\/(?:tweet_video\/|(?:ext_tw_video|amplify_video)\/\d+\/(?:pu\/)?vid\/(?:[\w-]+\/)*)[\w-]+\.mp4(?:\?[\w.~=&%-]+)?$/.test(u));
                const gif=url?.includes('/tweet_video/')||element.querySelector('[aria-label="GIF"]');
                attachments.push({status_id:sourceId,kind:gif?'gif':'video',url});
            } else {
                const image=element.querySelector('img');
                const url=[image?.src,image?.currentSrc].find(u=>u&&/^https:\/\/pbs\.twimg\.com\/media\/[\w-]+(?:\.(?:jpg|jpeg|png|webp|gif|avif))?(?:\?[\w.~=&%-]+)?$/.test(u));
                attachments.push({status_id:sourceId,kind:'photo',url,alt:image?.alt||undefined});
            }
        }
        return attachments;
    }
    function before(a:Element,b:Element){
        return !!(a.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING);
    }
    function quoteBodies(card:Element){
        const bylines=own(card,'[data-testid="User-Name"],time');
        const candidates=own(card,'[data-testid="tweetText"],[lang],div[dir="auto"]').filter(el=>
            !el.closest('[data-testid="User-Name"],time')&&!el.querySelector('[data-testid="User-Name"],time')&&
            (el.matches('[data-testid="tweetText"],[lang]')||
                !el.querySelector('[data-testid="tweetText"],[lang]')&&
                bylines.some(header=>before(header,el))));
        return candidates.filter(el=>!candidates.some(other=>other!==el&&other.contains(el)));
    }
    function quoteLink(value:string){
        try{
            const url=new URL(value,location.href);
            if(url.protocol!=='https:'||!xHosts.includes(url.hostname)||url.username||url.password||url.port)return;
            const match=url.pathname.match(/^\/(?:i\/web|([a-z0-9_]{1,15}))\/status\/(\d{1,25})(?:\/(?:photo|video)\/\d+)?\/?$/i);
            if(match)return {handle:match[1]?.toLowerCase()==='i'?undefined:match[1],id:match[2]!};
        }catch{ /* Non-URL card attribute. */ }
    }
    function readQuotes(post:Element,enclosingId:string){
        const result:QuotePost[]=[];
        const cards=Array.from(post.querySelectorAll('[data-testid="quoteTweet"],[role="link"]:not(a),article[data-testid="tweet"]'))
            .filter(card=>visible(card)&&!card.closest('[data-testid="card.wrapper"],[data-testid="tweetText"]')&&
                (quoteBodies(card).length||own(card,'[data-testid="tweetPhoto"],[data-testid="videoPlayer"]').length));
        let parent=post;
        let latest=BigInt(enclosingId);
        // Only descend an unambiguous branch. Sibling cards need not quote one another.
        while(result.length<12){
            const children=cards.filter(c=>c!==parent&&parent.contains(c));
            const card=children[0];
            if(!card||!children.every(c=>card.contains(c)))break;
            const bodies=quoteBodies(card);
            const metadata=own(card,'span,div[dir],time,[href],[data-href],[data-url],[data-testid="User-Name"]')
                .filter(el=>!bodies.some(body=>body.contains(el)));
            // Compact nested posts can share a single clickable wrapper.
            for(let i=0;i<Math.max(1,bodies.length)&&result.length<12;i++){
                const body=bodies[i],previous=bodies[i-1];
                const segment=metadata.filter(el=>(!previous||before(previous,el))&&(!body||before(el,body)));
                const handles=new Map<string,string>();
                for(const el of segment){
                    if(body&&el.contains(body))continue;
                    const label=el.textContent?.replace(/[\u200e\u200f\u2066-\u2069]/g,'').trim();
                    const name=label?.match(/^@([a-zA-Z0-9_]{1,15})$/)?.[1]||
                        (el instanceof HTMLAnchorElement&&el.closest('[data-testid="User-Name"]')&&el.origin===location.origin
                            ?el.pathname.match(/^\/([a-zA-Z0-9_]{1,15})\/?$/)?.[1]:undefined);
                    if(name)handles.set(name.toLowerCase(),name);
                }
                const links=i===0?[card,...segment]:segment;
                const wrapper=card.parentElement?.closest('a[href]');
                if(!i&&wrapper&&parent.contains(wrapper))links.push(wrapper);
                if(body&&bodies.length===1)links.push(...metadata.filter(el=>before(body,el)));
                const ids=new Set<string>();
                const authors=new Map<string,string>();
                for(const el of links)for(const key of ['href','data-href','data-url']){
                    const value=el.getAttribute(key);
                    const link=value&&quoteLink(value);
                    if(!link)continue;
                    ids.add(link.id);
                    if(link.handle)authors.set(link.handle.toLowerCase(),link.handle);
                }
                const handle=handles.size===1?[...handles.values()][0]:!handles.size&&authors.size===1?[...authors.values()][0]:undefined;
                if(!handle||handle.toLowerCase()==='i')return result;
                const id=ids.size===1&&(!authors.size||authors.size===1&&authors.has(handle.toLowerCase()))?[...ids][0]:undefined;
                const status_id=id&&BigInt(id)<latest?id:undefined;
                if(status_id)latest=BigInt(status_id);
                const text=body?walk(body,true):'';
                if(truncated)return result;
                const time=segment.find(el=>el instanceof HTMLTimeElement) as HTMLTimeElement|undefined;
                if(status_id&&time?.dateTime&&Number.isFinite(Date.parse(time.dateTime))&&/(Z|[+-]\d\d:\d\d)$/.test(time.dateTime)){
                    const attachments=attachmentsFor(card,status_id,bodies.length>1);
                    if(attachments.length<=4&&(text||attachments.length)){
                        result.push({status_id,handle,text,published_at:time.dateTime,attachments});
                        continue;
                    }
                }
                if(!text)return result;
                result.push({handle,text,...(status_id?{status_id}:{})});
            }
            parent=card;
        }
        return result;
    }
    const expandControl='[data-testid="tweet-text-show-more-link"],[data-testid="showMore"]';
    function readPost(focal:Element,postLink:HTMLAnchorElement,sourceId:string,allowExcerpt=false):ThreadPost|{error:string}{
        const byline=postLink.pathname.match(/^\/([A-Za-z0-9_]{1,15})\/status\/\d{1,25}\/?$/)?.[1];
        const published=postLink.querySelector('time')?.dateTime;
        if(!byline||byline.toLowerCase()==='i'||!published||!Number.isFinite(Date.parse(published))||
            !/(Z|[+-]\d\d:\d\d)$/.test(published)||postLink.protocol!=='https:'||postLink.port||
            postLink.username||postLink.password||!xHosts.includes(postLink.hostname)||own(focal,'a[href] > time').length!==1)
            return {error:'Open the individual post with its author and timestamp visible, then retry.'};
        if(!allowExcerpt&&own(focal,expandControl).length)
            return {error:'Expand the full post and retry.'};
        const display_name=own(focal,'[data-testid="User-Name"]')[0]?.querySelector('a span')?.textContent?.trim();
        const attachments=attachmentsFor(focal,sourceId);
        if(attachments.length>4)return {error:'Ambiguous attachments. Open the individual post and retry.'};
        const texts=own(focal,'[data-testid="tweetText"]');
        if(texts.length>1)return {error:'Ambiguous text. Open the individual post and retry.'};
        const text=texts[0]?walk(texts[0],true):'';
        if(truncated||!text&&!attachments.length)return {error:'Post changed, empty or truncated. Open and expand it, then retry.'};
        const [quote,...nested_quotes]=readQuotes(focal,sourceId);
        return {status_id:sourceId,handle:byline,display_name,published_at:published,text,attachments,...(quote?{quote}:{}),...(nested_quotes.length?{nested_quotes}:{})};
    }
    function replyTargets(post:Element){
        // Reply bylines link to profiles outside the author, body and quote.
        return own(post,'a[href]').filter(a=>!a.closest('[data-testid="User-Name"],[data-testid="UserAvatar-Container"],[data-testid="tweetText"]'))
            .flatMap(a=>{
                const link=a as HTMLAnchorElement;
                const handle=link.pathname.match(/^\/([a-zA-Z0-9_]{1,15})\/?$/)?.[1]?.toLowerCase();
                return handle&&link.origin===location.origin&&link.textContent?.trim().toLowerCase()==='@'+handle?[handle]:[];
            });
    }
    function thread(post:FocalPost,focal:Element){
        // In X's conversation region ancestors precede the focal status. Only
        // contiguous author continuations immediately below a root belong to it.
        const region=focal.closest('section[role="region"],[aria-label][role="region"],[data-testid="primaryColumn"]');
        if(!region)return;
        const entries=Array.from(region.querySelectorAll(tweet+',h2,[role="heading"],[data-testid="placementTracking"],[data-testid="promotedIndicator"]'))
            .filter(e=>!e.parentElement?.closest(tweet+','+embedded)&&visible(e))
            // X can remount earlier rows after later ones in a virtualized list.
            // Keep section boundaries in the same visual order as the posts.
            .map(element=>({element,top:element.getBoundingClientRect().top}))
            .sort((a,b)=>a.top-b.top)
            .map(row=>row.element);
        const start=entries.indexOf(focal);
        if(start<0)return;
        const parents=start>0&&entries[start-1]?.matches(tweet);
        if(!parents&&replyTargets(focal).length)return;
        let lastElement=focal;
        const posts:ThreadPost[]=[];
        let last:ThreadPost=post;
        const step=parents?-1:1;
        for(let i=start+step;posts.length<49;i+=step){
            const candidate=entries[i];
            if(!candidate?.matches(tweet)||candidate.closest('[data-testid="placementTracking"]')||
                candidate.querySelector('[data-testid="promotedIndicator"],'+articleCard))break;
            const link=own(candidate,'a[href] > time')[0]?.parentElement as HTMLAnchorElement|undefined;
            const id=link&&statusId(link.href);
            if(!id||!link||id.length>25|| (parents?BigInt(id)>=BigInt(last.status_id):BigInt(id)<=BigInt(last.status_id)))break;
            const next=readPost(candidate,link,id,parents);
            if('error' in next||(!parents&&next.handle.toLowerCase()!==post.handle.toLowerCase())||
                step*(Date.parse(next.published_at)-Date.parse(last.published_at))<0)break;
            const targets=replyTargets(parents?lastElement:candidate);
            if(targets.length&&!targets.includes((parents?next:last).handle.toLowerCase()))break;
            lastElement=candidate;
            posts.push(next);
            last=next;
        }
        if(posts.length){
            if(parents)post.parents=posts.reverse();
            else post.replies=posts;
        }
    }
    function capturePost(){
        if(!focal||!postLink||xArticle||!byline)return {error:'Open the individual post with its author and timestamp visible, then retry.'};
        const pathAuthor=location.pathname.split('/')[1]?.toLowerCase();
        if(pathAuthor!=='i'&&pathAuthor!==byline.toLowerCase())return {error:'Ambiguous post author. Open the original permalink and retry.'};
        const observed=readPost(focal,postLink,sourceId);
        if('error' in observed)return observed;
        const batchPost:FocalPost={...observed,privacy:protectedPost?'protected':canRepost&&!restricted?'public':'uncertain'};
        if(batchPost.privacy!=='public')thread(batchPost,focal);
        if(location.href!==expectedUrl||!focalLink(focal))return {error:'Post changed. Retry.'};
        return {...meta,batchPost};
    }
    const enc = new TextEncoder();
    // Recheck the live reader at save time. An X Article can open on the same
    // status URL. For an ordinary post, collect only the matched focal text for fallback.
    if (mode === 'metadata' || mode === 'auto' && !xArticle && ['youtube', 'pdf'].includes(profile)) {
        const selection = getSelection();
        const channel = profile === 'youtube' ? document.querySelector('#owner ytd-channel-name a, #upload-info ytd-channel-name a') : null;
        return { ...meta, selectionAvailable: !!selection && !selection.isCollapsed,
            author: channel && visible(channel) ? (channel.textContent || '').slice(0, 128) : meta.author || '' };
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
    let bytes = 0, truncated = false, visited = 0, bodyText = false;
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
    if(mode==='batch')return capturePost();
    if (profile === 'tweet' || directArticle) {
        if (xArticle === 'open_required')
            return { ...meta, error: 'The X Article body is unavailable. Open the full article and retry when the text is visible.' };
        if (!focal && !xBody)
            return { ...meta, error: 'Focal post could not be uniquely matched. Select the exact post text or use URL-only.' };
        if (xBody) {
            root = xBody;
            warnings.splice(1, 1, 'replies_not_captured');
        } else {
            const texts = ownVisible(focal!,'[data-testid="tweetText"]').slice(0,40);
            if (texts.length !== 1)
                return { ...meta, error: 'Focal post text is ambiguous. Select the exact text or use URL-only.' };
            root = texts[0]!;
            scope = 'visible_post';
            warnings.push('quoted_posts_replies_thread_media_omitted');
        }
    }
    else {
        const nodes = document.querySelectorAll('article, main, [role="main"]');
        if (!articleBodies.length && nodes.length > 30)
            return { ...meta, error: 'Too many article candidates. Use selection or URL-only.' };
        const candidates = Array.from(nodes).filter(visible);
        // Multiple separate articles are ambiguous (e.g. timeline); don't scrape them.
        const articles = candidates.filter(e => e.tagName === 'ARTICLE' && !e.parentElement?.closest('article'));
        const subscriberBodies = substackPost ? articleBodies.filter(e => e.matches('.available-content .body.markup')) : [];
        if (subscriberBodies.length === 1) root = subscriberBodies[0]!;
        else if (articleBodies.length === 1) root = articleBodies[0]!;
        else if (articles.length === 1)
            root = articles[0]!;
        else if (articles.length === 0) {
            const mains = candidates.filter(e => e.tagName === 'MAIN' || e.getAttribute('role') === 'main');
            if (mains.length === 1)
                root = mains[0]!;
        }
        if (substackPost && (!root || subscriber && subscriberBodies.length !== 1 &&
            (articleBodies.length > 1 || !articleBodies.length && !Array.from(root.querySelectorAll('p')).some(visible))))
            return { ...meta, error: 'Open the full Substack article and retry when its body is visible.' };
        if (!root && !candidates.length) root = document.body;
        if (!root)
            return { ...meta, error: 'No unique readable article region. Use selection or explicit URL-only.' };
    }
    function articleCdnImage(src: string): string | undefined {
        try {
            const url = new URL(src);
            if (url.origin !== 'https://pbs.twimg.com' || url.username || url.password ||
                !/^\/media\/[A-Za-z0-9_-]+(?:\.(?:jpg|jpeg|png|webp|gif|avif))?$/.test(url.pathname))
                return;
            const query = new URLSearchParams();
            const format = url.searchParams.get('format'), name = url.searchParams.get('name');
            if (format && /^(jpg|jpeg|png|webp|gif|avif)$/.test(format)) query.set('format',format);
            if (name && /^(orig|large|medium|small|thumb|\d{2,4}x\d{2,4})$/.test(name)) query.set('name',name);
            return url.origin+url.pathname+(query.size?'?'+query.toString():'');
        } catch { /* Firefox can expose an empty or non-HTTP image source. */ }
    }
    function articleMediaLink(anchor: HTMLAnchorElement | null): string | undefined {
        if (!anchor || !articleRegion?.contains(anchor) || anchor.protocol!=='https:' || anchor.port ||
            anchor.username || anchor.password || !xHosts.includes(anchor.hostname)) return;
        // The reader can retain an exact image permalink even if its <img>
        // uses a placeholder. The server resolves the ID against this post.
        const media = anchor.pathname.match(/^\/([A-Za-z0-9_]{1,15})\/article\/([0-9]{1,25})\/media\/([0-9]{1,25})\/?$/);
        const namedReader = directArticle && /^\/(?!i\/)[A-Za-z0-9_]{1,15}\/article\//i.test(location.pathname);
        if (media?.[2]===sourceId && (profile==='tweet' || namedReader))
            return 'https://x.com'+anchor.pathname.replace(/\/$/,'');
    }
    const capturedMedia = new Set<string>();
    function articleMedia(anchor: HTMLAnchorElement): boolean {
        const permalink = articleMediaLink(anchor);
        if (!permalink || !visible(anchor) || anchor.closest('[data-testid="quoteTweet"]') ||
            anchor.closest(tweet) !== articleRegion?.closest(tweet)) return false;
        if (capturedMedia.has(permalink)) return true;
        capturedMedia.add(permalink);
        const photo = anchor.querySelector('[data-testid="tweetPhoto"]');
        // X paints the visible photo as a background, with an aria-hidden
        // <img> holding its source. Read only that exact article media link.
        let link: string | undefined;
        for (const image of (photo || anchor).querySelectorAll<HTMLImageElement>('img')) {
            if (image.closest('a[href]') !== anchor) continue;
            link = articleCdnImage(image.currentSrc) || articleCdnImage(image.src);
            if (link) break;
        }
        if (!link && photo) {
            for (const element of photo.querySelectorAll('[style*="background-image"]')) {
                if (!visible(element) || element.closest('a[href]') !== anchor) continue;
                const source = getComputedStyle(element).backgroundImage.match(/^url\(["']?(.*?)["']?\)$/)?.[1];
                if (source && (link = articleCdnImage(source))) break;
            }
        }
        append('\n\n![Article image](<' + (link || permalink) + '>)\n\n');
        return true;
    }
    function articleImage(element: HTMLImageElement) {
        const anchor = element.closest<HTMLAnchorElement>('a[href]');
        if (anchor && articleMedia(anchor)) return;
        const link = articleCdnImage(element.currentSrc) || articleCdnImage(element.src);
        if (link) append('\n\n![Article image](<'+link+'>)\n\n');
        else if (!warnings.includes('external_or_unavailable_images_omitted')) warnings.push('external_or_unavailable_images_omitted');
    }
    if (xBody && articleRegion) {
        for (const anchor of articleRegion.querySelectorAll<HTMLAnchorElement>('a[href*="/media/"]'))
            if (!xBody.contains(anchor)) articleMedia(anchor);
        const coverSelector = '[data-article-part="cover"] img, [data-testid="twitterArticleCoverMedia"] img, [data-testid="twitterArticleCoverImage"] img, [data-testid="tweetPhoto"] img';
        for (const cover of articleRegion.querySelectorAll<HTMLImageElement>(coverSelector))
            if (!xBody.contains(cover) && cover.closest('article') === xBody.closest('article') &&
                !cover.closest('[data-testid="quoteTweet"]') && visible(cover)) articleImage(cover);
    }
    function walk(root:Element,batchPost:boolean){
        if(batchPost)parts.length=0;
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
                    const part = raw.slice(0, limit + 1);
                    bodyText ||= !!part.trim();
                    if (substackPost) append(part.replace(/\s+/g, ' ').replace(/[\\#]/g, '\\$&'));
                    else append(xBody ? part.replaceAll('![Article image](', '\\![Article image](') : part);
                    if (raw.length > limit + 1)
                        truncated = true;
                }
                continue;
            }
            if (node.nodeType !== Node.ELEMENT_NODE || !visible(node as Element))
                continue;
            const e = node as Element;
            if (batchPost && e.matches(expandControl+',[data-testid="quoteTweet"], [data-testid="card.wrapper"], [role="link"]:not(a), article')) continue;
            if (batchPost && e instanceof HTMLImageElement && e.alt) append(e.alt);
            if (xBody && e instanceof HTMLAnchorElement) articleMedia(e);
            if (e.tagName === 'IMG' || e.tagName === 'PICTURE' && !xBody) {
                if (e.tagName === 'IMG' && xBody) articleImage(e as HTMLImageElement);
                continue;
            }
            if (xBody && e !== root && e.matches('article, [data-testid="quoteTweet"], [role="link"][data-href*="/status/"]'))
                continue;
            if (blocks.has(e.tagName))
                append('\n');
            if (substackPost && /^H[1-6]$/.test(e.tagName))
                append('#'.repeat(Number(e.tagName[1]))+' ');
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
        if (substackPost)
            return parts.join('').split('\n').map(s => s.trim()).filter(Boolean).join('\n\n');
        return parts.join('').replace(/\n{3,}/g, '\n\n').trim();
    }
    // Read only public article metadata. Never use application state, evaluate
    // scripts, or take subscriber text from a structured-data articleBody.
    function substackMetadata() {
        const clean = (value: unknown) => typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : '';
        const head = (key: string) => clean(document.head.querySelector<HTMLMetaElement>(
            `meta[name="${key}" i],meta[property="${key}" i]`)?.content);
        const slug = location.pathname.replace(/\/$/, '');
        type Data = Record<string, unknown>;
        const object = (v: unknown): v is Data => !!v && typeof v === 'object' && !Array.isArray(v);
        const matches: Data[] = [];
        const unlinked: Data[] = [];
        let remaining = limit;
        for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
            const raw = script.textContent || '';
            if (raw.length > remaining) continue;
            remaining -= raw.length;
            let data: unknown;
            try { data = JSON.parse(raw); } catch { continue; }
            const nodes = Array.isArray(data) ? data : object(data) && Array.isArray(data['@graph']) ? data['@graph'] : [data];
            for (const node of nodes) {
                if (!object(node) || !['Article','NewsArticle','BlogPosting'].includes(clean(node['@type']))) continue;
                const page = node.mainEntityOfPage;
                const url = clean(node.url || (object(page) ? page['@id'] : page) || node['@id']);
                if (!url) { unlinked.push(node); continue; }
                try {
                    const candidate = new URL(url, location.href);
                    if (candidate.origin === location.origin && candidate.pathname.replace(/\/$/, '') === slug) matches.push(node);
                } catch { continue; }
            }
        }
        const post = matches.length === 1 ? matches[0] : undefined;
        const gated = (node: unknown) => object(node) && (node.isAccessibleForFree === false ||
            clean(node.isAccessibleForFree).toLowerCase() === 'false');
        const candidates = matches.length ? matches : unlinked.length === 1 ? unlinked : [];
        const restricted = candidates.some(node => gated(node) ||
            (Array.isArray(node.hasPart) ? node.hasPart.some(gated) : gated(node.hasPart)));
        const author = post?.author;
        const people = Array.isArray(author) ? author : [author];
        const person = people[0];
        const name = object(person) ? (!person['@type'] || person['@type'] === 'Person' ? clean(person.name) : '') : clean(person);
        const byline = title.match(/^(.+?)\s+[-–—]\s+by\s+(.+?)(?:\s+[-–—|]\s+.+)?$/i);
        const headline = clean(post?.headline) || head('og:title') || byline?.[1];
        const titleAuthor = byline && (headline === byline[1] || headline === title) ? byline[2] : undefined;
        const authorName = [name, head('author'), head('article:author'), titleAuthor]
            .find(value => value && !/https?:|[<>]/i.test(value));
        return {
            restricted,
            headline: headline === title && byline ? byline[1] : headline,
            author: people.length > 1 ? undefined : authorName,
            date: clean(post?.datePublished) || head('article:published_time'),
        };
    }
    // A newsletter can render its heading and byline beside the body. Keep
    // them in the saved metadata, never in the extracted article text.
    function articleMetadata(body: Element) {
        const container = 'article,[itemtype$="/Article"],[itemtype$="/NewsArticle"]';
        const article = body.closest(container) || body.closest('.post-content');
        const post = newsletter;
        const headers = post ? Array.from(document.querySelectorAll('.post-header')).filter(e =>
            !e.closest('aside,blockquote,[role="comment"]') && (!e.closest(container) || e.closest(container) === article)
            && readable(e,e.closest('header') || undefined)) : [];
        const region = headers.length === 1 ? headers[0] : article;
        if (!post && (!region || !visible(region))) return {};
        const unique = (selector: string, timestamp = false) => {
            const names = new Set<string>();
            if (!region) return;
            for (const element of region.querySelectorAll<HTMLElement>(selector)) {
                if ((region === article && (element.closest(container) || element.closest('.post-content')) !== article) ||
                    element.closest('blockquote, [itemprop="comment"], [role="comment"]') ||
                    (body !== article && body.contains(element))) continue;
                const header = element.closest('header');
                const allowedHeader = header && (region.contains(header) || header.contains(region)) ? header : undefined;
                if (!readable(element, allowedHeader)) continue;
                const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
                const parts: string[] = [];
                while (walker.nextNode()) {
                    const node = walker.currentNode;
                    if (node.parentElement && readable(node.parentElement, allowedHeader)) parts.push(node.nodeValue || '');
                }
                const label = parts.join('').replace(/\s+/g,' ').trim();
                if (!label) continue;
                const value = timestamp ? element.getAttribute('datetime') : label;
                if (value) names.add(value);
                if (names.size > 1) return null;
            }
            return names.values().next().value;
        };
        const headline = unique('h1, [itemprop="headline"], .post-title') ?? post?.headline;
        const visibleAuthor = unique('a[rel~="author"], [itemprop="author"] [itemprop="name"], .byline-names a, .post-header .byline a[href*="/@"]');
        const author = visibleAuthor === undefined ? post?.author : visibleAuthor;
        const date = unique('time[itemprop="datePublished"], header time[datetime], .post-header time[datetime]', true) ?? post?.date;
        return { ...(headline ? {title:headline.slice(0,512)} : {}),
            ...(author && enc.encode(author).length <= 128 ? {author} : {}),
            ...(date && /^\d{4}-\d{2}-\d{2}(?:T[0-9:.+-]+Z?)?$/.test(date) && Number.isFinite(Date.parse(date)) ? {published:date} : {}) };
    }
    const text=walk(root,false);
    if (substackPost && truncated)
        return { ...meta, error: 'Substack article exceeds the page capture limit. Select an excerpt.' };
    if (!text || (xBody || substackPost) && !bodyText)
        return { ...meta, error: 'No visible text extracted.' };
    if (truncated)
        warnings.push('snapshot_truncated');
    if (location.href !== expectedUrl)
        return { ...meta, error: 'Page changed during extraction.' };
    return { ...meta, ...(profile === 'generic' ? articleMetadata(root) : {}), text, scope, warnings, truncated, format: xBody || substackPost ? 'markdown' as const : 'text' as const };
}
export function locatorObservation(raw: string, title = '', privateSignals = false): Observation { const url = captureLocator(raw), r = recognize(url); return { locator: url, observed_at: new Date().toISOString(), profile_hint: r.profile, metadata: { ...(title.trim() && title.trim() !== raw ? { title: utf8Cut(title.trim(), LIMITS.title) } : {}), ...(r.id ? { source_id: r.id } : {}) }, warnings: [], privateSignals }; }
export function contentObservation(content: string, raw?: string, title = ''): Observation { const o = raw ? locatorObservation(raw, title) : { observed_at: new Date().toISOString(), profile_hint: 'content' as const, metadata: {}, warnings: [], privateSignals: false }; return validateObservation({ ...o, snapshot: { scope: 'content_only', format: 'text', content, extractor: 'user_supplied', extractor_version: '1', truncated: false, warnings: [] } }, LIMITS); }
async function tabLocator(tab: Tab): Promise<string> {
    try { return captureLocator(tab.url); }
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
        const canonical = new URL(captureLocator(result[0].result));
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
    const t: Target = { tabId: tab.id, url: o.locator, title: o.metadata.title, mode, observation: o,
        ...(xArticleId(o.locator!) ? { xArticle: 'open_required' } : {}) };
    try {
        const results = await browser.scripting.executeScript({ target: { tabId: tab.id, frameIds: [0] }, func: readPage, args: [tab.url, 'metadata', o.profile_hint, o.metadata.source_id || '', LIMITS.snapshot, true], world: 'ISOLATED' });
        const r = results[0]?.result;
        if (results.length === 1 && r && 'url' in r && r.url === tab.url && !('error' in r && r.error)) {
            o.privateSignals = r.privateSignals;
            t.privateSignals = r.privateSignals;
            if ('selectionAvailable' in r)
                t.selectionAvailable = r.selectionAvailable;
            t.substackPost = r.substackPost;
            if (r.substackPost && r.privateSignals && mode === 'auto' && !t.selectionAvailable) t.mode = 'page';
            t.xArticle = r.xArticle || t.xArticle;
            if (r.title?.trim()) t.title = o.metadata.title = utf8Cut(r.title.trim(),LIMITS.title);
            else delete o.metadata.title;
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
    if (monitorProfile(target.url)) throw Error('Open Docsrc to monitor this source, or open an individual post or video to capture it.');
    const base = locatorObservation(target.url, target.title, target.privateSignals === true);
    const selected = mode === 'selection';
    const profile = base.profile_hint;
    const directArticle = !!xArticleId(target.url);
    if (mode === 'auto' && sensitivity !== 'public')
        throw Error('Unknown/restricted auto capture is disabled. Choose explicit preview or URL mode.');
    let r;
    try {
        const readMode = mode === 'auto' ? 'auto' : selected ? 'selection' : 'page';
        const results = await browser.scripting.executeScript({ target: { tabId: target.tabId, frameIds: [0] }, func: readPage, args: [tab.url, readMode, profile, base.metadata.source_id || '', selected ? limits.selection : limits.snapshot, mode !== 'auto'], world: 'ISOLATED' });
        if (results.length !== 1 || results[0]?.frameId !== 0 || !results[0].result)
            throw Error();
        r = results[0].result;
    }
    catch {
        const url = new URL(target.url);
        const newsletter = target.substackPost || url.hostname.endsWith('.substack.com') && url.pathname.startsWith('/p/');
        if (mode === 'auto' && !target.xArticle && !directArticle && !newsletter) {
            const current = await browser.tabs.get(target.tabId);
            if (current.url === tab.url && !current.incognito)
                return { ...base, warnings: ['viewer_dom_unavailable'] };
        }
        throw Error('Page injection unavailable. Select a safe locator or enter permitted content.');
    }
    if (!('url' in r) || r.url !== tab.url || !('observed_at' in r))
        throw Error('Page observation mismatch.');
    const current = await browser.tabs.get(target.tabId);
    if (current.url !== tab.url || current.incognito)
        throw Error('Selected page changed.');
    if ('error' in r && r.error && (mode !== 'auto' || r.privateSignals || r.substackPost || target.substackPost || r.xArticle || target.xArticle || directArticle))
        throw Error(r.error);
    if (!selected && (directArticle || target.xArticle) && r.xArticle !== 'ready')
        throw Error('The X Article body is unavailable. Open the full article before capturing it.');
    const {title: tabTitle, ...identifiers} = base.metadata;
    const meta = { ...identifiers, ...(r.title?.trim() ? { title: utf8Cut(r.title, limits.title) } : {}), ...(r.language ? { language: r.language } : {}), ...('author' in r && r.author ? { author: utf8Cut(r.author, 128) } : {}), ...(r.published ? {published_at: r.published} : {}) };
    const obs: Observation = { ...base, metadata: meta, observed_at: r.observed_at, privateSignals: base.privateSignals || r.privateSignals, warnings: [] };
    if ('text' in r && typeof r.text === 'string') {
        const article = !selected && r.xArticle === 'ready';
        const newsletter = !selected && r.substackPost;
        obs.snapshot = { scope: r.scope as Snapshot['scope'], format: article || newsletter ? 'markdown' : 'text', content: r.text,
            extractor: article ? 'x_article_dom' : newsletter ? 'substack_dom' : selected ? 'firefox_selection' : 'bounded_semantic_dom',
            extractor_version: article || newsletter ? '1' : '0.1.0', truncated: !!r.truncated, warnings: r.warnings || [] };
        if (profile === 'generic' && !selected)
            obs.profile_hint = 'article';
    }
    return validateObservation(obs, limits);
}
