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
    """(kind, style, shortcode, url_user, hint_handles, brief) when the message is  <meme|post|update> <instagram link>
    [brief], else None. Anything typed after the link (after |, : or a new line, or after  brief: ) is the brief; it only
    counts when the message STARTS with the type word, so an ordinary tip that happens to hold a link is left alone."""
    import brief as _brief
    text = text or ""
    m = LINK_RE.search(text)
    if not m:
        return None
    rest = re.sub(r"https?://(?:www\.)?instagram\.com/\S+", " ", text, count=1)
    rest = re.sub(r"https?://\S+", " ", rest)
    rest, marked = _brief.split(rest)
    kinds = KIND_RE.findall(rest)
    if not kinds:
        return None
    starts = bool(re.match(r"(?is)^\W*(?:meme|post|update)\b", text))
    # page handles: only the ones that come right after the type word / link, before any brief words
    words = re.sub(r"(?<![\w.])@[A-Za-z0-9._]{2,30}", " ", rest)
    handles = [h.rstrip(".") for h in re.findall(r"(?<![\w.])@([A-Za-z0-9._]{2,30})", rest)]
    free = KIND_RE.sub(" ", words, count=1)
    style = next((st for st in STYLES if re.search(rf"(?i)\b{st}\b", free)), "")
    free = re.sub(rf"(?i)^\W*(?:{'|'.join(STYLES)})\b", " ", free.strip(), count=1) if style else free
    free = re.sub(r"(?i)^\W*\+?\s*photo\b", " ", free.strip(), count=1)
    free = re.sub(r"^[\s|:\-\u2013\u2014+]+", "", free.strip()).strip()
    free = " ".join(free.split())
    brief_txt = marked or free
    if brief_txt and not starts:
        return None
    user = (m.group(1) or "").lower()
    return kinds[0].lower(), style, m.group(2), ("" if user in NOT_USER else user), handles, brief_txt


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
    except urllib.error.HTTPError as e:
        if _permission_error(e):
            raise
        data = _discover(handle, with_children=False)   # some accounts reject the carousel field
    bd = data.get("business_discovery") or {}
    for m in (bd.get("media") or {}).get("data", []):
        if f"/{shortcode}" in (m.get("permalink") or ""):
            m = dict(m)
            m["username"] = bd.get("username") or handle
            return m
    return None


def _permission_error(e: Exception) -> bool:
    """Instagram error 10 / 200: the app has no 'Advanced Access' (App Review) for reading OTHER pages."""
    t = ig_watch._error_text(e)
    return t.startswith(("10:", "200:", "190:")) or "Advanced Access" in t or "permission" in t.lower()


def _images(m: dict) -> list:
    kids = [c for c in ((m.get("children") or {}).get("data") or []) if c.get("media_url")]
    pics = [c["media_url"] for c in kids if c.get("media_type") != "VIDEO"]
    if pics:
        return pics
    if m.get("media_type") == "VIDEO":
        return [m["thumbnail_url"]] if m.get("thumbnail_url") else []
    return [m["media_url"]] if m.get("media_url") else []


# ---- way 1: the public EMBED page of the post (what websites use to show an Instagram post; needs no login or token)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _unjson(x: str) -> str:
    try:
        return json.loads('"' + x + '"')
    except Exception:
        return x.replace("\\/", "/").replace("\\u0026", "&")


