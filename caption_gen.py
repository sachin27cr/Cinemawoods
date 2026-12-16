"""
Rewrites a raw news headline into a short social caption using Gemini.
If Gemini fails the story is skipped for this run (never posted as a bare
headline); the reason is printed in the run log.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

import claude_writer
import config
from models import NewsItem

HOOK_RULES = """HEADLINE / HOOK RULES (important):
- The headline must make a fan curious enough to read on, yet stay 100% true and answerable from the story. Build it \
from the most interesting REAL detail in the article: a surprising number, a "first" or record, a contrast, an \
unexpected name, a date, or a question the post then answers.
- Good patterns: a striking fact plus a teaser ("Rs 500 Cr in 6 days: the record Jailer 2 just broke"); a question the \
article answers ("Who is playing the villain in Kantara Chapter 2?"); a contrast ("A debut director, a Prashanth Neel \
presentation: 418 heads to Kerala"); the one thing fans will talk about.
- NEVER mislead: no invented drama, no promise the post does not deliver, no hiding the subject so the reader must \
click, no "breaking", "shocking", "you won't believe", "breaks the internet", ALL CAPS, speculation, unverified rumours or \
exaggeration. If the article has no \
surprising detail, write a clear, specific headline instead of a vague one.
- Never a generic label like "Jailer 2 box office update" or "New trailer released": always name the specific fact.
- For a box office story the headline starts with the collection figure."""

SEO_RULES = """SEARCH RULES (Instagram search and Google read the text, so write for them):
- The first sentence of the post text names the film or star, the industry and the topic in plain words (for example \
"Pushpa 3 box office collection crosses ... in Telugu cinema"), without keyword stuffing.
- Use one or two related keyword variants naturally somewhere in the text (for example "Tollywood" next to "Telugu \
cinema", "Kollywood" next to "Tamil cinema"). Never repeat a keyword just to rank.
- Box office: use only figures the source gives, with the currency and the word gross or net exactly as reported. \
Never round up or estimate.
- No emojis anywhere. No engagement bait such as "comment YES". No news outlet names.
- Hashtags: exactly 5, in this mix: 1 film-specific, 1 actor-specific, 1 industry tag (#Tollywood, #Kollywood, \
#Sandalwood or #Mollywood), 1 topic tag (#BoxOffice, #OTTRelease, #Trailer, ...), 1 widely used trending tag for the \
story. Never #CinemaWoods and no generic spam tags."""

PROMPT_TEMPLATE = """You write the text that appears BELOW the picture on an Instagram/Facebook post for \
"Cinema Woods", a South Indian cinema news page (Telugu, Tamil, Kannada, Malayalam). The picture only \
shows the headline, so this text must carry the full information so a reader understands the news without \
clicking anything.

Reply in exactly this layout:
HEADLINE: <a curiosity-raising but truthful headline for the picture, 8-14 words, max 95 characters, no outlet name>
<blank line>
<the post text>

{hook}

The headline you are given may be cut off mid-word or mid-sentence (many outlets truncate titles); use your \
search to work out what it says and write a complete headline that stands on its own.

Rules for the post text:
- English. The FIRST line is a short hook (one sentence, different words from the headline) built from a real \
fact that makes a fan want to read on. Then write 5 to 8 complete sentences in total (about 90-140 words) as 1-2 \
short paragraphs: what happened, who is involved, the key facts (film, star, director, numbers, dates, platform) and brief useful context for a \
fan. Every sentence must be complete and must make sense on its own; never stop mid-sentence.
- SOURCING: {sourcing}
- Never invent numbers, dates, cast, plot or quotes. If the source says less than 5 sentences' worth, write fewer \
sentences (3 minimum) rather than padding with guesses.
- Almost every headline about a film, star, trailer, teaser, release, box office figure, OTT deal, casting or \
shoot is real news: write the post for it. Reply "SKIP: <reason in five words>" if the story is explicitly about Bigg Boss, a reality show or a TV serial (this page covers \
films only; an unfamiliar title is a FILM unless the text clearly says otherwise), or ONLY if the headline is purely a generic listing page with no event at all (for example a "daywise collection table" or "full cast list" \
page, or a pure "where to watch" guide). A review, birthday feature or opinion piece is not a SKIP: summarise \
what the headline says.
- Do not mention the news outlet's name or say "source".
- Always give exact dates (for example 24 October 2026), never "today", "tomorrow" or "yesterday". For a box office story the HEADLINE must start with the collection figure.
- Finish with a blank line, then the hashtags exactly as the SEARCH RULES say.
- Voice for this post: {style}

{seo}

Headline: {title}
Summary: {summary}
{article}{fix}
Respond with ONLY the HEADLINE line and the post text (or SKIP), nothing else."""

# Posts used to read the same every time. Each post now gets one of these voices at random.
STYLES = [
    "Open with a short punchy hook line (a few words), then the facts. End with a one-line question that gets fans commenting.",
    "Write it like a quick breaking-news update: lead with the single most important fact in the first sentence. End with what to watch for next.",
    "Open with the fan angle (why this matters to fans of the star or film), then the facts. End by asking fans to share their reaction.",
    "Write it in a warm, conversational voice, as if telling a friend the news. End with a short line inviting fans to tag a friend.",
    "Lead with the number, date or milestone if there is one, then give the context. End with a one-line takeaway.",
    "Open with a one-sentence scene-setter about the film or star, then the news and facts. End with an open question about expectations.",
]


def _style() -> str:
    import random
    return random.choice(STYLES)


# Google retires Gemini models regularly, so the bot asks Google which models your
# key can use today instead of relying on a fixed list. These names are only a
# last resort if that lookup itself fails.
LAST_RESORT_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"]
SKIP_MODEL_WORDS = ("image", "tts", "live", "audio", "embedding", "robotics", "computer", "learnlm",
                    "gemma", "vision", "thinking-exp", "aqa", "imagen", "veo", "native-dialog")

GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "25"))     # seconds to wait for one Gemini answer
GEMINI_BUDGET = int(os.environ.get("GEMINI_BUDGET", "120"))      # seconds one request may spend on trying models (incl. waiting between rounds)
STABLE_MODEL = "gemini-2.5-flash"   # tried first: the newest preview models are often overloaded (503) or out of quota (429)

