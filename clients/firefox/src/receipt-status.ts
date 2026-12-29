import { videoResults, videoSteps } from './video-results.js';
import type { Receipt } from './contracts.js';
export const RECENT_LIMIT = 5;
export type CaptureLabel = 'Submitted' | 'Processing' | 'Saved' | 'Already saved' | 'Staged' | 'Partially saved' | 'Failed' | 'Status unknown' | 'Dismissed' | 'Filtered' | 'Deleted' | 'Withdrawn' | 'Unavailable' | 'Registered' | 'Review required' | 'Forward queued' | 'Forwarded' | 'Waiting for consumer';
export type Outcome = { label: CaptureLabel; detail: string };
export type ReceiptEntry = { base: string; binding: string; historyBinding?: string; clientKey: string; submittedAt?: string; requestDigest?: string; receipt: Receipt; checkedAt?: number; stale?: boolean; requestedRetrieval?: boolean };
export function outcome(i: Receipt['items'][number], requested?: boolean): Outcome & { message: string } {
    // The confirmation is independent of the diagnostics shown in Recent captures.
    const result = (label: CaptureLabel, detail: string, message = (label+'. '+detail).trim()) => ({
        message,
        label, detail:[detail,...videoSteps(i.video_results).map(step=>step.text)].filter(Boolean).join(' '),
    });
    const scope = i.coverage || i.accepted_scope || 'unspecified scope';
    const reasons: Record<string, string> = {
        yt_dlp_missing: 'yt-dlp is missing on the bridge',
        legacy_caption_placeholder: 'capture the video URL again with the updated bridge',
        caption_track_unavailable: 'no subtitles in the requested language',
        caption_provider_unavailable: 'the bridge could not retrieve subtitles',
        tweet_provider_unavailable: 'the tweet provider did not return the post',
        retrieval_unavailable: 'the bridge could not retrieve the URL',
        retrieval_format_unsupported: 'the response format could not be read',
    };
    const reason = i.reason ? ` (${reasons[i.reason] || i.reason})` : '';
    const unknown = (detail: string) => result('Status unknown', detail);
    const fallback = i.accepted_scope === 'visible_post_fallback' ? ' Only the visible X post was captured.' : '';
    if (i.handling_intent === 'forward' && i.disposition === 'forwarded') {
        if (i.state !== 'registered' || i.reference_state !== 'vault_not_applicable' || !i.version_id || i.native_commit_verified)
            return unknown('Forwarding has no confirmed delivery receipt.');
        if (i.delivery_state === 'acknowledged') return result('Forwarded',fallback.trim());
        if (i.delivery_state === 'pending') return result('Forward queued',fallback.trim());
        if (i.delivery_state === 'waiting') return result('Waiting for consumer','Route this forward from Consumers in Docsrc.' + fallback);
        return result('Unavailable','The forward has no active or acknowledged consumer delivery.');
    }
    {
        if (i.reference_state === 'withdrawn') return result('Withdrawn','Reference was withdrawn; previous save is not current.');
        if (i.retention === 'deleted') return result('Deleted','Retained input was deleted.');
        if (i.disposition === 'filtered') return result('Filtered','Filtered from ordinary library admission.');
        if (i.reference_state === 'unavailable' || i.retention === 'unavailable' && i.state === 'registered') return result('Unavailable','Reference or retained input unavailable.' + reason);
        if (i.state === 'dismissed') return result('Dismissed','Server dismissed this item.');
        if (i.state === 'needs_reconciliation' || i.reference_state === 'unknown') return unknown('Reconciliation required; commit not confirmed.');
        if (i.reference_state === 'staged' && i.disposition === 'staged' && i.retention === 'available' && i.state !== 'registered' && !i.native_commit_verified) return result('Staged',fallback.trim());
        if (i.disposition !== 'retained') return unknown('Inconsistent disposition and reference state.');
        if (i.reference_state === 'saved' || i.reference_state === 'partially_saved') {
            if (i.state !== 'registered' || i.native_commit_verified !== true || !i.version_id || !i.coverage || i.retention !== 'available') return unknown('Missing verified reference commit or inconsistent status.');
            // Older history recorded X Article image downloads as body retrieval.
            const savedArticleSnapshot = i.accepted_scope === 'article_extract' && i.retrieval_state === 'not_requested' &&
                ['partial','full_text'].includes(i.coverage);
            const requestedBody = savedArticleSnapshot ? false : requested;
            if (requestedBody === false && i.retrieval_state !== 'not_requested' || requestedBody === true && i.retrieval_state === 'not_requested') return unknown('Server outcome contradicts the submitted acquisition policy.');
            if (i.reference_state === 'partially_saved' && i.retrieval_state === 'requested') return unknown('Partial commit has no final retrieval outcome.');
            const delivery = i.handling_intent !== 'save_and_forward' ? '' :
                i.delivery_state === 'pending' ? ' Forward queued.' :
                i.delivery_state === 'waiting' ? ' Waiting for consumer. Route this forward from Consumers in Docsrc.' :
                i.delivery_state === 'acknowledged' ? ' Forwarded.' :
                ' The forward has no active or acknowledged consumer delivery.';
            if (i.reference_state === 'partially_saved') {
                if (fallback) return result('Partially saved',fallback.trim()+delivery,
                    'Visible X post saved. Native retrieval was unavailable.'+delivery);
                return result('Partially saved',`Reference committed at ${scope}; acquisition or extraction incomplete${reason}.` + delivery);
            }
            if (requestedBody && (i.retrieval_state !== 'complete' || ['locator_only','link_only','metadata_only','response_only','browser_snapshot','supplied_text'].includes(scope))) return unknown('Requested retrieval not confirmed at a content-bearing scope.');
            if (i.retrieval_state !== 'complete' && i.retrieval_state !== 'not_requested') return unknown('Saved result has inconsistent retrieval state.');
            const label=i.already_saved ? 'Already saved' : 'Saved';
            return result(label, (savedArticleSnapshot
                ? 'Article text from the browser is in the Library.' : `Reference committed at ${scope}${reason}.`) + delivery, label+'.'+delivery);
        }
        if (i.reference_state === 'vault_not_applicable' && i.state === 'registered' && i.version_id) return result('Registered','Registered without a vault note.');
        if (i.reference_state !== 'not_saved' || i.native_commit_verified) return unknown('Inconsistent processing and reference state.');
    }
    switch (i.state) {
        case 'queued': return result('Submitted', i.reason === 'caption_provider_unavailable'
            ? 'Subtitle retrieval failed. An automatic retry is scheduled.'
            : 'Accepted by server; awaiting processing.');
        case 'leased': return result('Processing','Worker is processing this capture.');
        case 'needs_review': return result('Review required','Review required; not saved to the library.');
        case 'failed': case 'blocked_clinical': return result('Failed','Processing failed or was blocked' + reason + (i.payload_available ? '; retained input is available for review.' : '.'));
        case 'dismissed': return result('Dismissed','Server dismissed this item.');
        case 'needs_reconciliation': return unknown('Reconciliation required; commit not confirmed.');
        case 'registered': return unknown('Registration lacks verified reference proof.');
        default: return unknown('No recognized processing outcome.');
    }
}
// Explicit whitelist: no source bytes, locator, title, note, rationale or arbitrary response fields.
export function redactReceipt(r: Receipt): Receipt {
    return { id:r.id, destination:r.destination, request_key:r.request_key, received_at:r.received_at, items:r.items.map(i=>({
        ...(i.video_results?{video_results:videoResults(i.video_results)}:{}),
        id:i.id,client_id:i.client_id,state:i.state,reason:i.reason,version_id:i.version_id,handling_intent:i.handling_intent,user_assessment:i.user_assessment?{confidence:i.user_assessment.confidence}:undefined,coverage:i.coverage,retrieval_state:i.retrieval_state,delivery_state:i.delivery_state,reference_state:i.reference_state,disposition:i.disposition,retention:i.retention,native_commit_verified:i.native_commit_verified,already_saved:i.already_saved,retryable:i.retryable,payload_available:i.payload_available,accepted_scope:i.accepted_scope,updated_at:i.updated_at,revision:i.revision,publication_state:i.publication_state
    })) };
}
