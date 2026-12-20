// Capture just the X CDN references emitted by the article reader.
export const ARTICLE_IMAGES_MAX = 62; // Capture packet reserves two artifacts for its original and observation.
const IMAGE = /^!\[Article image\]\(<(https:\/\/pbs\.twimg\.com\/media\/[^<>\s]{1,512})>\)$/gm;
const PATH = /^\/media\/[A-Za-z0-9_-]+(?:\.(?:jpg|jpeg|png|webp|gif|avif))?$/;
const OPTIONS = {format: /^(jpg|jpeg|png|webp|gif|avif)$/, name: /^(orig|large|medium|small|thumb|\d{2,4}x\d{2,4})$/};
const TYPES = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif']);

export function articleImageUrls(snapshot: string): Set<string> {
    const urls = new Set<string>();
    for (const match of snapshot.matchAll(IMAGE)) {
        const href = match[1]!;
        const url = new URL(href);
        const options = [...url.searchParams];
        if (url.hash || !PATH.test(url.pathname) || new Set(options.map(([key]) => key)).size !== options.length ||
            options.some(([key, value]) => !Object.hasOwn(OPTIONS, key) || !OPTIONS[key as keyof typeof OPTIONS].test(value))) continue;
        urls.add(href);
        if (urls.size >= ARTICLE_IMAGES_MAX) break;
    }
    return urls;
}

async function download(url: string, limit: number, signal: AbortSignal): Promise<string | undefined> {
    try {
        const response = await fetch(url, {mode: 'cors', credentials: 'omit', redirect: 'error',
            referrerPolicy: 'no-referrer', signal});
        const declared = Number(response.headers.get('Content-Length'));
        if (!response.ok || declared > limit ||
            !TYPES.has(response.headers.get('Content-Type')?.split(';')[0]?.trim() || '') || !response.body) {
            await response.body?.cancel();
            return;
        }
        const reader = response.body.getReader();
        let length = 0, binary = '';
        while (true) {
            const {value,done} = await reader.read();
            if (done) return binary ? btoa(binary) : undefined;
            length += value.byteLength;
            if (length > limit) {
                await reader.cancel();
                return;
            }
            for (let offset = 0; offset < value.byteLength; offset += 8192)
                binary += String.fromCharCode(...value.subarray(offset, offset + 8192));
        }
    } catch { /* The server can retrieve this image if Firefox cannot. */ }
}

export async function browserArticleImages(snapshot: string, envelopeSpace: number): Promise<Record<string,string>> {
    const signal = AbortSignal.timeout(8000);
    let space = envelopeSpace - ',"x_article_images":{}'.length;
    const images: Record<string,string> = {};
    for (const url of articleImageUrls(snapshot)) {
        if (signal.aborted || space < 8) break;
        const overhead = JSON.stringify(url).length + 4; // Key, colon, value quotes and optional separating comma.
        const limit = Math.floor((space - overhead) / 4) * 3;
        if (limit <= 0) continue;
        const data = await download(url, limit, signal);
        if (data) {
            space -= overhead + data.length;
            images[url] = data;
        }
    }
    return images;
}