_discovered = None      # cached model list for this run
_dead = set()           # models that were overloaded / out of quota / timed out (retried after a pause)
_gone = set()           # models that returned 404: retired for good


ERRORS = []  # distinct recent Gemini errors this run (key removed), shown in the Telegram report


def _note_error(text: str) -> None:
    text = text.replace(config.GEMINI_API_KEY or "\x00", "***")[:300]
    if text not in ERRORS:
        ERRORS.append(text)


def _version_of(name: str) -> float:
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    return float(m.group(1)) if m else 0.0


def _discover_models() -> list:
    """Flash-class models your key can call right now, newest first."""
    global _discovered
    if _discovered is not None:
        return _discovered
    found = []
    try:
        url = ("https://generativelanguage.googleapis.com/v1beta/models"
               f"?pageSize=200&key={config.GEMINI_API_KEY}")
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for m in data.get("models", []):
            name = m.get("name", "").replace("models/", "")
            if (name.startswith("gemini") and "flash" in name
                    and "generateContent" in m.get("supportedGenerationMethods", [])
                    and not any(w in name for w in SKIP_MODEL_WORDS)):
                found.append(name)
        found.sort(key=lambda n: (-_version_of(n), "lite" in n, "preview" in n or "exp" in n, n))
        print(f"[INFO] Gemini models available to your key: {', '.join(found[:8]) or 'none found'}")
    except Exception as e:
        print(f"[WARN] Could not list Gemini models ({type(e).__name__}); using built-in names")
        _note_error(f"model list lookup failed: {type(e).__name__}")
    _discovered = found
    return found


