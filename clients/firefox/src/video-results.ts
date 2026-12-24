// Keep only known diagnostic codes in session history, never provider text or URLs.
const captions = {
    broadcast_lookup_failed: 'Could not resolve the public X broadcast replay. Check replay availability and update yt-dlp.',
    broadcast_not_ended: 'Retry once X makes the completed replay available.',
    broadcast_media_failed: 'Replay download for transcription failed. Check FFmpeg, Whisper and manual media limits.',
    retrieved: 'Captions downloaded.',
    transcribed: 'Transcribed locally with Whisper.',
    no_matching_caption: 'No public captions matched the requested language.',
    no_public_track: 'The public playlist listed no captions.',
    language_unavailable: 'The playlist had no captions in the requested language.',
    no_master: 'The provider supplied no public video playlist.',
    no_video: 'No video listed for the focal post. Caption lookup skipped.',
    inventory_unavailable: 'X returned no media inventory. Could not check for captions.',
    master_failed: 'Could not read the public video playlist.',
    playlist_failed: 'Captions detected, but the subtitle playlist could not be read.',
    unsupported_playlist: 'Captions detected, but the segment list was unsupported or too long.',
    download_failed: 'Captions detected, but the download failed.',
    invalid_vtt: 'Downloaded captions had no usable WebVTT cues in the requested language.',
    unverified_media_identity: 'Could not verify the video ID for caption lookup.',
    identity_mismatch: 'The caption provider returned a different post or video.',
    yt_dlp_missing: 'Install yt-dlp on the server for fallback lookup.',
    metadata_failed: 'yt-dlp could not read public video metadata. Update yt-dlp and retry.',
    output_limit: 'Caption retrieval exceeded the server output limit.',
    video_not_downloaded: 'Local transcription needs a downloaded video.',
    whisper_failed: 'MLX Whisper could not start or produce a transcript. Check server tools on Overview.',
    model_failed: 'Whisper model unavailable or invalid. Check the model on Overview.',
    ffprobe_failed: 'FFprobe could not inspect the video. Check FFmpeg on Overview.',
    decode_failed: 'FFmpeg could not decode the audio. Check the media and server tools on Overview.',
    no_audio: 'The downloaded video contains no audio track.',
    duration_limit: 'Audio exceeds the transcription limit. Check Settings → Acquisition.',
    no_speech: 'Whisper found no readable speech.',
    invalid_transcript: 'Whisper output was invalid. See Operations → Capture diagnostics.',
    timing_warning: 'Whisper timestamps may be inaccurate. See Operations → Capture diagnostics.',
    transcription_timeout: 'Local transcription timed out. Check server load and retry.',
    transcription_disk_full: 'Local transcription ran out of disk space. Free temporary storage on the server.',
    transcription_output_limit: 'Local transcription exceeded the server output budget.',
    transcription_failed: 'Local transcription failed. Check Whisper and FFmpeg on the server.',
    caption_retrieval_failed: 'Public caption retrieval failed.',
};
const video = {
    broadcast:'X broadcast detected', not_detected:'not detected', downloaded:'downloaded', skipped:'detected · download off', detected:'detected',
    failed:'detected · download failed. Check the server media limit or retry.',
};
type Code = keyof typeof captions;
export type VideoResult = {video:keyof typeof video; captions:Code[]; http_status?:number; timeout?:boolean};
export function videoResults(raw:unknown):VideoResult[]|undefined {
    if(!Array.isArray(raw))return;
    const results:VideoResult[]=[];
    for(const item of raw.slice(0,4)){
        if(typeof item?.video!=='string'||!Object.hasOwn(video,item.video)||!Array.isArray(item.captions))continue;
        const codes=item.captions.slice(0,2).filter((c:unknown)=>typeof c==='string'&&Object.hasOwn(captions,c));
        if(codes.length)results.push({video:item.video,captions:codes,
            http_status:Number.isInteger(item.http_status)&&item.http_status>=300&&item.http_status<=599?item.http_status:undefined,
            timeout:item.timeout===true});
    }
    return results.length?results:undefined;
}
export function videoSteps(results:VideoResult[]=[]) {
    return results.flatMap((v,index)=>{
        const name=results.length>1?'Video '+(index+1):'Video';
        const detail=v.captions.map(c=>captions[c]).join(' ')+(v.http_status?' HTTP '+v.http_status+'.':'')+
            (v.timeout?' Request timed out.':'');
        if(v.video==='not_detected')return [{text:detail,tone:v.captions.includes('no_video')?'neutral':'warn'}];
        return [{text:v.video==='broadcast'?video.broadcast:name+' '+video[v.video],tone:v.video==='failed'?'warn':v.video==='downloaded'?'good':'neutral'},
            {text:detail,tone:!v.captions.includes('timing_warning')&&v.captions.some(c=>c==='retrieved'||c==='transcribed')?'good':'warn'}];
    });
}
