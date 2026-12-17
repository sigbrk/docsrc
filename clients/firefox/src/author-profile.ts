/** Canonical profile detection for capture and monitoring. */
export type Profile = {kind:'twitter'; handle:string; url:string};
const reserved = new Set('home explore search settings messages notifications compose intent i login logout signup tos privacy share bookmarks lists jobs premium communities grok'.split(' '));
const platforms = [
    (u:URL):Profile|undefined => {
        if (!['x.com','twitter.com','www.x.com','www.twitter.com','mobile.twitter.com'].includes(u.hostname)) return;
        const m = /^\/([A-Za-z0-9_]{1,15})(?:\/(?:with_replies|media|highlights|articles))?\/?$/.exec(u.pathname);
        if (!m || reserved.has(m[1]!.toLowerCase())) return;
        return {kind:'twitter',handle:m[1]!,url:'https://x.com/'+m[1]};
    },
];
export function monitorProfile(raw?:string):Profile|undefined {
    if (!raw) return;
    try {
        const u=new URL(raw);
        if (!['http:','https:'].includes(u.protocol)||u.port||u.username||u.password) return;
        for (const detect of platforms) { const profile=detect(u); if(profile) return profile; }
    } catch { /* not a supported profile */ }
}
// Browser titles commonly repeat the handle and platform name. The shared
// source heading should show the page's display name and canonical handle once.
export function profileTitle(title:string,p:Profile):string {
    const handle=new RegExp('\\(?@'+p.handle+'\\)?(?![A-Za-z0-9_])','gi');
    const display=title.replace(/^\(\d+\+?\)\s*/,'').replace(/\s*(?:\/|[-–—·])\s*(?:X|Twitter)\s*$/i,'')
        .replace(handle,'').replace(/\s+/g,' ').trim().replace(/\s*[-–—·]\s*$/,'').trim();
    return display&&display.toLowerCase()!==p.handle.toLowerCase()?display+' · @'+p.handle:'@'+p.handle;
}
