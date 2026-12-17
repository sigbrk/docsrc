/** Platform detection is independent of document capture/extraction. */
import { obj, fail } from './contracts.js';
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
    const display=title.replace(/\s*(?:\/|[-–—·])\s*(?:X|Twitter)\s*$/i,'')
        .replace(handle,'').replace(/\s+/g,' ').trim().replace(/\s*[-–—·]\s*$/,'').trim();
    return display&&display.toLowerCase()!==p.handle.toLowerCase()?display+' · @'+p.handle:'@'+p.handle;
}
export function monitoringPath(p:Profile):string {
    return '/api/v2/monitoring/'+p.kind+'/'+p.handle;
}
export type Example = {excerpt:string; relevance:string|null; archival_value:string|null; time_sensitivity:string|null; horizon:string|null; explanation:string};
export type Rubric = {research_interests?:string|null; relevance_boundaries?:string|null; archival_criteria?:string|null; time_sensitivity_criteria?:string|null; positive_examples?:Example[]|null; negative_examples?:Example[]|null; borderline_examples?:Example[]|null};
export type Policy = {admission:string|null; archive:string|null; delivery_enabled:boolean|null; classifier:Rubric|null};
export type FollowedPost = {url:string;author:string;handle:string;published_at:string;captured_at:string;text:string;truncated:boolean};
export type DiscoveryContext = {url:string;note:string;excerpt:string;post:FollowedPost|null;include_excerpt:boolean};
export type Account = {author_url:string; enabled:boolean; priority:boolean; monitoring_reason:string; media:string|null; image_max_bytes:number; video_max_bytes:number; include_thread:boolean; include_replies:boolean; reply_criteria?:'selective'|'normal'; discovery_context?:DiscoveryContext|null; admission:string|null; policy:Policy|null; initial_mode:string|null; backfill_days:number|null; poll_interval_seconds:number|null};
export type Monitoring = {schema:'AuthorMonitoring/v1'; kind:'twitter'; collection:string; generation:string|null; revision:number|null; queued:boolean; monitored:boolean; connector_enabled:boolean|null; account:Account; parent_policy:Omit<Policy,'classifier'>; default_media:string; min_interval_seconds:number; max_interval_seconds:number; priority_count:number; priority_author_limit:number; initial_mode:string; backfill_days:number|null};
export function monitoringResult(value:unknown,p:Profile,collection:string):Monitoring {
    const r=obj(value), a=obj(r.account), parent=obj(r.parent_policy);
    if(r.schema!=='AuthorMonitoring/v1'||r.collection!==collection||r.kind!==p.kind||
       typeof r.monitored!=='boolean'||typeof r.queued!=='boolean'||
       (r.connector_enabled!==null&&typeof r.connector_enabled!=='boolean')||
       (r.generation!==null&&(typeof r.generation!=='string'||!/^[a-f0-9]{32}$/.test(r.generation)))||
       (r.revision!==null&&(typeof r.revision!=='number'||!Number.isSafeInteger(r.revision)||r.revision<1))||
       ((r.generation===null)!==(r.revision===null))||
       (typeof a.author_url!=='string'||monitorProfile(a.author_url)?.url.toLowerCase()!==p.url.toLowerCase())||
       !['automatic','review'].includes(String(parent.admission))||
       !['all','all_relevant','relevant_and_durable','none'].includes(String(parent.archive))||
       typeof parent.delivery_enabled!=='boolean'||typeof a.monitoring_reason!=='string'||
       typeof a.enabled!=='boolean'||typeof a.priority!=='boolean'||
       typeof r.min_interval_seconds!=='number'||typeof r.max_interval_seconds!=='number'||
       typeof r.priority_count!=='number'||typeof r.priority_author_limit!=='number')
        fail('Invalid or mismatched author monitoring response.');
    return value as Monitoring;
}