def parse_embed(page: str) -> dict:
    """{'username','caption','images','video'} from the embed page's HTML / embedded JSON ({} when there is nothing)."""
    import html as _html
    imgs = []
    for u in re.findall(r'"display_url"\s*:\s*"([^"]+)"', page):
        u = _unjson(u)
        if u not in imgs:
            imgs.append(u)
    if not imgs:
        for u in re.findall(r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"', page):
            imgs.append(_html.unescape(u))
    caption = ""
    m = re.search(r'"edge_media_to_caption"\s*:\s*\{\s*"edges"\s*:\s*\[\s*\{\s*"node"\s*:\s*\{\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"', page)
    if m:
        caption = _unjson(m.group(1))
    if not caption:
        m = re.search(r'<div class="Caption">(.*?)<div class="CaptionComments"', page, re.S) or \
            re.search(r'<div class="Caption">(.*?)</div>\s*</div>', page, re.S)
        if m:
            c = re.sub(r'<a class="CaptionUsername".*?</a>', "", m.group(1), flags=re.S)
            c = re.sub(r"<br\s*/?>", "\n", c)
            caption = _html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
    user = ""
    m = re.search(r'class="CaptionUsername"[^>]*>([^<]+)<', page) or re.search(r'"owner"\s*:\s*\{[^{}]*?"username"\s*:\s*"([^"]+)"', page) \
        or re.search(r'class="UsernameText"[^>]*>([^<]+)<', page)
    if m:
        user = _html.unescape(m.group(1)).strip().lstrip("@")
    if not imgs and not caption:
        return {}
    return {"username": user, "caption": caption.strip(), "images": imgs, "video": bool(re.search(r'"is_video"\s*:\s*true', page))}


def _embed(code: str):
    """(info or None, reason)."""
    url = f"https://www.instagram.com/p/{code}/embed/captioned/"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        with urllib.request.urlopen(req, timeout=30) as r:
            page = r.read(3_000_000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return None, f"Instagram's public page answered HTTP {e.code}"
    except Exception as e:
        return None, f"Instagram's public page could not be opened ({type(e).__name__})"
    info = parse_embed(page)
    if not info:
        return None, "Instagram's public page showed no post (it asks bots to log in)"
    return info, ""


# ---- way 2: the Graph API (works only when the app has 'Advanced Access' for reading other pages)

def _graph(code: str, url_user: str, hints, ):
    """(info or None, reason)."""
    if not (config.FB_PAGE_ACCESS_TOKEN and config.IG_BUSINESS_ACCOUNT_ID):
        return None, "the bot has no Instagram API access configured"
    order = []
    for h in [url_user] + list(hints or []) + [h for h, _ in ig_watch.load_watchlist()]:
        h = (h or "").lstrip("@").lower()
        if h and h not in order:
            order.append(h)
    first_err, tried = "", 0
    for h in order[:MAX_PAGES_TRIED]:
        tried += 1
        try:
            m = _find(h, code)
        except Exception as e:
            if _permission_error(e):
                return None, ("Instagram refuses the bot's app permission to read other pages (" + ig_watch._error_text(e) +
                              "): it needs 'Advanced Access' through Meta App Review")
            first_err = first_err or f"@{h}: {ig_watch._error_text(e)}"
            continue
        if m:
            return {"username": m["username"], "caption": (m.get("caption") or "").strip(), "images": _images(m),
                    "video": m.get("media_type") == "VIDEO", "permalink": m.get("permalink", "")}, ""
    why = f"the post is not among the latest {SCAN_LIMIT} posts of the {tried} pages checked"
    return None, why + (f" ({first_err})" if first_err else "")


def fetch(shortcode: str, url_user: str = "", hints=None):
    """({'username','caption','images','video'}, note). The dict is None when the post could not be read; note says why."""
    reasons = []
    info, why = _embed(shortcode)
    if info:
        if not info.get("username"):
            info["username"] = url_user or (hints[0] if hints else "") or "the page"
        return info, ""
    reasons.append(why)
    info, why = _graph(shortcode, url_user, hints)
    if info:
        return info, ""
    reasons.append(why)
    return None, "; ".join(reasons)


def story_text(info: dict, brief: str = "") -> str:
    """What the writer sees: the page, the caption with its @handles and #tags (handles are reused for cast and crew)."""
    return (f"Instagram post by @{info['username']}. Use this page as the poster credit (Poster: @{info['username']}) and "
            f"keep the @handles written below for the people they name.\n\n{info['caption']}\n"
            + __import__("brief").block(brief))