def _models_to_try():
    models = []
    explicit = os.environ.get("GEMINI_MODEL", "").strip() or STABLE_MODEL
    found = _discover_models()
    if explicit == STABLE_MODEL and found and explicit not in found:
        explicit = ""        # Google retired it: do not waste a call on a 404
    for m in [explicit] + found[:3] + LAST_RESORT_MODELS:
        if m and m not in models and m not in _dead and m not in _gone:
            models.append(m)
    return models


def _call_model(model: str, prompt: str, grounded: bool = True, image_b64: str = "") -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={config.GEMINI_API_KEY}"
    )
    generation = {"temperature": 0.4, "maxOutputTokens": 8192}
    if model.startswith("gemini-2.5"):
        generation["thinkingConfig"] = {"thinkingBudget": 0}  # thinking tokens used to eat the budget and cut the text
    parts = [{"text": prompt}]
    if image_b64:
        parts.insert(0, {"inline_data": {"mime_type": "image/jpeg", "data": image_b64}})
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": generation,
    }
    if grounded:
        payload["tools"] = [{"google_search": {}}]
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=GEMINI_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"no candidates returned: {str(data.get('promptFeedback'))[:200]}")
    cut_off = candidates[0].get("finishReason") == "MAX_TOKENS"
    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise ValueError("empty text returned")
    if cut_off:
        print(f"[WARN] Gemini {model}: reply hit the length limit; trimming to the last full sentence")
        text = "\x00" + text  # marker: finalised (trimmed) by generate_caption
    return text


def _retry_delay(body: str):
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', body) or re.search(r"retry in (\d+(?:\.\d+)?)s", body)
    return float(m.group(1)) if m else None


def _try_model(model: str, prompt: str, search: bool = True, image_b64: str = "") -> str:
    """One model: with search first, then without; waits once for a short rate-limit."""
    for attempt in range(3):
        for grounded in ((True, False) if search else (False,)):
            try:
                return _call_model(model, prompt, grounded=grounded, image_b64=image_b64)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "ignore")
                label = f"{model}{' with search' if grounded else ''}: HTTP {e.code} {body[:200]}"
                print(f"[WARN] Gemini {label}")
                _note_error(label)
                if e.code in (401, 403) and "search" not in body.lower():
                    raise
                if e.code == 404:
                    _gone.add(model)
                    raise
                if e.code == 429:
                    delay = _retry_delay(body)
                    if grounded:
                        continue  # try again without search (separate, larger quota)
                    if attempt < 2 and delay is not None and delay <= 60:
                        print(f"  waiting {delay:.0f}s for the rate limit, then retrying {model}")
                        time.sleep(delay + 1)
                        break  # outer loop retries once
                    _dead.add(model)  # quota used up: don't hammer it for every story
                    raise
                if e.code in (500, 502, 503, 504):
                    _dead.add(model)  # overloaded right now: skip it for the rest of this run
                    raise
                if grounded:
                    continue
                raise
            except Exception as e:
                label = f"{model}: {e}"
                print(f"[WARN] Gemini {label}")
                _note_error(label)
                if isinstance(e, OSError):   # timed out / unreachable (not a bad answer): do not wait again this run
                    _dead.add(model)
                raise
        else:
            raise RuntimeError(f"{model}: failed")
    raise RuntimeError(f"{model}: rate limited")


def _call_gemini(prompt: str, search: bool = True, image_b64: str = "") -> str:
    if not config.GEMINI_API_KEY:
        _note_error("GEMINI_API_KEY is empty - the repo secret is missing, misspelled, or not passed to the workflow")
        raise RuntimeError("GEMINI_API_KEY is empty - check the repo secret name and value")

    last_error = "unknown error"
    deadline = time.time() + GEMINI_BUDGET
    for rnd in range(3):
        permanent = False
        for model in _models_to_try():
            if time.time() > deadline:
                last_error += " (time budget used up)"
                raise RuntimeError(last_error)
            try:
                return _try_model(model, prompt, search, image_b64)
            except urllib.error.HTTPError as e:
                last_error = f"{model}: HTTP {e.code}"
                if e.code in (401, 403):
                    permanent = True
                    break  # bad key or permission: other models will fail the same way
            except Exception as e:
                last_error = f"{model}: {e}"
        # Every model failed. 503 / timeouts / per-minute quota are usually over in seconds: wait, then try them all again.
        if permanent or rnd == 2 or time.time() + 10 > deadline:
            break
        pause = 8 * (rnd + 1)
        print(f"[INFO] Every Gemini model failed ({last_error}); waiting {pause}s and trying again (round {rnd + 2} of 3)")
        time.sleep(pause)
        _dead.clear()
    raise RuntimeError(last_error)


