#!/usr/bin/env python3
"""
X (Twitter) -> Discord feed for a private Discord channel.

Reads handles from handles.txt, pulls each handle's recent posts from free
public RSS feeds (trying backups if one fails or looks stale), and posts new
tweets to a Discord webhook as https://fxtwitter.com/<handle>/status/<id>
links, which Discord shows as full embeds with images/video.

Uses only the Python 3 standard library. Runs on a schedule in GitHub Actions.

Environment variables:
  DISCORD_WEBHOOK_URL  Discord webhook for the target channel (GitHub secret).
  DRY_RUN=1            Print what would be posted; never contacts Discord.
  INCLUDE_RETWEETS     "true" to also post retweets (default "false").
  INCLUDE_REPLIES      "true" to also post replies (default "false").
  STATE_FILE           Override state file path (default state.json).
  HANDLES_FILE         Override handles file path (default handles.txt).
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLES_FILE = os.environ.get("HANDLES_FILE") or os.path.join(HERE, "handles.txt")
STATE_FILE = os.environ.get("STATE_FILE") or os.path.join(HERE, "state.json")

# Tried in this order for every handle.
SOURCES = [
    "https://fxtwitter.com/{handle}/feed.xml",
    "https://xitter.cf/{handle}/rss",
    "https://nitter.netbub.com/{handle}/rss",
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


def env_flag(name, default=False):
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


DRY_RUN = env_flag("DRY_RUN")
INCLUDE_RETWEETS = env_flag("INCLUDE_RETWEETS")
INCLUDE_REPLIES = env_flag("INCLUDE_REPLIES")


def log(msg):
    now = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{now} UTC] {msg}", flush=True)


def read_handles(path):
    handles = []
    seen = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            # Accept "@name" or a full profile URL too.
            line = line.rstrip("/").split("/")[-1].lstrip("@").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", line):
                log(f"  ! ignoring invalid handle line: {line!r}")
                continue
            if line.lower() not in seen:
                seen.add(line.lower())
                handles.append(line)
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


def parse_feed(xml_bytes, handle):
    """Return a list of dicts: id, kind ('post'|'retweet'|'reply'), pinned."""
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
        items.append({"id": tid, "kind": kind, "pinned": pinned, "title": title})
    return items


def fetch_handle(handle, last_id):
    """Try each source; return (source_url, items) or (None, [])."""
    for template in SOURCES:
        url = template.format(handle=handle)
        try:
            body = http_get(url)
            items = parse_feed(body, handle)
        except urllib.error.HTTPError as exc:
            log(f"  - {url}: HTTP {exc.code}, trying next source")
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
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
        return url, items
    return None, []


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
        if key.lower() == handle.lower():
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
        log(f"  ! @{handle}: every source failed; leaving state unchanged")
        return False

    all_ids = [i["id"] for i in items]
    feed_max = max(all_ids)

    if first_run:
        state[handle] = {"last_id": feed_max, "seen_ids": trim_seen(all_ids)}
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
        link = f"https://fxtwitter.com/{handle}/status/{it['id']}"
        if DRY_RUN:
            log(f"  [DRY RUN] would post: {link}   ({it['title'][:70]})")
            handled.add(it["id"])
            continue
        try:
            post_to_discord(webhook, link)
            log(f"  posted: {link}")
            handled.add(it["id"])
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
    log(f"Handles: {', '.join('@' + h for h in handles)} | retweets: {'on' if INCLUDE_RETWEETS else 'off'} | replies: {'on' if INCLUDE_REPLIES else 'off'}")

    state = load_state(STATE_FILE)
    before = json.dumps(state, sort_keys=True)
    failures = 0
    for handle in handles:
        try:
            if not process_handle(handle, state, webhook):
                failures += 1
        except Exception as exc:  # never let one handle break the others
            log(f"  ! @{handle}: unexpected error: {exc}")
            failures += 1

    # State for handles removed from handles.txt is kept on purpose, so
    # re-adding a handle later does not re-seed and miss tweets.

    if json.dumps(state, sort_keys=True) != before or not os.path.exists(STATE_FILE):
        save_state(STATE_FILE, state)
        log(f"Saved {os.path.basename(STATE_FILE)}")
    else:
        log("State unchanged")
    return 0 if failures < len(handles) else 1


if __name__ == "__main__":
    sys.exit(main())
