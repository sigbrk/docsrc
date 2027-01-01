import { browserArticleImages } from './article-media.js';
import { byteLength, envelope, type Capabilities, type Draft, type Mode } from './contracts.js';

type CaptureInput = Omit<Draft, 'acquisition' | 'confidence' | 'rationale' | 'confirmed'>;

export function captureDraft(input: CaptureInput, caps: Capabilities, requestedMode: Mode): Draft {
    let {mode, observation} = input;
    // The access marker can appear between opening the popup and pressing Save.
    if (mode === 'auto' && observation.privateSignals && observation.snapshot?.extractor === 'substack_dom' &&
        (input.handling === 'retain' || input.handling === 'stage'))
        input = {...input, sensitivity:'restricted'};
    const article = observation.snapshot?.extractor === 'x_article_dom';
    const tweetSnapshot = mode === 'auto' && observation.profile_hint === 'tweet' && observation.snapshot?.scope === 'visible_post';
    const tweetSnapshotFallback = tweetSnapshot && caps.tweetSnapshotFallback;
    if (article) mode = 'page';
    else if (mode === 'auto' && !tweetSnapshotFallback) {
        if (tweetSnapshot) observation = {...observation,snapshot:undefined};
        mode = observation.snapshot ? 'page' : 'url';
    }
    const fetch = !!observation.locator && input.sensitivity === 'public' &&
        (mode === 'url' || mode === 'paired' || article || tweetSnapshotFallback);
    const youtubeAudioFallback = (requestedMode === 'auto' || input.largeMediaOverride) &&
        mode === 'url' && fetch && observation.profile_hint === 'youtube' && caps.youtubeAudioFallback;
    return {
        ...input, mode, observation, acquisition: fetch ? 'server_if_allowed' : 'none',
        confidence: 'unassessed', rationale: '', confirmed: true,
        tweetMedia: article ? undefined : input.tweetMedia,
        tweetCaptionLanguage: article ? undefined : input.tweetCaptionLanguage,
        largeMediaOverride: input.largeMediaOverride && fetch && !article &&
            ['tweet','youtube'].includes(observation.profile_hint) ? true : undefined,
        tweetSnapshotFallback: tweetSnapshotFallback || undefined,
        youtubeAudioFallback: youtubeAudioFallback || undefined,
    };
}

export function hasArticleImages(draft: Draft, caps: Capabilities): boolean {
    return draft.observation.snapshot?.extractor === 'x_article_dom' &&
        draft.acquisition === 'server_if_allowed' && !!caps.xArticleImages;
}

export async function attachArticleImages(draft: Draft, caps: Capabilities, clientKey: string) {
    const snapshot = draft.observation.snapshot;
    if (!snapshot || !hasArticleImages(draft,caps)) return;
    const base = envelope(draft,caps,clientKey,new Date().toISOString());
    const images = await browserArticleImages(snapshot.content,caps.limits.request-byteLength(JSON.stringify(base)));
    if (Object.keys(images).length) draft.articleImages = images;
}
