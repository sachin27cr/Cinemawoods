"""
Weekly OTT releases CAROUSEL (the "NEW SOUTH INDIAN OTT RELEASES" post): a cover slide, then one slide per film with
the platform logo, release date, genre / language / duration, "worth a watch if", the story, cast and crew.

Send the posters as ONE album (same order as the films) with a caption that starts with  ottpost:

  ottpost: DEC 14 - DEC 20
  Ramayana: Part One | JioHotstar | Dec 17 | Hindi, Tamil, Telugu, Kannada, Malayalam
  O.M: Operation Mole | Netflix | Dec 18 | Tamil, Telugu, Kannada, Malayalam, Hindi
  Genre: Spy action thriller            <- optional lines under a film (Genre, Duration, Story, Worth, Cast, Crew)
  Sathyavan Savithiri | ZEE5 | Dec 18 | Tamil

Anything you leave out (genre, duration, story, worth-a-watch line, cast, crew) is looked up and written for you;
whatever cannot be confirmed is left off the slide instead of guessed. A line  ---  followed by text posts that
text as the caption word for word.
"""

import hashlib
import json
import os
import re
import time

import config
import deps
import notify_telegram as tg

PREFIX_RE = re.compile(r"(?is)^\s*/?(?:ott[\s_-]*(?:post|carousel|slides?)|ottpost|ott[\s_-]*weekly)(?:@\w+)?\s*[:\-]?\s*")

HELP = (
    "OTT carousel (cover + one slide per film) - send the posters as ONE album, in the same order as the films, "
    "with a caption like this:\n\n"
    "ottpost: DEC 14 - DEC 20\n"
    "Ramayana: Part One | JioHotstar | Dec 17 | Hindi, Tamil, Telugu, Kannada, Malayalam\n"
    "O.M: Operation Mole | Netflix | Dec 18 | Tamil, Telugu, Kannada, Malayalam, Hindi\n"
    "Sathyavan Savithiri | ZEE5 | Dec 18 | Tamil\n\n"
    "Line format:  Title | Platform | Date | Languages  (the first language is the main one).\n"
    "Optional lines straight under a film:  Genre: ...  Duration: ...  Story: ...  Worth: ...  Cast: ...  Crew: ...\n"
    "Anything you skip is looked up and written for you; what can't be confirmed is left off the slide.\n"
    "Add a line  ---  and the text below it is posted as the caption word for word. Up to 9 films."
)

W, H = 1080, 1350
BG = (14, 22, 18)
PANEL = (27, 41, 33)
EDGE = (52, 74, 60)
GOLD = (242, 180, 17)
WHITE = (245, 243, 236)
MUTED = (150, 165, 156)
HANDLE = "@cinema_woods_"

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.join(HERE, "assets", "fonts")
ANTON = os.path.join(FONTS, "Anton-Regular.ttf")
M_MED = os.path.join(FONTS, "Montserrat-Medium.ttf")
M_SEMI = os.path.join(FONTS, "Montserrat-SemiBold.ttf")
M_XB = os.path.join(FONTS, "Montserrat-ExtraBold.ttf")
LOGO_DIR = os.path.join(HERE, "assets", "platform_logos")
BRAND_LOGO = os.path.join(HERE, "assets", "logo.png")

# platform -> (logo file key, regex, text-tile colour used when there is no logo file)
PLATFORMS = [
    ("netflix", r"netflix", (229, 9, 20)),
    ("prime", r"prime|amazon", (0, 150, 255)),
    ("sony", r"sony|\bliv\b", (140, 95, 255)),
    ("aha", r"\baha\b", (255, 130, 0)),
    ("sun", r"\bsun\b|sunnxt", (232, 30, 120)),
    ("jiohotstar", r"jio|hotstar", (19, 42, 150)),
    ("zee5", r"zee", (110, 45, 170)),
    ("manorama", r"manorama", (200, 25, 40)),
]
LABEL = {"netflix": "NETFLIX", "prime": "PRIME VIDEO", "sony": "SONY LIV", "aha": "AHA", "sun": "SUN NXT",
         "jiohotstar": "JIOHOTSTAR", "zee5": "ZEE5", "manorama": "MANORAMAMAX"}
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def is_request(text: str) -> bool:
    return bool(PREFIX_RE.match(text or ""))


