#!/usr/bin/env python3
"""
X (Twitter) -> Discord feed for a private Discord channel.

Reads handles from handles.txt, pulls each handle's recent posts from free
public RSS feeds (trying backups if one fails or looks stale), and posts new
tweets to a Discord webhook as https://fxtwitter.com/<handle>/status/<id>
links, which Discord shows as full embeds with images/video.

Cross-handle duplicate filter: if two different handles post about the same
thing (same link, or very similar text) within DEDUPE_WINDOW_HOURS, only the
first one is posted to Discord.

Uses only the Python 3 standard library. Runs on a schedule in GitHub Actions.

Environment variables:
  DISCORD_WEBHOOK_URL  Discord webhook for the target channel (GitHub secret).
  DRY_RUN=1            Print what would be posted; never contacts Discord.
  INCLUDE_RETWEETS     "true" to also post retweets (default "false").
  INCLUDE_REPLIES      "true" to also post replies (default "false").
  STATE_FILE           Override state file path (default state.json).
  HANDLES_FILE         Override handles file path (default handles.txt).
  DEDUPE_ENABLED       "false" to turn off cross-handle duplicate filtering
                       (default "true").
  DEDUPE_WINDOW_HOURS  How far back to look for duplicates (default 48).
"""

import difflib
import email.utils
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLES_FILE = os.environ.get("HANDLES_FILE") or os.path.join(HERE, "handles.txt")
STATE_FILE = os.environ.get("STATE_FILE") or os.path.join(HERE, "state.json")

# Tried in this order for every handle.
SOURCES = [
    "https://nitter.mizuki.st/{handle}/rss",
    "https://nitter.ip6arpa.uk/{handle}/rss",
    "https://fxtwitter.com/{handle}/feed.xml",
    "https://nitter.netbub.com/{handle}/rss",
    "https://xitter.cf/{handle}/rss",
    "https://xcopy.uk/{handle}/rss",
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
)
HTTP_TIMEOUT = 20
SEEN_LIMIT = 200
POST_DELAY = 1.5

STATUS_RE = re.compile(r"/status/(\d+)")
LINK_AUTHOR_RE = re.compile(r"https?://[^/]+/([^/?#]+)/status/\d+", re.I)
DC_CREATOR = "{http://purl.org/dc/elements/1.1/}creator"

# Cross-handle duplicate filter settings.
RECENT_KEY = "_recent_posts"  # key inside the state JSON holding recent posts
RECENT_LIMIT = 80
FEED_FAILURE_KEY = "_consecutive_feed_failures"  # per channel; each channel has its own state file
FEED_FAILURE_LIMIT = 8  # fail the workflow only after this many failed runs in a row
TEXT_RATIO_MIN = 0.72
TEXT_RATIO_MIN_CHARS = 25
TOKEN_OVERLAP_MIN = 0.55
TOKEN_SHARED_MIN = 4


def env_flag(name, default=False):
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def env_float(name, default):
    try:
        val = (os.environ.get(name) or "").strip()
        return float(val) if val else default
    except ValueError:
        return default


DRY_RUN = env_flag("DRY_RUN")
INCLUDE_RETWEETS = env_flag("INCLUDE_RETWEETS")
INCLUDE_REPLIES = env_flag("INCLUDE_REPLIES")
DEDUPE_ENABLED = env_flag("DEDUPE_ENABLED", True)
DEDUPE_WINDOW_HOURS = env_float("DEDUPE_WINDOW_HOURS", 48.0)


def log(msg):
    now = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{now} UTC] {msg}", flush=True)


# Per-handle filters parsed from the handles file, keyed by lowercase handle:
#   {"include": [...], "exclude": [...]}
HANDLE_FILTERS = {}