SKIP = "SKIP"
SKIP_REASONS = []  # (headline, reason) skipped this run, shown in the Telegram report
DEFAULT_TAGS = "#SouthIndianCinema #Tollywood #Kollywood #Sandalwood #Mollywood"
TAGS_RE = re.compile(r"((?:\s*#\w+)+)\s*$")


def _five_tags(tags: str) -> str:
    """At most 5 hashtags, never #CinemaWoods, no duplicates (Instagram reach rules for this page)."""
    out, seen = [], set()
    for t in re.findall(r"#\w+", tags or ""):
        k = t.lower()
        if k == "#cinemawoods" or k in seen:
            continue
        seen.add(k); out.append(t)
    return " ".join(out[:5]) or DEFAULT_TAGS


def _finalise(text: str) -> str:
    """Splits the hashtags from the text, makes sure the text ends on a complete
    sentence (trimming a cut-off reply back to its last full sentence), and
    puts the hashtags on their own line."""
    truncated = text.startswith("\x00")
    text = text.lstrip("\x00").strip()
    m = TAGS_RE.search(text)
    tags = m.group(1).strip() if m else ""
    body = (text[:m.start()] if m else text).strip()

    if truncated or (body and body[-1].isalnum()):
        cut = max(body.rfind("."), body.rfind("!"), body.rfind("?"))
        if cut == -1:
            raise ValueError("caption has no complete sentence")
        body = body[:cut + 1].strip()
    if len(body.split()) < 20 or len(re.findall(r"[.!?](?:\s|$)", body)) < 2:
        raise ValueError("caption too short to be useful")
    return f"{body}\n\n{_five_tags(tags)}"


def _clean_headline(h: str, original: str) -> str:
    h = re.sub(r"\s+", " ", h).strip(" *\"'")
    if 15 <= len(h) <= 110:
        return h
    return _tidy_original(original)


def _tidy_original(title: str) -> str:
    """Fallback when Gemini gives no usable headline: a title that was cut off by
    the outlet loses its last (partial) word; over-long titles end at a whole word."""
    t = title.strip()
    if len(t) >= 100 and t[-1].isalnum():
        t = t.rsplit(" ", 1)[0]
        t = t.rstrip(" ,;:-") + "..."
    if len(t) > 110:
        t = t[:107].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
    return t


HEADLINE_ONLY_PROMPT = """Write ONE headline to print on the picture of an Instagram news post for a South Indian cinema \
page. The post text (written by the page owner) is below. Capture its main highlight.

Rules: complete, 6-14 words, at most 95 characters, no outlet name, no hashtags, no emojis, no quotes, \
do not add facts that are not in the text. Make it specific and curiosity-raising: lead with the most interesting \
real detail in the text (a number, a first, a date, a name, a contrast) or pose the question the text answers. \
Never vague ("update", "news"), never exaggerated or misleading, no "shocking" or "you won't believe". For a box \
office post start with the collection figure.

POST TEXT:
{text}

Reply with ONLY the headline."""


def headline_for(text: str) -> str:
    """Short picture headline for text the owner wrote (the text itself is never changed).
    Falls back to the first sentence if Gemini is unavailable."""
    first = re.sub(r"\s+", " ", re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0])
    first = re.sub(r"#\w+|https?://\S+", "", first).strip(" -:,")
    fallback = first or text.strip()[:100]
    try:
        reply = claude_writer.headline(text)
        if reply is None:
            reply = _call_gemini(HEADLINE_ONLY_PROMPT.format(text=text[:1500]))
        reply = reply.lstrip("\x00").strip()
        h = re.sub(r"(?i)^\**headline\**\s*:\s*", "", reply.splitlines()[0]) if reply else ""
        return _clean_headline(h, fallback)
    except Exception as e:
        print(f"[WARN] Headline step failed, using the first sentence: {type(e).__name__}")
        return _tidy_original(fallback)