def plat(name: str):
    low = (name or "").lower()
    for key, pat, col in PLATFORMS:
        if re.search(pat, low):
            return key, col
    return None, (90, 110, 100)


def plat_label(name: str) -> str:
    key, _ = plat(name)
    return LABEL.get(key) or (name or "OTT").strip().upper()


def short_date(s: str) -> str:
    """'Dec 17', '17 December 2026', '17/12' -> '17 DEC' (the text is kept as typed when it cannot be read)."""
    s = (s or "").strip()
    m = re.search(r"(?i)\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(?:of\s+)?([a-z]{3})[a-z]*", s)
    if m and m.group(2).lower() in MONTHS:
        return f"{int(m.group(1))} {m.group(2).upper()}"
    m = re.search(r"(?i)\b([a-z]{3})[a-z]*\.?\s*(\d{1,2})\b", s)
    if m and m.group(1).lower() in MONTHS:
        return f"{int(m.group(2))} {m.group(1).upper()}"
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})\b", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{int(m.group(1))} {list(MONTHS)[int(m.group(2)) - 1].upper()}"
    return s.upper()


# ------------------------------------------------------------------ parsing

FIELD_RE = re.compile(r"(?i)^\s*(genre|duration|runtime|length|story|plot|worth|worth a watch(?: if)?|cast|crew|director|music)\s*[:\-]\s*(.+)$")
FIELD_KEY = {"genre": "genre", "duration": "duration", "runtime": "duration", "length": "duration", "story": "story",
             "plot": "story", "worth": "worth", "worth a watch": "worth", "worth a watch if": "worth", "cast": "cast",
             "crew": "crew", "director": "crew", "music": "crew"}


def parse(text: str):
    """(range text, films, caption or '', error). films: dicts with title, platform, date, langs + optional fields."""
    m = PREFIX_RE.match(text or "")
    body = (text or "")[m.end():].strip() if m else (text or "").strip()
    caption = ""
    parts = re.split(r"(?m)^\s*-{3,}\s*$", body, maxsplit=1)
    if len(parts) == 2:
        body, caption = parts[0].strip(), parts[1].strip()
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    rng = ""
    if lines and "|" not in lines[0] and not FIELD_RE.match(lines[0]):
        rng, lines = lines[0], lines[1:]
    films = []
    for ln in lines:
        if "|" in ln and not FIELD_RE.match(ln):
            c = [x.strip() for x in ln.split("|")] + ["", "", "", ""]
            if c[0]:
                films.append({"title": c[0], "platform": c[1], "date": c[2], "langs": c[3]})
            continue
        fm = FIELD_RE.match(ln)
        if fm and films:
            key = FIELD_KEY[re.sub(r"\s+", " ", fm.group(1).lower())]
            val = fm.group(2).strip()
            if key == "crew" and films[-1].get(key) and fm.group(1).lower() in ("director", "music"):
                films[-1][key] += " | " + fm.group(1).title() + ": " + val
            elif key == "crew" and fm.group(1).lower() in ("director", "music"):
                films[-1][key] = fm.group(1).title() + ": " + val
            else:
                films[-1][key] = val
    if not films:
        return rng, [], caption, "Add one line per film:  Title | Platform | Date | Languages"
    return rng, films[:9], caption, ""


# ------------------------------------------------------------------ filling the gaps (Gemini + search)