def read_handles(path):
    """Read handles, plus optional per-handle filters written after the handle:

        Wowhead | include: forever, wowforever | exclude: #midnight

    A line whose first non-space character is # is a comment. Elsewhere on a
    line, # is kept so hashtags can be used as filter terms.
    """
    handles = []
    seen = set()
    HANDLE_FILTERS.clear()
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            if raw.lstrip().startswith("#"):
                continue
            line = raw.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            # Accept "@name" or a full profile URL too.
            name = parts[0].rstrip("/").split("/")[-1].lstrip("@").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", name):
                log(f"  ! ignoring invalid handle line: {line!r}")
                continue
            flt = {"include": [], "exclude": []}
            for clause in parts[1:]:
                if not clause:
                    continue
                m = re.match(r"^(include|only|exclude)\s*[:=]\s*(.*)$", clause, re.I)
                if not m:
                    log(f"  ! @{name}: ignoring unknown filter clause {clause!r} (use 'include:' or 'exclude:')")
                    continue
                kind = "exclude" if m.group(1).lower() == "exclude" else "include"
                for term in m.group(2).split(","):
                    term = term.strip().strip('"').strip("'").strip().lower()
                    if term and term not in flt[kind]:
                        flt[kind].append(term)
            if name.lower() not in seen:
                seen.add(name.lower())
                handles.append(name)
                if flt["include"] or flt["exclude"]:
                    HANDLE_FILTERS[name.lower()] = flt
            elif flt["include"] or flt["exclude"]:
                HANDLE_FILTERS[name.lower()] = flt
    return handles


