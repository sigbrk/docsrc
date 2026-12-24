"""Original ingestor tweet identities and conservative matching, independent of storage."""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import html
import re
from urllib.parse import urlparse


TWITTER_AUTHOR_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def repost_text(value: object) -> bool:
    """Canonical X repost attribution on the focal status only."""
    return isinstance(value, str) and bool(re.match(r"^\s*RT\s+@[A-Za-z0-9_]{1,15}:", value))


def normalize_twitter_author_key(value: str | None) -> str:
    value = (value or "").strip().lstrip("@")
    if TWITTER_AUTHOR_KEY_RE.fullmatch(value):
        return value.lower()
    return ""


def twitter_key_from_url(value: str | None) -> str:
    value = (value or "").strip()
    if re.match(r"^https?://(?:www\.)?(?:x|twitter)\.com/i/(?:web/)?status/",value,re.I):
        return ""
    m = re.search(
        r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:/|$)",
        value,
        re.I,
    )
    return normalize_twitter_author_key(m.group(1)) if m else ""


def canonical_tweet_identity(
    author: str | None,
    handle_like: str | None,
    *,
    author_key: str | None = None,
    author_url: str | None = None,
    tweet_url: str | None = None,
    trust_bare_handle_like: bool = False,
) -> tuple[str | None, str | None]:
    """
    Return (display_author, author_key).

    `author` is the literal visible tweet display name; it is never fuzzy
    matched, corrected, canonicalized, translated, or expanded.

    `author_key` is the normalized X/Twitter handle without "@". Handles are
    identifiers, not names: spelling is never fuzzy-normalized or corrected.

    Trusted exact handle evidence, in order:
      1. canonical author_key
      2. X/Twitter tweet URL
      3. X/Twitter author URL
      4. explicit @handle in the handle field
      5. bare legacy handle only when the caller explicitly marks it trusted

    Model output is deliberately NOT allowed to turn an arbitrary bare ASCII
    string in the `handle` field into an identity key.
    """
    display = (author or "").strip()
    legacy = (handle_like or "").strip()

    explicit_key = normalize_twitter_author_key(author_key)
    url_key = (
        twitter_key_from_url(tweet_url)
        or twitter_key_from_url(author_url)
    )
    handle_at_key = (
        normalize_twitter_author_key(legacy)
        if legacy.startswith("@")
        else ""
    )
    trusted_bare_key = (
        normalize_twitter_author_key(legacy)
        if trust_bare_handle_like and not legacy.startswith("@")
        else ""
    )

    key = explicit_key or url_key or handle_at_key or trusted_bare_key

    author_at_key = (
        normalize_twitter_author_key(display)
        if display.startswith("@")
        else ""
    )

    # Strong reversed-field recovery: the `author` field contains a literal
    # @handle while `handle` contains something else. The literal @handle wins
    # exactly; the other field may be the display name.
    if author_at_key:
        if not explicit_key and not url_key:
            key = author_at_key
        if legacy and not legacy.startswith("@"):
            display = legacy
        elif normalize_twitter_author_key(display) == key:
            display = ""

    if not display and legacy and not legacy.startswith("@"):
        display = legacy

    if display.startswith("@") and normalize_twitter_author_key(display) == key:
        display = ""

    return display or None, key or None