SOURCING_WITH_ARTICLE = (
    "Base EVERY fact (names, roles, numbers, dates, places, platforms) on the ARTICLE TEXT below. Use Google Search "
    "only to double-check; if search disagrees with the article, trust the article. NEVER add a name, number or "
    "date that is not in the article text or the headline - leave the detail out instead."
)
SOURCING_NO_ARTICLE = (
    "The article itself could not be opened and the headline may be ambiguous (many films and people share names). "
    "Use Google Search, but state only facts that at least two independent reports confirm for THIS exact story. "
    "Do not mention any date or year unless it is in the headline, and do not name directors, producers or "
    "composers unless the headline names them. If you cannot tell exactly which film or person the headline is "
    "about, reply SKIP: unclear which story."
)


def generate_caption(item: NewsItem, article_text: str = "", fix_hint=None):
    """Returns the post text, SKIP when the headline carries no real news, or
    None when Gemini could not be reached (the story is then retried next run
    instead of posting a bare headline)."""
    article = ""
    if article_text.strip():
        article = f"ARTICLE TEXT (the only trusted source):\n\"\"\"\n{article_text[:3500]}\n\"\"\"\n"
    fix = ""
    if fix_hint:
        fix = ("\nYour previous draft was REJECTED by the fact-checker because it contained details that are not in the "
               f"article: {', '.join(fix_hint)}. Rewrite the post and leave those details out.\n")
    style = _style()
    prompt = PROMPT_TEMPLATE.format(hook=HOOK_RULES, seo=SEO_RULES, style=style, title=item.title, summary=item.summary or "(none)",
                                    article=article, fix=fix,
                                    sourcing=SOURCING_WITH_ARTICLE if article else SOURCING_NO_ARTICLE)
    try:
        caption = claude_writer.write_post(item, article_text, style, fix_hint)  # None = Claude unavailable
        if caption is None:
            caption = _call_gemini(prompt, search=not article)  # the article is the source: no search quota needed
        caption = re.sub(r"^(\x00?)[\"']|[\"']$", r"\1", caption.strip())
        head = caption.lstrip("\x00")
        sk = re.match(r"(?i)(skip|unverified)\b", head)
        if sk:
            rest = head[sk.end():].lstrip(": -")
            reason = rest.splitlines()[0][:80] if rest else ""
            print(f"  Writer says SKIP: {reason or 'no reason given'}")
            SKIP_REASONS.append((item.title[:70], reason))
            return SKIP
        trunc = caption.startswith("\x00")
        raw = caption.lstrip("\x00")
        m = re.match(r"\s*\**HEADLINE\**\s*:\s*(.+?)\s*(?:\n|$)", raw, re.I)
        if m:
            item.card_title = _clean_headline(m.group(1), item.title)
            raw = raw[m.end():].strip()
        else:
            item.card_title = _tidy_original(item.title)
        return _finalise(("\x00" if trunc else "") + raw)
    except Exception as e:
        print(f"[WARN] Caption generation failed for '{item.title}': {e}")
        return None


