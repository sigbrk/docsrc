/** Platform detection is independent of document capture/extraction. */
import { obj, fail } from './contracts.js';
import { monitorProfile, type Profile } from './author-profile.js';
export { monitorProfile, profileTitle, type Profile } from './author-profile.js';
export function monitoringPath(p:Profile):string {
    return '/api/v2/monitoring/'+p.kind+'/'+p.handle;
}
export type Example = {excerpt:string; relevance:string|null; archival_value:string|null; time_sensitivity:string|null; horizon:string|null; explanation:string};
export type Rubric = {research_interests?:string|null; relevance_boundaries?:string|null; archival_criteria?:string|null; time_sensitivity_criteria?:string|null; positive_examples?:Example[]|null; negative_examples?:Example[]|null; borderline_examples?:Example[]|null};
export type Policy = {admission:string|null; archive:string|null; delivery_enabled:boolean|null; classifier:Rubric|null};
export type FollowedPost = {url:string;author:string;handle:string;published_at:string;captured_at:string;text:string;truncated:boolean};
export type DiscoveryContext = {url:string;note:string;excerpt:string;post:FollowedPost|null;include_excerpt:boolean};
export type SourceSelection = {id:string;revision:number};
export const researchPriorities = {high:'High',standard:'Standard',experimental:'Experimental'} as const;
export type ResearchPriority = keyof typeof researchPriorities;
export type SourceChoice = SourceSelection & {name:string;monitoring_reason:string;research_priority?:ResearchPriority;aliases:string[];endpoints:string[]};
export type PollTier = 'high'|'standard'|'low';
export type Account = {source_identity?:SourceSelection|null;research_priority?:ResearchPriority|null;author_url:string; enabled:boolean; priority:boolean; poll_tier?:PollTier|null; monitoring_reason:string; media:string|null; image_max_bytes:number; video_max_bytes:number; include_thread:boolean; include_reposts?:boolean; include_replies:boolean; reply_criteria?:'selective'|'normal'; discovery_context?:DiscoveryContext|null; admission:string|null; policy:Policy|null; initial_mode:string|null; backfill_days:number|null; poll_interval_seconds:number|null};
export type Monitoring = {source_choices?:SourceChoice[];schema:'AuthorMonitoring/v1'; kind:'twitter'; collection:string; generation:string|null; revision:number|null; queued:boolean; monitored:boolean; connector_enabled:boolean|null; classifier_enabled?:boolean; account:Account; parent_policy:Omit<Policy,'classifier'>; default_media:string; min_interval_seconds:number; max_interval_seconds:number; priority_count:number; priority_author_limit:number; initial_mode:string; backfill_days:number|null};
function validSourceSelection(value:unknown):boolean {
    if(value===null||value===undefined)return false;
    const r=obj(value);
    return typeof r.id==='string'&&/^[a-f0-9]{32}$/.test(r.id)&&typeof r.revision==='number'&&Number.isSafeInteger(r.revision)&&r.revision>=1;
}
function validResearchPriority(value:unknown):boolean {
    return typeof value==='string'&&Object.hasOwn(researchPriorities,value);
}
export function monitoringResult(value:unknown,p:Profile,collection:string):Monitoring {
    const r=obj(value), a=obj(r.account), parent=obj(r.parent_policy);
    if(r.schema!=='AuthorMonitoring/v1'||r.collection!==collection||r.kind!==p.kind||
       typeof r.monitored!=='boolean'||typeof r.queued!=='boolean'||
       (r.connector_enabled!==null&&typeof r.connector_enabled!=='boolean')||
       (r.classifier_enabled!==undefined&&typeof r.classifier_enabled!=='boolean')||
       (r.generation!==null&&(typeof r.generation!=='string'||!/^[a-f0-9]{32}$/.test(r.generation)))||
       (r.revision!==null&&(typeof r.revision!=='number'||!Number.isSafeInteger(r.revision)||r.revision<1))||
       ((r.generation===null)!==(r.revision===null))||
       (typeof a.author_url!=='string'||monitorProfile(a.author_url)?.url.toLowerCase()!==p.url.toLowerCase())||
       !['automatic','review'].includes(String(parent.admission))||
       !['all','all_relevant','relevant_and_durable','none'].includes(String(parent.archive))||
       typeof parent.delivery_enabled!=='boolean'||typeof a.monitoring_reason!=='string'||
       (a.source_identity!=null&&!validSourceSelection(a.source_identity))||
       (a.research_priority!=null&&!validResearchPriority(a.research_priority))||
       (r.source_choices!==undefined&&(!Array.isArray(r.source_choices)||r.source_choices.some(value=>{
           if(!validSourceSelection(value))return true;const s=obj(value);
           if(s.research_priority!==undefined&&!validResearchPriority(s.research_priority))return true;
           return typeof s.name!=='string'||typeof s.monitoring_reason!=='string'||!Array.isArray(s.aliases)||!s.aliases.every(v=>typeof v==='string')||!Array.isArray(s.endpoints)||!s.endpoints.every(v=>typeof v==='string');
       })))||
       typeof a.enabled!=='boolean'||typeof a.priority!=='boolean'||
       (a.poll_tier!=null&&!['high','standard','low'].includes(String(a.poll_tier)))||
       typeof r.min_interval_seconds!=='number'||typeof r.max_interval_seconds!=='number'||
       typeof r.priority_count!=='number'||typeof r.priority_author_limit!=='number')
        fail('Invalid or mismatched author monitoring response.');
    return value as Monitoring;
}