def norm_handle(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip()
    if not s.startswith("@"):
        s = "@" + s
    return s.lower()


def handle_plain(s: str | None) -> str:
    return norm_handle(s).lstrip("@")


def norm_text(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip().lower()


def norm_ts(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", s):
        return s
    return None


def validated_screenshot_timestamp(
    timestamp: str | None,
    timestamp_raw: str | None,
) -> str | None:
    """
    Accept a model-derived absolute timestamp only when the visible/raw
    timestamp text itself contains the same four-digit year.

    This prevents a vision model from silently assigning an absolute year to
    timeline screenshots that only show relative dates/times.
    """
    ts = norm_ts(timestamp)
    if not ts:
        return None

    raw = (timestamp_raw or "").strip()
    year = ts[:4]

    if not raw or year not in raw:
        return None
    try:
        dt.datetime.fromisoformat(ts)
    except ValueError:
        return None

    return ts


def tweet_fingerprint(t: dict) -> str:
    q = t.get("quoted_tweet") or {}
    base = "\n".join([
        norm_handle(t.get("handle")),
        norm_ts(t.get("timestamp")) or "",
        norm_text(t.get("text")),
        norm_handle(q.get("handle")),
        norm_text(q.get("text")),
    ])
    return hashlib.sha256(base.encode()).hexdigest()


def screenshot_match_keys(
    t: dict,
) -> tuple[str, str | None, str | None]:
    handle = (
        normalize_twitter_author_key(t.get("author_key"))
        or normalize_twitter_author_key(t.get("handle"))
    )
    ts = validated_screenshot_timestamp(
        t.get("timestamp"),
        t.get("timestamp_raw"),
    )
    if not handle or not ts:
        return handle, None, None

    date = ts[:10]
    minute = ts[:16] if len(ts) >= 16 else None
    return handle, minute, date


def tweet_duplicate_text(s: str | None) -> str:
    s = norm_text(s)
    # URLs are often represented differently between screenshots and API
    # notes. Keep the surrounding tweet text as the comparison signal.
    s = re.sub(r"https?://\S+", " <url> ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def tweet_match_score(a, b):
    """No fuzzy matches across two known, different status IDs or handles.
    Fuzzy matching requires absolute matching date and (if both known) minute.
    Date-only matches require identical substantial text. Ambiguity is handled
    by the caller; never use fuzzy matching to merge two different API IDs.
    """
    aid, bid = a.get('status_id'), b.get('status_id')
    if aid and bid:
        return 2.0 if aid == bid else 0.0
    if not a.get('author_key') or a['author_key'] != b.get('author_key'):
        return 0.0
    if not a.get('timestamp_date') or a['timestamp_date'] != b.get('timestamp_date'):
        return 0.0
    am, bm = a.get('timestamp_minute'), b.get('timestamp_minute')
    if am and bm and am != bm:
        return 0.0
    raw_a, raw_b = a.get('text') or '', b.get('text') or ''
    urls_a=set(re.findall(r'https?://\S+',raw_a)); urls_b=set(re.findall(r'https?://\S+',raw_b))
    if urls_a and urls_b and urls_a!=urls_b:
        return 0.0
    x, y = tweet_duplicate_text(raw_a), tweet_duplicate_text(raw_b)
    if min(len(x), len(y)) < (20 if am and bm else 40):
        return 0.0
    if x == y:
        return 1.0
    if not am or not bm:
        return 0.0
    # Do not promote arbitrary substring matches (e.g. repeated slogans).
    if min(len(x), len(y)) / max(len(x), len(y)) < .85:
        return 0.0
    score = difflib.SequenceMatcher(None, x, y, autojunk=False).ratio()
    return score if score >= .95 else 0.0


def unique_tweet_match(candidate, rows):
    scored = [(tweet_match_score(candidate, r), r) for r in rows]
    exact = [r for s, r in scored if s == 2.0]
    if len(exact) == 1:
        return exact[0], 2.0
    if exact:
        return None, 0.0
    plausible = [(r, s) for s, r in scored if s]
    return plausible[0] if len(plausible) == 1 else (None, 0.0)


# Without a visible absolute date, only substantial exact focal text is a
# useful additional signal. Never substitute an invented date into the
# original matcher or relax its dated/known-status conflict rules.
MIN_UNDATED_TWEET_TEXT = 120


def undated_tweet_text_match(a: dict, b: dict) -> bool:
    if a.get("timestamp_date") and b.get("timestamp_date"):
        return False
    if not a.get("author_key") or a["author_key"] != b.get("author_key"):
        return False
    if a.get("status_id") and b.get("status_id") and a["status_id"] != b["status_id"]:
        return False
    if a.get("timestamp_minute") and b.get("timestamp_minute") and a["timestamp_minute"] != b["timestamp_minute"]:
        return False
    # Case, punctuation and URLs must agree. Only HTML escaping and
    # whitespace are normalized; no OCR correction or substring matching.
    def text(row: dict) -> str:
        return re.sub(r"\s+", " ", html.unescape(row.get("text") or "")).strip()
    x, y = text(a), text(b)
    return x == y and len(re.sub(r"https?://\S+", "", x).strip()) >= MIN_UNDATED_TWEET_TEXT


def live_status_id(url):
    """Accept only real status URLs, never use the supplied host for fetching."""
    if not isinstance(url, str) or any(c.isspace() for c in url):
        raise ValueError('expected an X/Twitter status URL')
    p = urlparse(url)
    if (p.scheme not in ('http', 'https') or p.netloc.lower() not in
            ('x.com', 'twitter.com', 'www.x.com', 'www.twitter.com', 'mobile.twitter.com')):
        raise ValueError('expected an X/Twitter status URL')
    m = re.fullmatch(r'/(?:[A-Za-z0-9_]{1,15}|i/web)/status/(\d{1,25})(?:/[^?#]*)?', p.path)
    if not m:
        raise ValueError('expected an X/Twitter status URL')
    return m[1]


def live_node_id(node):
    if not isinstance(node, dict):
        return ''
    value = str(node.get('id') or '')
    if re.fullmatch(r'\d{1,25}', value):
        return value
    try:
        return live_status_id(node.get('url'))
    except ValueError:
        return ''


def live_date_fields(value, include_time):
    from email.utils import parsedate_to_datetime
    if not isinstance(value, str) or not value:
        return None, None
    try:
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return None, None  # do not invent a time zone
        local = parsed.astimezone()
        month = ('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec').split()[local.month - 1]
        date = f'{month} {local.day}, {local.year}'
        if include_time:
            date += f' ° {local.hour % 12 or 12}:{local.minute:02d} {"AM" if local.hour < 12 else "PM"}'
        return date, local.isoformat(timespec='seconds')
    except (ValueError, TypeError, OverflowError):
        return None, None


MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ],
        1,
    )
}


def tweet_note_url(meta: dict[str, str]) -> str:
    for key in ("tweet_url","url","source_url"):
        value=meta.get(key)
        if isinstance(value,str) and value.strip(): return value.strip()
    return ""


def tweet_note_status_id(meta: dict[str, str]) -> str | None:
    m = re.match(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/]+/(?:web/)?status/(\d+)(?:[/?#]|$)", tweet_note_url(meta), re.I)
    return m.group(1) if m else None


def tweet_note_match_timestamp(
    meta: dict[str, str],
) -> tuple[str | None, str | None]:
    """
    Return (minute, date) keys used only for conservative duplicate lookup.

    The inline tweet plugin stores display dates such as:
      Aug 15, 2026 ° 10:52 PM
    Screenshot extraction stores validated ISO values. Both normalize to the
    same local wall-clock minute when the time is available.
    """
    iso = (meta.get("tweet_date_iso") or "").strip()

    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})"
        r"(?:[T ](\d{2}):(\d{2})(?::\d{2})?)?",
        iso,
    )
    if m:
        date = m.group(1)
        minute = (
            f"{date}T{m.group(2)}:{m.group(3)}"
            if m.group(2) is not None
            else None
        )
        return minute, date

    raw = (meta.get("tweet_date") or meta.get("date") or "").strip()
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
        r"(\d{1,2}),\s+(\d{4})"
        r"(?:\s*[°·\-]?\s*(\d{1,2}):(\d{2})\s*(AM|PM))?",
        raw,
        re.I,
    )
    if not m:
        return None, None

    mon = MONTHS[m.group(1).title()]
    day = int(m.group(2))
    year = int(m.group(3))
    date = f"{year:04d}-{mon:02d}-{day:02d}"

    if not m.group(4):
        return None, date

    hh = int(m.group(4))
    mm = int(m.group(5))
    ap = m.group(6).upper()

    if ap == "PM" and hh != 12:
        hh += 12
    if ap == "AM" and hh == 12:
        hh = 0

    return f"{date}T{hh:02d}:{mm:02d}", date


def live_match_evidence(payload: dict) -> dict:
    n = payload['normalized']
    focal_text=n.get('tweet_text') or ''
    capture=payload.get('capture') or {}
    if isinstance(capture,dict):
        for response in capture.get('responses') or []:
            raw=response.get('response') if isinstance(response,dict) else None
            if not isinstance(raw,dict): continue
            for node in (raw.get('tweet'),raw.get('status'),*(raw.get('thread') if isinstance(raw.get('thread'),list) else [])):
                if isinstance(node,dict) and str(node.get('id') or tweet_note_status_id({'tweet_url':node.get('url') or ''}))==str(payload['status_id']) and isinstance(node.get('text'),str) and node['text']:
                    focal_text=node['text']; break
    minute, date = tweet_note_match_timestamp({'tweet_date_iso': n.get('tweet_date_iso') or '', 'tweet_date': n.get('tweet_date') or ''})
    row = dict(status_id=str(payload['status_id']),
               author_key=normalize_twitter_author_key(n.get('author_screen_name')) or twitter_key_from_url(n.get('author_url')) or (twitter_key_from_url(payload['tweet_url']) if '/i/status/' not in payload['tweet_url'] else '') or '',
               timestamp_minute=minute, timestamp_date=date, text=focal_text)
    return row
