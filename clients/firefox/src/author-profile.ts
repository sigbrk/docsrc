/** Canonical profile detection for capture and monitoring. */
export type Profile = {kind:'twitter'; handle:string; url:string} |
    {kind:'youtube'; handle:string; url:string; channelId?:string};

// Mirror acquisition.author_urls.youtube_channel_locator. The server resolves
// aliases to the permanent, case-sensitive UC ID before editing a watch list.
const channelTabs=new Set('featured videos shorts streams live playlists community posts channels about podcasts store'.split(' '));
export const channelIdPattern=/^UC[A-Za-z0-9_-]{22}$/;
function youtubeProfile(u:URL):Profile|undefined {
    if(!['www.youtube.com','youtube.com','m.youtube.com'].includes(u.hostname))return;
    const parts=u.pathname.slice(1).replace(/\/$/,'').split('/').map(decodeURIComponent);
    const first=parts[0]!;
    const count=first.startsWith('@')?1:2;
    if(parts.length===count+1&&channelTabs.has(parts[count]!))parts.pop();
    if(parts.length!==count)return;
    const base='https://www.youtube.com/';
    if(first==='channel'){
        const channelId=parts[1]!;
        if(!channelIdPattern.test(channelId))return;
        return {kind:'youtube',handle:channelId,channelId,url:base+'channel/'+channelId};
    }
    if(count===2&&first!=='user'&&first!=='c')return;
    const name=count===1?first.slice(1):parts[1]!;
    if(!/^[\p{L}\p{M}\p{N}._-]{1,128}$/u.test(name)||name==='.'||name==='..')return;
    const prefix=count===1?'@':first+'/';
    return {kind:'youtube',handle:prefix+name,url:base+prefix+encodeURIComponent(name)};
}
const reserved = new Set('home explore search settings messages notifications compose intent i login logout signup tos privacy share bookmarks lists jobs premium communities grok'.split(' '));
const platforms = [
    youtubeProfile,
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
    if(p.kind==='youtube')return title.replace(/^\(\d+\+?\)\s*/,'').replace(/\s*[-–—·]\s*YouTube\s*$/i,'').trim()||p.handle;
    const handle=new RegExp('\\(?@'+p.handle+'\\)?(?![A-Za-z0-9_])','gi');
    const display=title.replace(/^\(\d+\+?\)\s*/,'').replace(/\s*(?:\/|[-–—·])\s*(?:X|Twitter)\s*$/i,'')
        .replace(handle,'').replace(/\s+/g,' ').trim().replace(/\s*[-–—·]\s*$/,'').trim();
    return display&&display.toLowerCase()!==p.handle.toLowerCase()?display+' · @'+p.handle:'@'+p.handle;
}