FILL_PROMPT = """These South Indian films are streaming on OTT this week. Use Google Search to check each film and fill ONLY \
the fields marked MISSING. Never guess: if you cannot confirm a field from a reliable source, leave it "" (empty).

For each film:
- genre: 2-4 words (e.g. "Mystery Crime Thriller")
- duration: runtime like "2 hr 5 min"
- story: ONE or TWO plain sentences (at most 190 characters) on the premise, no spoilers, no hype
- worth: a short phrase that completes "Worth a watch if ..." (at most 70 characters, starts with "you")
- cast: up to 3 lead actors, comma separated
- crew: "Director: <name> | Music: <name>" (leave out the part you cannot confirm)

FILMS:
{films}

Reply with ONLY a JSON array, one object per film in the same order:
[{{"i": 0, "genre": "", "duration": "", "story": "", "worth": "", "cast": "", "crew": ""}}]"""

FIELDS = ("genre", "duration", "story", "worth", "cast", "crew")


def fill_gaps(films: list) -> None:
    todo = [(i, f) for i, f in enumerate(films) if any(not f.get(k) for k in FIELDS)]
    if not todo:
        return
    listing = "\n".join(
        f"{i}. {f['title']} ({f['platform']}; {f['langs']}) MISSING: " + ", ".join(k for k in FIELDS if not f.get(k))
        for i, f in todo)
    try:
        from caption_gen import _call_gemini
        reply = _call_gemini(FILL_PROMPT.format(films=listing), search=True).lstrip("\x00")
        m = re.search(r"\[.*\]", reply, re.S)
        rows = json.loads(m.group(0)) if m else []
    except Exception as e:
        print(f"[WARN] OTT carousel details not looked up ({type(e).__name__}: {str(e)[:80]})")
        return
    for row in rows:
        try:
            f = films[int(row.get("i"))]
        except Exception:
            continue
        for k in FIELDS:
            v = " ".join(str(row.get(k) or "").split()).strip()
            if v and not f.get(k) and v.lower() not in ("unknown", "n/a", "-", "none"):
                f[k] = v


# ------------------------------------------------------------------ drawing

from PIL import Image, ImageDraw, ImageFilter, ImageEnhance, ImageFont  # noqa: E402

_F = {}


def font(path, size):
    k = (path, size)
    if k not in _F:
        _F[k] = ImageFont.truetype(path, size)
    return _F[k]


def tw(d, text, f, spacing=0):
    return d.textlength(text, font=f) + spacing * max(0, len(text) - 1)


def spaced(d, xy, text, f, fill, spacing=4, anchor="l"):
    x, y = xy
    total = tw(d, text, f, spacing)
    if anchor == "m":
        x -= total / 2
    for ch in text:
        d.text((x, y), ch, font=f, fill=fill, anchor="ls")
        x += d.textlength(ch, font=f) + spacing


def wrap(d, text, f, width):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def fit_text(d, text, path, width, max_h, start, minimum, line_gap=1.28):
    """Biggest font size (start..minimum) whose wrapped text fits in width x max_h. Returns (font, lines, size)."""
    size = start
    while True:
        f = font(path, size)
        lines = wrap(d, text, f, width)
        if len(lines) * size * line_gap <= max_h or size <= minimum:
            return f, lines, size
        size -= 2


def rrect(img, box, r, fill=None, outline=None, width=2):
    ImageDraw.Draw(img).rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def open_rgb(path):
    return Image.open(path).convert("RGB")


def brand(img, x=60, y=50):
    d = ImageDraw.Draw(img)
    try:
        lg = Image.open(BRAND_LOGO).convert("RGBA")
        lg = lg.resize((int(lg.width * 74 / lg.height), 74), Image.LANCZOS)
        img.paste(lg, (x, y), lg)
        tx = x + lg.width + 12
    except Exception:
        tx = x
    d.text((tx, y + 56), "CINEMA WOODS", font=font(ANTON, 40), fill=WHITE, anchor="ls")
    return tx + tw(d, "CINEMA WOODS", font(ANTON, 40))