def load_state(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        log(f"! Could not read {path}: {exc}. Starting with empty state.")
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def http_get(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


def parse_pubdate(text):
    try:
        dt = email.utils.parsedate_to_datetime((text or "").strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def parse_feed(xml_bytes, handle):
    """Return a list of dicts: id, kind ('post'|'retweet'|'reply'), pinned,
    title, description, ts (unix seconds or None)."""
    root = ET.fromstring(xml_bytes)
    items = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        title = (item.findtext("title") or "").strip()
        creator = (item.findtext(DC_CREATOR) or "").strip().lstrip("@")

        m = STATUS_RE.search(link) or STATUS_RE.search(guid)
        if not m:
            continue
        tid = int(m.group(1))

        # Author in the status URL, e.g. https://x.com/<author>/status/<id>.
        am = LINK_AUTHOR_RE.search(link) or LINK_AUTHOR_RE.search(guid)
        author = am.group(1) if am else ""

        pinned = title.startswith("Pinned:")
        if pinned:
            title = title[len("Pinned:"):].strip()

        # Retweets: Nitter-style feeds title them "RT by @handle: ..." and set
        # dc:creator to the original author; FixTweet links to the original
        # author's status URL (x.com/<other>/status/<id>) with no prefix.
        is_rt = (
            title.startswith("RT by ")
            or (creator and creator.lower() != handle.lower())
            or (author and author.lower() not in (handle.lower(), "i"))
        )
        # Replies: Nitter-style feeds title them "R to @someone: ...".
        # FixTweet does not mark replies, so replies can slip through when
        # FixTweet is the source that answered.
        is_reply = title.startswith("R to ")

        kind = "retweet" if is_rt else "reply" if is_reply else "post"
        items.append({
            "id": tid,
            "kind": kind,
            "pinned": pinned,
            "title": title,
            "description": item.findtext("description") or "",
            "ts": parse_pubdate(item.findtext("pubDate")),
        })
    return items


# Per-run memory: try the source that last worked first, and leave a source
# alone while it is rate limiting us.
_preferred_source = None
_source_cooldown = {}
FETCH_FAILED = set()
FEED_RETRY_WAITS = (65, 120)


def _retry_after_seconds(exc, default=60):
    value = exc.headers.get("Retry-After") if exc.headers else None
    if value:
        try:
            return max(1.0, float(value))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(value)
                return max(1.0, dt.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                pass
    return float(default)


def fetch_handle(handle, last_id):
    """Try each source; return (source_url, items) or (None, [])."""
    global _preferred_source
    order = list(SOURCES)
    if _preferred_source in order:
        order.remove(_preferred_source)
        order.insert(0, _preferred_source)
    for template in order:
        url = template.format(handle=handle)
        remaining = _source_cooldown.get(template, 0) - time.time()
        if remaining > 0:
            log(f"  - {url}: skipped, rate limited for another {int(remaining) + 1}s")
            continue
        try:
            body = http_get(url)
            items = parse_feed(body, handle)
        except urllib.error.HTTPError as exc:
            log(f"  - {url}: HTTP {exc.code}, trying next source")
            if exc.code == 429:
                _source_cooldown[template] = time.time() + _retry_after_seconds(exc)
            if _preferred_source == template:
                _preferred_source = None
            continue
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            log(f"  - {url}: {exc}, trying next source")
            continue
        except ET.ParseError:
            log(f"  - {url}: not valid RSS (blocked or error page), trying next source")
            continue

        if not items:
            log(f"  - {url}: 0 tweets, trying next source")
            continue
        max_id = max(i["id"] for i in items)
        if last_id is not None and max_id < last_id:
            log(f"  - {url}: stale feed (newest id {max_id} < last seen {last_id}), trying next source")
            continue
        log(f"  + {url}: {len(items)} tweets, newest id {max_id}")
        _preferred_source = template
        return url, items
    return None, []


# ---------------------------------------------------------------------------
# Cross-handle duplicate filtering
# ---------------------------------------------------------------------------

TWITTER_EPOCH_MS = 1288834974657

MONTHS = {
    "jan": "january", "feb": "february", "mar": "march", "apr": "april",
    "jun": "june", "jul": "july", "aug": "august", "sep": "september",
    "sept": "september", "oct": "october", "nov": "november", "dec": "december",
}
STOPWORDS = {
    "the", "a", "an", "is", "are", "to", "for", "of", "in", "on", "and", "or",
    "with", "this", "that", "it", "by", "at", "from", "as", "be", "will",
    "out", "new", "now", "all", "more", "here", "your", "our",
}
# Words ending in "s" that are not plurals; never strip their "s".
NO_SINGULAR = {
    "news", "bonus", "series", "chaos", "status", "versus", "plus", "always",
    "perhaps", "across", "less", "boss", "class", "pass", "glass", "process",
    "access", "success", "progress", "unless", "species", "atlas", "canvas",
    "lens", "its", "was", "has", "does", "yes", "this", "thus", "us", "is",
    "as", "gas", "mars", "christmas",
}
# Suffixes (besides "s") that light stemming removes, e.g. deactivated -> deactivat.
EXTRA_SUFFIXES = ("ing", "ed")

X_HOSTS = {
    "x.com", "twitter.com", "mobile.twitter.com", "fxtwitter.com",
    "fixupx.com", "vxtwitter.com", "xitter.cf", "nitter.net",
}
YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "youtu.be", "youtube-nocookie.com"}
MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com", "abs.twimg.com"}
TRACKING_PARAMS = {"s", "t", "si", "feature", "ref", "ref_src", "ref_url", "fbclid", "gclid", "igshid"}

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
ANCHOR_RE = re.compile(r"""<a\s[^>]*href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
PREFIX_RE = re.compile(r"^(?:RT by @[A-Za-z0-9_]+:|R to @[A-Za-z0-9_]+:)\s*")


def tweet_time(tid, fallback=None):
    """Posting time (unix seconds) encoded in a tweet id."""
    try:
        return ((int(tid) >> 22) + TWITTER_EPOCH_MS) / 1000.0
    except (TypeError, ValueError):
        return fallback


def html_to_text(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment or "", flags=re.I)
    return html.unescape(TAG_RE.sub(" ", fragment))


def item_text(item):
    """Best available text of a tweet: the description body (full text, no
    truncation) or the title."""
    desc = item.get("description") or ""
    # Drop embedded media / quoted-tweet anchors; keep normal links' text.
    def drop_media(m):
        label = html_to_text(m.group(2)).strip().lower()
        return " " if label in ("video", "image", "gif", "") and "/status/" in m.group(1) else m.group(0)
    desc = ANCHOR_RE.sub(drop_media, desc)
    # Quoted tweets are rendered after a <hr>; ignore the quoted content.
    desc = re.split(r"<hr\s*/?>", desc, flags=re.I)[0]
    text = html_to_text(desc)
    text = PREFIX_RE.sub("", text.strip())
    title = PREFIX_RE.sub("", (item.get("title") or "").strip())
    if len(text.strip()) < len(title.rstrip("\u2026").strip()):
        text = title
    return text.strip() or title


def canonical_url(url):
    """Normalize a URL for comparison, or return None if it should be ignored."""
    url = html.unescape(url).strip().rstrip(").,;:!?'\"")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host or host in MEDIA_HOSTS:
        return None
    path = parts.path or ""

    if host in YOUTUBE_HOSTS:
        vid = None
        if host == "youtu.be":
            vid = path.strip("/").split("/")[0]
        else:
            q = urllib.parse.parse_qs(parts.query)
            if q.get("v"):
                vid = q["v"][0]
            else:
                m = re.match(r"/(?:shorts|embed|live|v)/([^/?#]+)", path)
                if m:
                    vid = m.group(1)
        if vid:
            return f"yt:{vid}"

    m = re.match(r"^/(?:i/web/)?([^/]+)/status(?:es)?/(\d+)", path)
    if m and (host in X_HOSTS or host.endswith(".xitter.cf")):
        return f"tweet:{m.group(2)}"
    if host in X_HOSTS and (path.strip("/") == "" or "/status/" not in path):
        return None  # profile links etc.

    query = [
        (k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    norm = host + path.rstrip("/")
    if query:
        norm += "?" + urllib.parse.urlencode(sorted(query))
    return norm


def extract_urls(item):
    """Canonical URLs found in a tweet (links and quoted tweets)."""
    own_id = str(item.get("id"))
    desc = item.get("description") or ""
    found = HREF_RE.findall(desc)
    found += URL_RE.findall(html_to_text(desc))
    found += URL_RE.findall(item.get("title") or "")
    urls = set()
    for u in found:
        c = canonical_url(u)
        if not c or c == f"tweet:{own_id}":
            continue  # the tweet's own permalink / media link
        urls.add(c)
    return sorted(urls)


def normalize_tokens(text):
    """Lowercase word list with months expanded, ordinals and light suffixes
    normalized; URLs, @mentions, HTML and punctuation removed."""
    text = html_to_text(text)
    text = URL_RE.sub(" ", text)
    text = re.sub(r"@\w+", " ", text)
    text = text.lower().replace("\u2019", "'")
    text = re.sub(r"\b(\d+)(st|nd|rd|th)\b", r"\1", text)
    text = re.sub(r"[^\w\s]|_", " ", text)
    out = []
    for w in text.split():
        w = MONTHS.get(w, w)
        if w.isalpha() and w not in NO_SINGULAR:
            if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
                w = w[:-1]
            else:
                for suf in EXTRA_SUFFIXES:
                    if w.endswith(suf) and len(w) - len(suf) >= 4:
                        w = w[: -len(suf)]
                        break
        out.append(w)
    return out


def meaningful_tokens(tokens):
    return sorted({t for t in tokens if t not in STOPWORDS and (len(t) >= 2 or t.isdigit())})


def make_signature(handle, item):
    tokens = normalize_tokens(item_text(item))
    ts = tweet_time(item["id"], item.get("ts")) or time.time()
    return {
        "ts": int(ts),
        "handle": handle,
        "tweet_id": int(item["id"]),
        "urls": extract_urls(item),
        "tokens": meaningful_tokens(tokens),
        "norm_text": " ".join(tokens),
    }


def compare_signatures(cand, prev):
    """Return a reason string if cand duplicates prev, else None."""
    shared = set(cand["urls"]) & set(prev.get("urls") or [])
    if shared:
        return "shared link " + ", ".join(sorted(shared))
    a, b = cand["norm_text"], prev.get("norm_text") or ""
    if len(a) >= TEXT_RATIO_MIN_CHARS and len(b) >= TEXT_RATIO_MIN_CHARS:
        ratio = difflib.SequenceMatcher(None, a, b).ratio()
        if ratio >= TEXT_RATIO_MIN:
            return f"text similarity {ratio:.2f}"
    ta, tb = set(cand["tokens"]), set(prev.get("tokens") or [])
    if ta and tb:
        common = ta & tb
        overlap = len(common) / min(len(ta), len(tb))
        if overlap >= TOKEN_OVERLAP_MIN and len(common) >= TOKEN_SHARED_MIN:
            return (f"token overlap {overlap:.2f}, {len(common)} shared words: "
                    + ", ".join(sorted(common)))
    return None


def get_recent(state):
    recent = state.get(RECENT_KEY)
    if not isinstance(recent, list):
        recent = []
        state[RECENT_KEY] = recent
    return recent


def prune_recent(state, now=None):
    now = now or time.time()
    cutoff = now - DEDUPE_WINDOW_HOURS * 3600
    recent = [e for e in get_recent(state)
              if isinstance(e, dict) and float(e.get("ts", 0)) >= cutoff]
    recent.sort(key=lambda e: (float(e.get("ts", 0)), int(e.get("tweet_id", 0))))
    state[RECENT_KEY] = recent[-RECENT_LIMIT:]
    return state[RECENT_KEY]


def remember_post(state, handle, item):
    """Add a post to the rolling recent-posts list (no duplicates)."""
    if not DEDUPE_ENABLED:
        return
    recent = get_recent(state)
    tid = int(item["id"])
    if any(int(e.get("tweet_id", 0)) == tid for e in recent if isinstance(e, dict)):
        return
    recent.append(make_signature(handle, item))


def find_cross_duplicate(state, handle, item, now=None):
    """Return (original_entry, reason) if item duplicates a recent post from a
    DIFFERENT handle, else None."""
    if not DEDUPE_ENABLED:
        return None
    now = now or time.time()
    cand = make_signature(handle, item)
    cutoff = now - DEDUPE_WINDOW_HOURS * 3600
    for prev in get_recent(state):
        if not isinstance(prev, dict):
            continue
        if str(prev.get("handle", "")).lower() == handle.lower():
            continue  # same handle: handled by seen_ids / last_id
        if float(prev.get("ts", 0)) < cutoff:
            continue
        if abs(float(prev.get("ts", 0)) - cand["ts"]) > DEDUPE_WINDOW_HOURS * 3600:
            continue
        reason = compare_signatures(cand, prev)
        if reason:
            return prev, reason
    return None


def is_postable(item):
    if item["kind"] == "retweet" and not INCLUDE_RETWEETS:
        return False
    if item["kind"] == "reply" and not INCLUDE_REPLIES:
        return False
    return True


# ---------------------------------------------------------------------------
# Per-handle keyword / URL filtering (e.g. only WoW Forever posts)
# ---------------------------------------------------------------------------

SHORTLINK_HOSTS = {"t.co", "bit.ly", "tinyurl.com", "ow.ly", "buff.ly"}
_shortlink_cache = {}


def get_filter(handle):
    return HANDLE_FILTERS.get(handle.lower())


def resolve_shortlink(url):
    """Follow a short link (t.co etc.) to its destination; None on failure."""
    if url in _shortlink_cache:
        return _shortlink_cache[url]
    dest = None
    try:
        # Plain UA: t.co only redirects browser-like requests for simple agents.
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            dest = resp.geturl()
    except urllib.error.HTTPError as exc:
        dest = exc.geturl() if hasattr(exc, "geturl") else None
        if dest == url:
            dest = None
    except Exception:
        dest = None
    if dest == url:
        dest = None
    _shortlink_cache[url] = dest
    return dest


def filter_text(item, resolve_links=True):
    """Combined, lowercased text used for filter matching: title + description
    text + every link in the item (short links expanded to their destination)."""
    desc = item.get("description") or ""
    parts = [item.get("title") or "", html_to_text(desc)]
    links = HREF_RE.findall(desc)
    links += URL_RE.findall(html_to_text(desc))
    links += URL_RE.findall(item.get("title") or "")
    for link in links:
        link = html.unescape(link)
        parts.append(link)
        host = ""
        try:
            host = (urllib.parse.urlsplit(link).hostname or "").lower()
        except ValueError:
            pass
        # Feeds rewrite t.co links as https://<feed-host>/t.co/<code>.
        m = re.search(r"(?:^|/)(t\.co/\w+)", link)
        if resolve_links and (host in SHORTLINK_HOSTS or m):
            short = "https://" + m.group(1) if m else link
            dest = resolve_shortlink(short)
            if dest:
                parts.append(dest)
    return html.unescape(" ".join(parts)).lower()


def _term_in(term, text):
    if term.startswith("#"):
        return re.search(re.escape(term) + r"(?!\w)", text) is not None
    return term in text


def check_filter(handle, item):
    """Return None if the post passes the handle's filter, else a reason."""
    flt = get_filter(handle)
    if not flt:
        return None
    text = filter_text(item)
    if flt["include"] and not any(_term_in(t, text) for t in flt["include"]):
        return "no include match"
    for t in flt["exclude"]:
        if _term_in(t, text):
            return f"matched exclude '{t}'"
    return None


def passes_filter(handle, item):
    return check_filter(handle, item) is None


class DiscordError(Exception):
    pass


def post_to_discord(webhook, content):
    payload = json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode("utf-8")
    sep = "&" if "?" in webhook else "?"
    url = webhook + sep + "wait=true"
    for attempt in range(6):
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "wow-x-to-discord (GitHub Actions)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry = exc.headers.get("Retry-After")
                try:
                    wait = float(retry) if retry else None
                except ValueError:
                    wait = None
                if wait is None:
                    try:
                        wait = float(json.loads(exc.read().decode("utf-8")).get("retry_after", 2))
                    except Exception:
                        wait = 2.0
                # Discord sometimes reports retry_after in ms; keep it sane.
                wait = min(max(wait, 0.5), 60.0)
                log(f"    Discord rate limit, waiting {wait:.1f}s")
                time.sleep(wait + 0.25)
                continue
            if 500 <= exc.code < 600 and attempt < 5:
                time.sleep(2 * (attempt + 1))
                continue
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise DiscordError(f"Discord returned HTTP {exc.code} {body}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < 2:
                time.sleep(3)
                continue
            raise DiscordError(f"Could not reach Discord: {exc}")
    raise DiscordError("Discord kept rate limiting; giving up for this run")


def find_state_key(state, handle):
    for key in state:
        if key.startswith("_"):
            continue  # reserved keys such as "_recent_posts"
        entry = state[key]
        if key.lower() == handle.lower() and isinstance(entry, dict):
            return key
    return None


def trim_seen(ids):
    return sorted(set(ids))[-SEEN_LIMIT:]


def process_handle(handle, state, webhook):
    key = find_state_key(state, handle)
    first_run = key is None
    entry = {} if first_run else state[key]
    last_id = None if first_run else int(entry.get("last_id", 0))
    seen = set() if first_run else {int(x) for x in entry.get("seen_ids", [])}

    log(f"@{handle}: {'first run (will seed without posting)' if first_run else f'last_id={last_id}'}")
    source, items = fetch_handle(handle, last_id)
    if not source:
        log(f"  warning: @{handle}: every source failed; leaving state unchanged")
        FETCH_FAILED.add(handle)
        return False

    all_ids = [i["id"] for i in items]
    feed_max = max(all_ids)

    # Remember posts this handle already made (within the window) so that a
    # post another handle makes about the same thing later is recognized as a
    # duplicate, even if this handle's post went out before this run.
    now = time.time()
    filtered_ids = set()
    if get_filter(handle):
        filtered_ids = {it["id"] for it in items if not passes_filter(handle, it)}
        # Drop posts this handle made that the filter rejects (e.g. recorded
        # before the filter was added) so they can't hide another handle's post.
        if filtered_ids and isinstance(state.get(RECENT_KEY), list):
            before_n = len(state[RECENT_KEY])
            state[RECENT_KEY] = [
                e for e in state[RECENT_KEY]
                if not (isinstance(e, dict)
                        and str(e.get("handle", "")).lower() == handle.lower()
                        and int(e.get("tweet_id", 0)) in filtered_ids)
            ]
            dropped = before_n - len(state[RECENT_KEY])
            if dropped:
                log(f"  removed {dropped} filtered-out @{handle} post(s) from recent posts")
    for it in items:
        ts = tweet_time(it["id"], it.get("ts")) or now
        if (is_postable(it) and now - ts <= DEDUPE_WINDOW_HOURS * 3600
                and it["id"] not in filtered_ids):
            remember_post(state, key or handle, it)

    if first_run:
        state[handle] = {"last_id": feed_max, "seen_ids": trim_seen(all_ids)}
        # Remember what this handle already posted so that another handle
        # posting about the same thing later is caught as a duplicate.
        log(f"  seeded @{handle}: last_id={feed_max}, {len(set(all_ids))} ids remembered, nothing posted")
        return True

    # New = newer than last_id and never seen (pinned tweets are old, so they
    # fail the id > last_id test; seen_ids also blocks anything re-listed).
    candidates = {}
    for it in items:
        if it["id"] > last_id and it["id"] not in seen and it["id"] not in candidates:
            candidates[it["id"]] = it
    new_items = [candidates[k] for k in sorted(candidates)]

    to_post = []
    for it in new_items:
        if it["kind"] == "retweet" and not INCLUDE_RETWEETS:
            log(f"  skip retweet {it['id']}: {it['title'][:70]}")
        elif it["kind"] == "reply" and not INCLUDE_REPLIES:
            log(f"  skip reply {it['id']}: {it['title'][:70]}")
        else:
            to_post.append(it)

    # Walk new items oldest first. Skipped retweets/replies count as handled.
    handled = set()
    ok = True
    for idx, it in enumerate(new_items):
        if it not in to_post:
            handled.add(it["id"])
            continue
        reason = check_filter(handle, it)
        if reason:
            log(f"  Skipped @{handle} {it['id']}: filtered out ({reason})   ({it['title'][:60]})")
            handled.add(it["id"])
            continue
        dup = find_cross_duplicate(state, handle, it)
        if dup:
            prev, reason = dup
            log(f"  Skipped @{handle} {it['id']}: duplicate of @{prev.get('handle')} "
                f"{prev.get('tweet_id')} ({reason})")
            handled.add(it["id"])
            continue
        link = f"https://fxtwitter.com/{handle}/status/{it['id']}"
        if DRY_RUN:
            log(f"  [DRY RUN] would post: {link}   ({it['title'][:70]})")
            handled.add(it["id"])
            remember_post(state, handle, it)
            continue
        try:
            post_to_discord(webhook, link)
            log(f"  posted: {link}")
            handled.add(it["id"])
            remember_post(state, handle, it)
        except DiscordError as exc:
            log(f"  ! failed to post {link}: {exc}")
            ok = False
            break  # keep order; this tweet and later ones retry next run
        if any(x in to_post for x in new_items[idx + 1:]):
            time.sleep(POST_DELAY)

    if not ok:
        # Advance only up to the last handled tweet before the failure, and
        # remember every handled id, so nothing unposted is lost.
        if not handled:
            return False
        first_unposted = min(i["id"] for i in new_items if i["id"] not in handled)
        safe = [i for i in handled if i < first_unposted]
        seen |= handled
        state[key] = {"last_id": max([last_id] + safe), "seen_ids": trim_seen(seen)}
        return False

    seen |= set(all_ids) | {i["id"] for i in new_items}
    state[key] = {"last_id": max(last_id, feed_max), "seen_ids": trim_seen(seen)}
    if not new_items:
        log("  no new tweets")
    return True


def main():
    webhook = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    if DRY_RUN:
        log("DRY RUN enabled: nothing will be posted to Discord.")
    elif not webhook.startswith("https://"):
        log("! DISCORD_WEBHOOK_URL is not set. Add it as a GitHub Actions secret, or use DRY_RUN=1.")
        return 1

    try:
        handles = read_handles(HANDLES_FILE)
    except OSError as exc:
        log(f"! Could not read handles file: {exc}")
        return 1
    if not handles:
        log("! No handles found in handles.txt")
        return 1
    log("Handles: " + ", ".join(
        "@" + h + (f" [include: {', '.join(HANDLE_FILTERS[h.lower()]['include']) or '-'}"
                   f" | exclude: {', '.join(HANDLE_FILTERS[h.lower()]['exclude']) or '-'}]"
                   if h.lower() in HANDLE_FILTERS else "")
        for h in handles) + f" | retweets: {'on' if INCLUDE_RETWEETS else 'off'} | replies: {'on' if INCLUDE_REPLIES else 'off'}"
        + (f" | cross-handle dedupe: on ({DEDUPE_WINDOW_HOURS:g}h)" if DEDUPE_ENABLED else " | cross-handle dedupe: off"))

    state = load_state(STATE_FILE)
    before = json.dumps(state, sort_keys=True)
    failures = 0
    pending = list(handles)
    for attempt in range(len(FEED_RETRY_WAITS) + 1):
        if attempt:
            wait = FEED_RETRY_WAITS[attempt - 1]
            # Respect the mirrors' Retry-After, but stay within the job timeout.
            cooldown = max([0] + [t - time.time() for t in _source_cooldown.values()])
            wait = max(wait, min(cooldown, 120))
            log(f"Waiting {int(wait)}s before retrying {', '.join('@' + h for h in pending)} "
                f"(retry {attempt}/{len(FEED_RETRY_WAITS)})")
            time.sleep(wait)
        retry = []
        for handle in pending:
            FETCH_FAILED.discard(handle)
            try:
                if not process_handle(handle, state, webhook):
                    if handle in FETCH_FAILED:
                        retry.append(handle)
                    else:
                        failures += 1
            except Exception as exc:  # never let one handle break the others
                log(f"  ! @{handle}: unexpected error: {exc}")
                failures += 1
        pending = retry
        if not pending:
            break
    feed_failures = 0
    if pending:
        previous = state.get(FEED_FAILURE_KEY, 0)
        if not isinstance(previous, int) or isinstance(previous, bool) or previous < 0:
            previous = 0
        feed_failures = previous + 1
        state[FEED_FAILURE_KEY] = feed_failures
        message = (f"Could not fetch {', '.join('@' + h for h in pending)} after retries; "
                   "their state is unchanged and the next scheduled run will try again. "
                   f"Consecutive failed runs for this channel: {feed_failures} "
                   f"(workflow fails at {FEED_FAILURE_LIMIT}).")
        level = "error" if feed_failures >= FEED_FAILURE_LIMIT else "warning"
        log(f"{level}: {message}")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::{level}::{message}", flush=True)
    else:
        state.pop(FEED_FAILURE_KEY, None)

    # State for handles removed from handles.txt is kept on purpose, so
    # re-adding a handle later does not re-seed and miss tweets.

    if DEDUPE_ENABLED or RECENT_KEY in state:
        prune_recent(state)

    if json.dumps(state, sort_keys=True) != before or not os.path.exists(STATE_FILE):
        save_state(STATE_FILE, state)
        log(f"Saved {os.path.basename(STATE_FILE)}")
    else:
        log("State unchanged")
    if feed_failures >= FEED_FAILURE_LIMIT:
        return 1
    # Discord delivery errors and unexpected errors keep their previous behavior.
    if failures >= len(handles):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