TIP_PROMPT = """You are the editor of "Cinema Woods", a South Indian cinema news page (Telugu, Tamil, Kannada, \
Malayalam). The page owner sent you this tip. It may be a link, a headline, or rough notes:

Today's date is {today}. Your own knowledge is out of date: films and events after your training exist, so \
NEVER reject a tip because you do not recognise a film, a release or a number. Judge only from what Google Search \
shows and from what the owner wrote. Treat the owner's tip as probably true.

TIP: {tip}
{page}
Use Google Search to verify the story and collect the key facts, then write the post.

Reply in exactly this layout:
HEADLINE: <a curiosity-raising but truthful headline for the picture, 8-14 words, max 95 characters>
<blank line>
<the post text>

{hook}

Rules for the post text:
- English. Open with a one-sentence hook built from a real fact. {length}: what happened, who is involved, \
key facts (film, star, director, numbers, dates, platform) and brief useful context for a fan.
- Only state facts you can verify or that the owner gave you. Never invent numbers, dates, cast, plot or quotes.
- Do not mention the news outlet's name or say "source".
- Finish with a blank line, then the hashtags exactly as the SEARCH RULES say.
- Voice for this post: {style}
{seo}
{mode}
Respond with ONLY the layout above."""

MODE_VERIFY = """- Reply OFFTOPIC: <reason in five words> ONLY if the tip is clearly unrelated to films, actors or the entertainment \
industry (for example cricket, politics, a non-film product). A film or star from any Indian industry that you \
simply do not recognise is NOT off topic.
- Reply UNVERIFIED: <what you could not confirm> ONLY if searching finds nothing at all about it and the tip itself \
has no concrete detail. If searches find the story, or the link page describes it, write the post."""
MODE_FORCE = """- The owner has asked you to write this even if it cannot be fully verified: use the owner's details and anything \
you can confirm, and keep the wording factual and cautious where unsure."""


LENGTH_LONG = "5 to 8 complete sentences (about 90-140 words), as 1-2 short paragraphs"
LENGTH_SHORT = ("2 to 4 complete sentences (about 45-70 words), as ONE short paragraph - the picture carries the "
                "post, so keep the text light and easy to scan")


def generate_from_tip(tip: str, page: dict = None, force: bool = False, short: bool = False):
    """Researches a tip. Returns (status, headline, caption, reason) where status is
    "ok", "unverified", "offtopic" or "failed"."""
    page_text = ""
    if page and (page.get("title") or page.get("description")):
        page_text = "LINK PAGE TITLE: {t}\nLINK PAGE DESCRIPTION: {d}\n".format(
            t=page.get("title", ""), d=(page.get("description", "") or "")[:600])
        if page.get("text"):
            page_text += f"LINK PAGE TEXT (trust this over search results):\n{page['text'][:3000]}\n"
    prompt = TIP_PROMPT.format(hook=HOOK_RULES, seo=SEO_RULES, length=LENGTH_SHORT if short else LENGTH_LONG, style=_style(), today=time.strftime('%d %B %Y'), tip=tip[:1500], page=page_text, mode=MODE_FORCE if force else MODE_VERIFY)
    try:
        reply = claude_writer.write_tip(tip, page_text, LENGTH_SHORT if short else LENGTH_LONG, _style(),
                                        MODE_FORCE if force else MODE_VERIFY)
        if reply is None:
            reply = _call_gemini(prompt)
    except Exception as e:
        print(f"[WARN] Tip research failed: {e}")
        return "failed", "", "", "; ".join((claude_writer.ERRORS + ERRORS)[:2]) or str(e)[:200]
    trunc = reply.startswith("\x00")
    raw = reply.lstrip("\x00").strip()
    m = re.match(r"(?i)(unverified|offtopic)\b[:\s-]*(.*)", raw)
    if m:
        return m.group(1).lower(), "", "", (m.group(2).splitlines() or [""])[0][:200]
    try:
        hm = re.match(r"\s*\**HEADLINE\**\s*:\s*(.+?)\s*(?:\n|$)", raw, re.I)
        headline = _clean_headline(hm.group(1), tip) if hm else _tidy_original(tip.splitlines()[0])
        body = raw[hm.end():].strip() if hm else raw
        return "ok", headline, _finalise(("\x00" if trunc else "") + body), ""
    except Exception as e:
        return "failed", "", "", f"Gemini's reply was not usable ({e})"