def platform_tile(name, h=80, max_w=330):
    """Platform logo (or a coloured text tile when there is no logo file) on a rounded dark tile."""
    key, col = plat(name)
    lf = os.path.join(LOGO_DIR, f"{key}.png") if key else ""
    if lf and os.path.exists(lf):
        lg = Image.open(lf).convert("RGBA")
        lh = h - 30
        lg = lg.resize((max(1, int(lg.width * lh / lg.height)), lh), Image.LANCZOS)
        if lg.width > max_w - 50:
            lg = lg.resize((max_w - 50, max(1, int(lg.height * (max_w - 50) / lg.width))), Image.LANCZOS)
        w = lg.width + 50
        tile = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(tile).rounded_rectangle((0, 0, w - 1, h - 1), radius=14, fill=PANEL + (255,), outline=EDGE + (255,), width=2)
        tile.paste(lg, ((w - lg.width) // 2, (h - lg.height) // 2), lg)
        return tile
    label = plat_label(name)
    f = font(ANTON, h - 36)
    tmp = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    w = min(max_w, int(tw(tmp, label, f, 1)) + 50)
    tile = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(tile).rounded_rectangle((0, 0, w - 1, h - 1), radius=14, fill=col + (255,))
    ImageDraw.Draw(tile).text((w // 2, h // 2 + 2), label, font=f, fill=(255, 255, 255), anchor="mm")
    return tile


def fit_poster(path, max_w, max_h):
    im = open_rgb(path)
    s = min(max_w / im.width, max_h / im.height)
    return im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)


def paste_round(img, tile, xy, r=22, edge=EDGE, width=3):
    mask = Image.new("L", tile.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, tile.width - 1, tile.height - 1), radius=r, fill=255)
    img.paste(tile, xy, mask)
    ImageDraw.Draw(img).rounded_rectangle((xy[0], xy[1], xy[0] + tile.width - 1, xy[1] + tile.height - 1),
                                          radius=r, outline=edge, width=width)


def box_label(d, x, y, text, colour=GOLD):
    spaced(d, (x, y), text, font(M_SEMI, 21), colour, spacing=4)


def film_slide(f: dict, poster: str, out: str, idx: int, total: int):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    end = brand(img)
    chip_x = int(end) + 22
    rrect(img, (chip_x, 60, chip_x + 218, 104), 8, outline=GOLD, width=2)
    spaced(d, (chip_x + 109, 90), "OTT RELEASE", font(M_SEMI, 22), GOLD, spacing=4, anchor="m")
    tile = platform_tile(f["platform"], h=80, max_w=330)
    img.paste(tile, (1020 - tile.width, 35), tile)

    title = f["title"].upper()
    date_txt = short_date(f.get("date", ""))
    plat_txt = plat_label(f["platform"])

    # poster: full height 650, width follows its shape (max 520)
    has_bottom = bool(f.get("story") or f.get("cast") or f.get("crew"))
    ph = 650 if has_bottom else 900
    pim = fit_poster(poster, 520 if has_bottom else 560, ph) if poster and os.path.exists(poster) else None
    pw = pim.width if pim else 520
    px, py = 60, 268
    # title: beside the date chip when it fits left of the right column, else full width and the chip drops into the column
    col_x = px + pw + 28
    limit = col_x - 60 - 24
    size = 104
    while size > 70 and tw(d, title, font(ANTON, size)) > limit:
        size -= 2
    beside = tw(d, title, font(ANTON, size)) <= limit
    if not beside:
        size = 104
        while size > 56 and tw(d, title, font(ANTON, size)) > 960:
            size -= 2
    d.text((60, 214), title, font=font(ANTON, size), fill=GOLD, anchor="lm")

    chip_h = 92
    cx0, cx1 = col_x, 1020
    if beside:
        cy0, y = 158, 268
    else:
        cy0 = 268
        y = 268 + chip_h + 16
    rrect(img, (cx0, cy0, cx1, cy0 + chip_h), 10, fill=GOLD)
    spaced(d, ((cx0 + cx1) // 2, cy0 + 31), plat_txt, font(M_SEMI, 22), BG, spacing=3, anchor="m")
    d.text(((cx0 + cx1) // 2, cy0 + 84), date_txt, font=font(ANTON, 52), fill=BG, anchor="ms")
    col_w = 1020 - col_x

    if pim:
        paste_round(img, pim, (px, py))
    else:
        rrect(img, (px, py, px + pw, py + ph), 22, fill=PANEL, outline=EDGE, width=3)
        d.text((px + pw // 2, py + ph // 2), "POSTER", font=font(ANTON, 60), fill=MUTED, anchor="mm")

    bottom = py + (pim.height if pim else ph)
    # info box
    rows = [("GENRE", f.get("genre", "")), ("LANGUAGE", f.get("langs_show", "")), ("DURATION", f.get("duration", ""))]
    rows = [(k, v) for k, v in rows if v]
    worth = f.get("worth", "")
    if rows:
        laid, bh = [], 22
        for k, v in rows:
            fnt, lines, size = fit_text(d, v, M_MED, col_w - 44, 70 if k == "LANGUAGE" else 40,
                                        32 if k != "LANGUAGE" else 30, 22, 1.2)
            lines = lines[:2] if k == "LANGUAGE" else lines[:1]
            laid.append((k, fnt, lines, size))
            bh += 40 + len(lines) * int(size * 1.2) + 16
        rrect(img, (col_x, y, 1020, y + bh), 16, fill=PANEL, outline=EDGE, width=2)
        yy = y + 40
        for k, fnt, lines, size in laid:
            box_label(d, col_x + 22, yy, k)
            ly = yy + 8 + size
            for ln in lines:
                d.text((col_x + 22, ly), ln, font=fnt, fill=WHITE, anchor="ls")
                ly += int(size * 1.2)
            yy = ly + 8
        y += bh + 16
    if worth:
        wt = worth.strip().rstrip(".")
        wt = re.sub(r"(?i)^worth a watch if\s*", "", wt)
        wt = wt[0].upper() + wt[1:] + "."
        rrect(img, (col_x, y, 1020, bottom), 16, fill=(16, 25, 20), outline=GOLD, width=2)
        box_label(d, col_x + 22, y + 44, "WORTH A WATCH IF")
        fnt, lines, size = fit_text(d, wt, M_SEMI, col_w - 44, bottom - y - 90, 40, 24, 1.22)
        yy = y + 52 + size
        for ln in lines:
            d.text((col_x + 22, yy), ln, font=fnt, fill=WHITE, anchor="ls")
            yy += int(size * 1.22)

    # story + cast/crew
    yb = bottom + 22
    foot_y = 1312
    story = f.get("story", "")
    cast, crew = f.get("cast", ""), f.get("crew", "")
    avail = foot_y - 30 - yb
    cc_h = 0
    if cast or crew:
        cc_h = 28 + (46 if cast else 0) * 1 + (46 if crew else 0) * 1 + 8
    if story:
        sh = avail - (cc_h + 16 if cc_h else 0)
        sh = min(sh, 230)
        rrect(img, (60, yb, 1020, yb + sh), 16, fill=PANEL, outline=EDGE, width=2)
        d.text((84, yb + 42), "THE STORY", font=font(ANTON, 30), fill=GOLD, anchor="ls")
        fnt, lines, size = fit_text(d, story, M_MED, 912, sh - 64, 31, 22, 1.32)
        yy = yb + 52 + size
        for ln in lines:
            d.text((84, yy), ln, font=fnt, fill=WHITE, anchor="ls")
            yy += int(size * 1.32)
        yb += sh + 16
    if cc_h:
        rrect(img, (60, yb, 1020, yb + cc_h), 16, fill=PANEL, outline=EDGE, width=2)
        yy = yb + 52
        for k, v in (("CAST", cast), ("CREW", crew)):
            if not v:
                continue
            spaced(d, (84, yy - 2), k, font(M_SEMI, 21), GOLD, spacing=4)
            fnt, lines, _ = fit_text(d, v, M_MED, 740, 40, 30, 22, 1.1)
            d.text((226, yy), lines[0] if lines else v, font=fnt, fill=WHITE, anchor="ls")
            yy += 46

    last = idx == total
    d.text((60, foot_y + 8), "Follow for the weekly OTT list" if last else "Swipe  →  Next OTT release",
           font=font(M_MED, 25), fill=MUTED, anchor="ls")
    d.text((1020, foot_y + 8), HANDLE, font=font(M_MED, 25), fill=MUTED, anchor="rs")
    img.save(out, "JPEG", quality=92)


def _tilted(im, angle):
    pad = Image.new("RGBA", (im.width + 8, im.height + 8), (0, 0, 0, 0))
    ImageDraw.Draw(pad).rounded_rectangle((0, 0, pad.width - 1, pad.height - 1), radius=18, fill=GOLD + (255,))
    inner = im.convert("RGBA")
    mask = Image.new("L", inner.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, inner.width - 1, inner.height - 1), radius=15, fill=255)
    pad.paste(inner, (4, 4), mask)
    return pad.rotate(angle, expand=True, resample=Image.BICUBIC)


def cover_slide(films, posters, rng, out):
    img = Image.new("RGB", (W, H), BG)
    ok = [p for p in posters if p and os.path.exists(p)]
    # blurred, tilted wall of posters behind everything
    if ok:
        wall = Image.new("RGB", (W + 400, H + 400), BG)
        cw, chh = 300, 450
        k = 0
        for row in range(4):
            for col in range(5):
                tile = open_rgb(ok[k % len(ok)]).resize((cw, chh), Image.LANCZOS)
                wall.paste(tile, (col * (cw + 18) - 60 + (row % 2) * 70, row * (chh + 18) - 80))
                k += 1
        wall = wall.rotate(8, resample=Image.BICUBIC).crop((200, 200, 200 + W, 200 + H))
        wall = wall.filter(ImageFilter.GaussianBlur(3))
        wall = ImageEnhance.Brightness(wall).enhance(0.30)
        img.paste(wall)
    d = ImageDraw.Draw(img)
    end = brand(img)
    chip_w = int(tw(d, "THIS WEEK", font(M_SEMI, 26), 5)) + 44
    rrect(img, (60, 134, 60 + chip_w, 178), 6, outline=GOLD, width=2)
    spaced(d, (60 + chip_w // 2, 165), "THIS WEEK", font(M_SEMI, 26), GOLD, spacing=5, anchor="m")
    d.text((60, 340), "NEW SOUTH INDIAN", font=font(ANTON, 124), fill=WHITE, anchor="ls")
    d.text((56, 528), "OTT RELEASES", font=font(ANTON, 172), fill=GOLD, anchor="ls")
    if rng:
        d.text((60, 590), rng.upper(), font=font(ANTON, 50), fill=WHITE, anchor="ls")

    # fanned deck of posters
    n = min(len(ok), 7)
    if n:
        ch = 316
        step = min(150, (W - 120 - 220) // max(1, n - 1)) if n > 1 else 0
        total_w = 220 + step * (n - 1)
        x0 = (W - total_w) // 2
        for i in range(n):
            im = fit_poster(ok[i], 230, ch)
            ang = (i - (n - 1) / 2) * 3.2
            card = _tilted(im, -ang)
            y = 646 + abs(i - (n - 1) / 2) * 6
            img.paste(card, (int(x0 + i * step - (card.width - 230) // 2), int(y)), card)
    d = ImageDraw.Draw(img)

    langs = {(f["langs"].split(",")[0] or "").strip().lower() for f in films if f.get("langs")}
    plats = {plat(f["platform"])[0] or f["platform"].strip().lower() for f in films}
    stats = [(str(len(films)), "FILMS"), (str(len(langs)), "LANGUAGES"), (str(len(plats)), "PLATFORMS")]
    sx, sw = 60, 308
    for i, (num, lab) in enumerate(stats):
        x = sx + i * (sw + 18)
        rrect(img, (x, 970, x + sw, 1048), 14, fill=PANEL, outline=EDGE, width=2)
        d.text((x + 26, 1030), num, font=font(ANTON, 58), fill=GOLD, anchor="ls")
        d.text((x + 26 + tw(d, num, font(ANTON, 58)) + 16, 1026), lab, font=font(M_SEMI, 27), fill=WHITE, anchor="ls")

    d.text((60, 1090), "STREAMING ON", font=font(M_SEMI, 24), fill=GOLD, anchor="ls")
    seen, tiles = set(), []
    for f in films:
        key = plat(f["platform"])[0] or f["platform"].strip().lower()
        if key not in seen:
            seen.add(key)
            tiles.append(platform_tile(f["platform"], h=72, max_w=230))
    gap = 14
    total = sum(t.width for t in tiles) + gap * (len(tiles) - 1)
    scale = min(1.0, (960) / max(1, total))
    x = 60
    for t in tiles:
        if scale < 1:
            t = t.resize((max(1, int(t.width * scale)), max(1, int(t.height * scale))), Image.LANCZOS)
        img.paste(t, (x, 1104), t)
        x += t.width + int(gap * scale)

    rrect(img, (60, 1198, 1020, 1288), 12, fill=GOLD)
    d.text((88, 1262), "SWIPE", font=font(ANTON, 58), fill=BG, anchor="ls")
    d.text((545, 1243), "FOR PLOT, CAST & WHAT'S WORTH WATCHING", font=font(M_SEMI, 24), fill=BG, anchor="mm")
    for i in range(3):
        xx = 905 + i * 30
        d.polygon([(xx, 1222), (xx + 24, 1243), (xx, 1264), (xx + 9, 1264), (xx + 33, 1243), (xx + 9, 1222)], fill=BG)
    d.text((1020, 1325), HANDLE, font=font(M_MED, 24), fill=MUTED, anchor="rs")
    img.save(out, "JPEG", quality=92)


def build(films, posters, rng, out_dir, item_id):
    """Writes the cover + one slide per film; returns (cover path, [film slide paths])."""
    os.makedirs(out_dir, exist_ok=True)
    for f in films:
        f["langs_show"] = ", ".join(x.strip().title() for x in re.split(r"[,/&]", f.get("langs", "")) if x.strip())
    cover = os.path.join(out_dir, f"{item_id}.jpg")
    cover_slide(films, posters, rng, cover)
    slides = []
    for i, f in enumerate(films, 1):
        p = os.path.join(out_dir, f"{item_id}-o{i}.jpg")
        film_slide(f, posters[i - 1] if i - 1 < len(posters) else "", p, i, len(films))
        slides.append(p.replace(os.sep, "/"))
    return cover.replace(os.sep, "/"), slides


# ------------------------------------------------------------------ caption

def make_caption(rng, films):
    head = "NEW SOUTH INDIAN OTT RELEASES" + (f": {rng.upper()}" if rng else "")
    rows = [f"{f['title']} - {f['platform']}, {short_date(f['date']).title()}"
            for f in films]
    tags = ["#OTTReleases"]
    low = " ".join(f.get("langs", "") for f in films).lower()
    for word, tag in (("telugu", "#Tollywood"), ("tamil", "#Kollywood"), ("malayalam", "#Mollywood"), ("kannada", "#Sandalwood")):
        if word in low:
            tags.append(tag)
    tags = (tags + ["#SouthIndianCinema"])[:5]
    ask = "Which one are you watching first? Tell us in the comments."
    while True:
        text = head + "\n\n" + "\n".join(rows) + "\n\n" + ask + "\n\n" + " ".join(tags)
        if len(text) <= 500 or len(rows) <= 3:
            return text[:500]
        rows = rows[:-1]


# ------------------------------------------------------------------ Telegram handler

def handle(message: dict, store: dict, file_ids: list) -> bool:
    """Returns True if pending.json changed."""
    text = (message.get("text") or message.get("caption") or "").strip()
    rng, films, caption, err = parse(text)
    if err:
        tg.send_text(HELP if not films and not text.strip(" :-") else f"{err}\n\n{HELP}")
        return False
    if not file_ids:
        tg.send_text("Send the posters as ONE album (same order as the films) with this caption - I need the pictures to build the slides.\n\n" + HELP)
        return False
    deps.ensure_pillow()
    from graphic_gen import OUT_DIR

    os.makedirs(OUT_DIR, exist_ok=True)
    item_id = hashlib.sha1(f"{text}|{message.get('message_id')}|{time.time()}".encode()).hexdigest()[:10]
    print(f"OTT carousel request: {len(films)} film(s), {len(file_ids)} poster(s)")
    if len(file_ids) != len(films):
        tg.send_text(f"{len(films)} films but {len(file_ids)} poster(s): posters are matched to films in the order you list them"
                     + ("; films without a poster get a text-only slide." if len(file_ids) < len(films) else "."))
    posters = []
    for i, fid in enumerate(file_ids[:9]):
        data = tg.download_file(fid)
        if not data:
            posters.append("")
            continue
        pth = os.path.join(OUT_DIR, f"{item_id}-pz{i}.jpg")
        try:
            raw = os.path.join(OUT_DIR, f"{item_id}-pz{i}.tmp")
            with open(raw, "wb") as fh:
                fh.write(data)
            Image.open(raw).convert("RGB").save(pth, "JPEG", quality=94)
            os.remove(raw)
            posters.append(pth)
        except Exception as e:
            print(f"  [WARN] poster {i + 1} unusable: {type(e).__name__}")
            posters.append("")
    try:
        fill_gaps(films)
        cover, slides = build(films, posters, rng, OUT_DIR, item_id)
    except Exception as e:
        print(f"[ERROR] OTT carousel failed: {type(e).__name__}: {e}")
        tg.send_text(f"⚠️ I couldn't build the OTT carousel: {str(e)[:250]}")
        return False
    finally:
        for p in posters:
            try:
                if p:
                    os.remove(p)
            except OSError:
                pass

    post_text = caption or make_caption(rng, films)
    title = "New South Indian OTT releases" + (f" {rng}" if rng else "")
    try:
        from caption_gen import threads_from_caption
        threads = threads_from_caption(title, post_text, config.THREADS_MAX_CHARS)
    except Exception as e:
        print(f"[WARN] OTT Threads text failed ({type(e).__name__}); cutting the caption")
        threads = post_text[:config.THREADS_MAX_CHARS].rsplit(" ", 1)[0]
    import post_meta
    message_id = tg.send_draft(cover, item_id, post_text, f"OTT carousel · cover + {len(slides)} film slide(s)", "",
                               threads if post_meta.threads_configured() else "")
    if not message_id:
        tg.send_text(f"The carousel was ready but Telegram would not take it ({tg.LAST_ERROR or 'no reason given'}). Please send it again.")
        return False
    store["items"][item_id] = {
        "title": title, "headline": title, "link": "", "source": "Your OTT carousel",
        "caption": post_text, "image": cover, "src_image": "", "status": "pending", "message_id": message_id,
        "created_ts": time.time(), "posted": {}, "threads_text": threads, "extra_images": slides,
    }
    return True
