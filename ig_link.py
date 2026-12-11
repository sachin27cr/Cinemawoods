"""
Instagram LINK shortcut. Send the bot one message with the post type and an Instagram link:

    update https://www.instagram.com/p/DXXXXXXXXXX/
    meme   https://www.instagram.com/p/DXXXXXXXXXX/          (meme forest <link> picks a style)
    post   https://www.instagram.com/reel/DXXXXXXXXXX/       (post+photo <link> adds the original photos as swipe slides)

The bot reads the post's caption and picture(s) through the Instagram Graph API (the same "business discovery" feature
ig_watch.py uses, so no new secret is needed), writes the card text exactly as it would from a screenshot, builds the
card around the post's own picture and sends the finished draft for your Approve.

Limits (Instagram's rules, not the bot's):
  * the page that made the post must be an Instagram BUSINESS or CREATOR account (most actors, producers, studios and
    media pages are; personal accounts are not readable);
  * the post must be among the page's latest 50 posts;
  * a link carries no page name, so the bot looks the post up on the pages in watchlist.txt. For any other page add its
    handle after the link:   update <link> @pagename
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import config
import ig_watch

LINK_RE = re.compile(r"https?://(?:www\.)?instagram\.com/(?:([A-Za-z0-9._]+)/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", re.I)
KIND_RE = re.compile(r"(?is)\b(meme|post|update)\b")
STYLES = ("classic", "brand", "royal", "studio", "logo", "forest", "warm", "logoexact")
NOT_USER = {"p", "reel", "reels", "tv", "stories", "explore", "share"}
SCAN_LIMIT = 50          # latest posts read per page when looking for the post
MAX_PAGES_TRIED = 40     # watchlist pages tried before giving up


def parse(text: str):
    """(kind, style, shortcode, url_user, hint_handles) when the message is  <meme|post|update> <instagram link>, else None."""
    text = text or ""
    m = LINK_RE.search(text)
    if not m:
        return None
    rest = re.sub(r"https?://(?:www\.)?instagram\.com/\S+", " ", text, count=1)
    rest = re.sub(r"https?://\S+", " ", rest)
    handles = [h.rstrip(".") for h in re.findall(r"(?<![\w.])@([A-Za-z0-9._]{2,30})", rest)]
    words = re.sub(r"(?<![\w.])@[A-Za-z0-9._]{2,30}", " ", rest)
    kinds = KIND_RE.findall(words)
    leftover = KIND_RE.sub(" ", words)
    style = next((s for s in STYLES if re.search(rf"(?i)\b{s}\b", leftover)), "")
    leftover = re.sub(rf"(?i)\b(?:{'|'.join(STYLES)})\b|photo", " ", leftover)
    leftover = re.sub(r"[\W_]+", " ", leftover)
    if not kinds or leftover.strip():
        return None         # a tip that merely contains a link and other words is not this shortcut
    user = (m.group(1) or "").lower()
    return kinds[0].lower(), style, m.group(2), ("" if user in NOT_USER else user), handles


def _discover(handle: str, with_children: bool = True) -> dict:
    media = "caption,timestamp,permalink,media_type,media_url,thumbnail_url"
    if with_children:
        media += ",children{media_url,media_type}"
    fields = f"business_discovery.username({handle}){{username,media.limit({SCAN_LIMIT}){{{media}}}}}"
    url = (f"https://graph.facebook.com/{config.GRAPH_API_VERSION}/{config.IG_BUSINESS_ACCOUNT_ID}?"
           + urllib.parse.urlencode({"fields": fields, "access_token": config.FB_PAGE_ACCESS_TOKEN}))
    with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _find(handle: str, shortcode: str):
    """The media dict for the post on this page, None when it is not among the latest posts. Raises on API errors."""
    try:
        data = _discover(handle)
    except urllib.error.HTTPError:
        data = _discover(handle, with_children=False)   # some accounts reject the carousel field
    bd = data.get("business_discovery") or {}
    for m in (bd.get("media") or {}).get("data", []):
        if f"/{shortcode}" in (m.get("permalink") or ""):
            m = dict(m)
            m["username"] = bd.get("username") or handle
            return m
    return None


def _images(m: dict) -> list:
    kids = [c for c in ((m.get("children") or {}).get("data") or []) if c.get("media_url")]
    pics = [c["media_url"] for c in kids if c.get("media_type") != "VIDEO"]
    if pics:
        return pics
    if m.get("media_type") == "VIDEO":
        return [m["thumbnail_url"]] if m.get("thumbnail_url") else []
    return [m["media_url"]] if m.get("media_url") else []


def fetch(shortcode: str, url_user: str = "", hints=None):
    """({'username','caption','images','video'}, note). The dict is None when the post could not be read; note says why."""
    if not (config.FB_PAGE_ACCESS_TOKEN and config.IG_BUSINESS_ACCOUNT_ID):
        return None, "The bot has no Instagram access configured (FB_PAGE_ACCESS_TOKEN / IG_BUSINESS_ACCOUNT_ID)."
    order = []
    for h in [url_user] + list(hints or []) + [h for h, _ in ig_watch.load_watchlist()]:
        h = (h or "").lstrip("@").lower()
        if h and h not in order:
            order.append(h)
    explicit = bool(url_user or hints)
    errors, tried = [], 0
    for h in order[:MAX_PAGES_TRIED]:
        tried += 1
        try:
            m = _find(h, shortcode)
        except Exception as e:
            errors.append(f"@{h}: {ig_watch._error_text(e)}")
            continue
        if m:
            imgs = _images(m)
            return {"username": m["username"], "caption": (m.get("caption") or "").strip(), "images": imgs,
                    "video": m.get("media_type") == "VIDEO", "permalink": m.get("permalink", "")}, ""
    if explicit and errors and tried <= len((hints or [])) + 1:
        return None, ("I could not read that page (" + errors[0] + "). It must be an Instagram business or creator account.")
    return None, ("I could not find that post on the " + str(tried) + " pages I can read. Send it again with the page's handle "
                  "after the link, for example:  update <link> @pagename  (the page must be a business or creator account, "
                  "and the post one of its latest 50).")


def story_text(info: dict) -> str:
    """What the writer sees: the page, the caption with its @handles and #tags (handles are reused for cast and crew)."""
    return (f"Instagram post by @{info['username']}. Use this page as the poster credit (Poster: @{info['username']}) and "
            f"keep the @handles written below for the people they name.\n\n{info['caption']}")