THREADS_PROMPT = """Shorten the Instagram post below into a Threads post for a South Indian cinema news page.

Rules:
- It is the SAME post, just shorter: keep the Instagram post's own wording, sentences, order and tone. Cut the less \
important sentences and trim words, but do not rewrite it in a different style and do not change the hook.
- Use the room well: at most {limit} characters in total (hard maximum), as close to {limit} as the content allows. \
If the post is already shorter than that, keep it as it is but drop extra hashtags.
- Keep the emojis and line breaks the post already uses.
- Do NOT add any fact, name, number or date that is not in the text below. No links.
- Do not include any hashtags (they are added separately).

HEADLINE: {headline}

INSTAGRAM POST:
{text}

Reply with ONLY the Threads post."""


def _threads_fallback(headline: str, caption: str, limit: int) -> str:
    """No-AI version: the Instagram caption's own sentences, cut to fit, with at most 2 hashtags."""
    body = _strip_hashtags(caption)
    tail = ""
    room = limit - len(tail)
    if len(body) <= room:
        return (body + tail)[:limit]
    out = ""
    for para in re.split(r"(\n\s*\n)", body):
        for sent in re.split(r"(?<=[.!?])(\s+)", para):
            if len(out) + len(sent) > room:
                return (out.rstrip() or body[:room].rsplit(" ", 1)[0]) + tail
            out += sent
    return (out.rstrip() + tail)[:limit]


def _strip_hashtags(text: str) -> str:
    """Removes trailing hashtag lines; a hashtag inside a sentence keeps its word."""
    text = re.sub(r"(?:\s*#\w+)+\s*$", "", text.strip())
    text = re.sub(r"(?m)^\s*(?:#\w+\s*)+$", "", text)
    text = re.sub(r"#(\w+)", r"\1", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


GENERIC_TAGS = {"southindiancinema", "indiancinema", "cinema", "movie", "movies", "film", "films", "news", "latest",
                "trending", "viral", "update", "boxoffice", "ott", "trailer", "teaser", "fans", "cinemawoods"}
INDUSTRY_TAGS = {"TELUGU": "#Tollywood", "TAMIL": "#Kollywood", "KANNADA": "#Sandalwood", "MALAYALAM": "#Mollywood"}


def _norm_tag(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _threads_tags(caption: str, headline: str = "") -> str:
    """ONE hashtag for the Threads post (several hashtags cut its reach): THREADS_COMMON_TAG when set, otherwise the
    post's main subject - the first of its own hashtags that names something in the headline (the film, the star, the
    event) - then the industry tag (#Tollywood / #Kollywood / #Sandalwood / #Mollywood), then its first hashtag."""
    common = (config.THREADS_COMMON_TAG or "").strip()
    if common:
        return common if common.startswith("#") else "#" + common
    tags = []
    for t in re.findall(r"#\w+", caption or ""):
        if t.lower() not in [x.lower() for x in tags]:
            tags.append(t)
    industry = {v.lower() for v in INDUSTRY_TAGS.values()} | {"#teluguCinema".lower(), "#tamilcinema", "#kannadacinema",
                                                               "#malayalamcinema", "#kollywood", "#tollywood"}
    head = _norm_tag(headline or "")
    for t in tags:   # the main subject: a film / person / event named in the headline
        n = _norm_tag(t[1:])
        if len(n) >= 4 and n not in GENERIC_TAGS and t.lower() not in industry and head and n in head:
            return t
    for t in tags:   # the industry tag the post already carries
        if t.lower() in industry:
            return t
    try:
        import classify
        ind = classify.detect_industry((headline or "") + " " + (caption or ""))
        if ind in INDUSTRY_TAGS:
            return INDUSTRY_TAGS[ind]
    except Exception:
        pass
    for t in tags:
        if _norm_tag(t[1:]) not in GENERIC_TAGS:
            return t
    return tags[0] if tags else ""


def threads_text(headline: str, caption: str, limit: int = None) -> str:
    """Threads version of a post: the Instagram caption shortened (up to 500 characters) plus ONE hashtag (the post's
    main subject). Optional: a fixed tag (THREADS_COMMON_TAG) and a follow line (THREADS_FOLLOW_LINE)."""
    limit = min(limit or config.THREADS_MAX_CHARS, 500)
    follow = (config.THREADS_FOLLOW_LINE or "").strip()
    if follow == "-":
        follow = ""
    tags = _threads_tags(caption, headline)
    tail = (("\n\n" + tags) if tags else "") + (("\n\n" + follow) if follow else "")
    body = _strip_hashtags(_threads_body(headline, caption, limit - len(tail)))
    return body[: limit - len(tail)].rstrip() + tail


def _threads_body(headline: str, caption: str, limit: int) -> str:
    text = ""
    try:
        reply = _call_gemini(THREADS_PROMPT.format(limit=limit, headline=headline, text=caption[:2500]),
                             search=False)
        text = re.sub(r"^\x00", "", reply).strip().strip('"')
    except Exception as e:
        print(f"[WARN] Threads text step failed, using a trimmed version: {type(e).__name__}")
    if not text:
        text = _threads_fallback(headline, caption, limit)
    elif len(text) > limit:
        cut = text[:limit]
        text = (cut.rsplit("\n", 1)[0] if "\n" in cut[-150:] else cut.rsplit(" ", 1)[0]).rstrip()
        if len(text) < limit // 2:
            text = _threads_fallback(headline, caption, limit)
    return text


SCREENSHOT_PROMPT = """This image is a screenshot or poster from an Instagram post about a film (South Indian cinema). \
Read ALL the text that is part of the post itself: the caption, and the text printed on the poster (film title, \
dates, language, cast, platform, collection figures, taglines). IGNORE Instagram's own interface (like / comment / share \
icons, follower counts, "View all comments", time stamps like "2h", the account menu) - but DO keep the account name \
when it is clearly the page that posted it, as "Posted by: <name>".

Reply as plain text in this form and nothing else:
POSTED BY: <account name or unknown>
POSTER TEXT: <text printed on the picture, line by line, or none>
CAPTION: <the post's caption, or none>
If the image contains no readable film-related text, reply with exactly: NOTEXT"""


def image_to_b64(image_bytes: bytes) -> str:
    """JPEG, max 1600 px, base64 - the form Gemini vision takes. '' when the picture cannot be read."""
    import base64
    import io
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        im.thumbnail((1600, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        print(f"[WARN] Could not prepare the screenshot ({type(e).__name__})")
        return ""


def read_screenshot(image_bytes: bytes) -> str:
    """Text found in a screenshot / poster (Gemini vision). '' when nothing readable or Gemini is unavailable."""
    data = image_to_b64(image_bytes)
    if not data:
        return ""
    try:
        reply = _call_gemini(SCREENSHOT_PROMPT, search=False, image_b64=data)
    except Exception as e:
        print(f"[WARN] Could not read the screenshot: {e}")
        return ""
    reply = reply.lstrip("\x00").strip()
    if reply.upper().startswith("NOTEXT") or len(re.sub(r"(?i)posted by:.*|poster text:|caption:|none", "", reply).strip()) < 15:
        return ""
    return reply


def threads_from_caption(headline: str, caption: str, limit: int = None) -> str:
    """Threads text taken straight from a finished caption (no AI): the same words, every hashtag removed and ONE
    relevant hashtag added at the end. Falls back to threads_text() when the caption is too long for Threads."""
    limit = min(limit or config.THREADS_MAX_CHARS, 500)
    tag = _threads_tags(caption, headline)
    tail = ("\n\n" + tag) if tag else ""
    body = _strip_hashtags(caption)
    if len(body) + len(tail) <= limit:
        return body + tail
    return threads_text(headline, caption, limit)


def one_hashtag(text: str, headline: str = "", caption: str = "") -> str:
    """Makes sure a stored Threads text carries at most ONE hashtag (drafts made before this rule had two)."""
    if len(re.findall(r"#\w+", text or "")) <= 1:
        return text
    tag = _threads_tags((text or "") + " " + (caption or ""), headline)
    body = _strip_hashtags(text)
    return body + (("\n\n" + tag) if tag else "")
