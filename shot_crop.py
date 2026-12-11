"""
Picture from a SCREENSHOT. When you send the bot a screenshot of an Instagram post, it already reads the text from it.
This module also takes the post's own picture out of the screenshot, so you do not have to download it separately:

  1. Gemini vision says where the post's picture is (and where Instagram's own overlay icons sit on it: the people-tag
     icon, the music label, the 1/3 carousel counter, the mute button, the play button ...);
  2. the picture is cut out of the screenshot (username bar, like row, caption and phone bars are left behind);
  3. each overlay is removed: by cropping that edge when the icon sits in a thin strip along the edge, otherwise by
     painting over it with the colours around it.

The result is as sharp as the screenshot (the original file from the link would be sharper). Returns None when the
picture cannot be found with confidence, and the bot then asks for the photo as before.
"""

import io
import json
import os
import re
import time

MIN_SHARE = 0.12          # the picture must cover at least this share of the screenshot
EDGE_NEAR = 0.20          # an overlay this close to an edge (share of the picture) is a candidate for cropping
EDGE_MAX_COST = 0.12      # crop an edge for an overlay only when it costs at most this share of that side
MAX_SIDE_CUT = 0.16
THIN_STRIP = 0.05         # an overlay that fits in a strip this thin (share of that side) is simply cropped off
SMALL_AREA = 0.06         # share of the picture: smaller overlays are painted over instead of cropping into the artwork

LOCATE_PROMPT = """This is a phone screenshot of an Instagram post, reel or story. Find the post's PICTURE.

Reply with ONLY this JSON (no markdown), all boxes as [ymin, xmin, ymax, xmax] on a 0-1000 scale of the WHOLE screenshot:
{"image": [..], "overlays": [{"label": "..", "box": [..]}]}

- "image": the post's main picture only. Exclude the phone status bar, the account name / Follow bar above it, the like /
  comment / share row below it, the caption, and the navigation bars. For a carousel give the slide that is visible.
- "overlays": small things Instagram or the app draws ON TOP of the picture that are not part of the artwork: the people-tag
  icon, a music / audio label, the 1/3 slide counter, a mute or volume button, the camera / Reels icon, a play button,
  "Suggested for you" or "Sponsored" labels, the "Follow" button. Do NOT list the film's own title, logos, credits or text.
  Give each a tight box. Use [] when there are none.
- If you cannot find a post picture, reply {"image": null}."""


def _json(reply: str):
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def locate(data: bytes):
    """{'image': (x0,y0,x1,y1), 'overlays': [(x0,y0,x1,y1)]} as 0..1 fractions of the screenshot, or None."""
    from caption_gen import _call_gemini, image_to_b64
    b64 = image_to_b64(data)
    if not b64:
        return None
    try:
        d = _json(_call_gemini(LOCATE_PROMPT, search=False, image_b64=b64))
    except Exception as e:
        print(f"[WARN] Screenshot picture search failed ({type(e).__name__}: {e})")
        return None
    return _parse_boxes(d)


def _box(b):
    try:
        y0, x0, y1, x1 = [max(0.0, min(1000.0, float(v))) / 1000.0 for v in b]
    except Exception:
        return None
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


def _parse_boxes(d):
    if not d or not d.get("image"):
        return None
    img = _box(d["image"])
    if not img:
        return None
    ovs = [bb for bb in (_box((o or {}).get("box") or []) for o in (d.get("overlays") or [])) if bb]
    return {"image": img, "overlays": ovs}


def _gauss_kernel(sigma: float):
    import numpy as np
    r = max(1, int(sigma * 3))
    x = np.arange(-r, r + 1)
    k = np.exp(-(x * x) / (2 * sigma * sigma))
    return k / k.sum()


def _blur(a, sigma: float):
    import numpy as np
    k = _gauss_kernel(sigma)
    r = len(k) // 2
    p = np.pad(a, ((r, r), (r, r)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    out = np.zeros(a.shape, dtype=np.float32)
    for i, w in enumerate(k):                      # vertical
        out += w * p[i:i + a.shape[0] + 0, r:r + a.shape[1]][: a.shape[0]]
    p2 = np.pad(out, ((0, 0), (r, r)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    out2 = np.zeros(a.shape, dtype=np.float32)
    for i, w in enumerate(k):                      # horizontal
        out2 += w * p2[:, i:i + a.shape[1]]
    return out2


def inpaint(im, box, grow: int = 11):
    """Paints over box (x0,y0,x1,y1 px) with the colours around it (normalised blur fill) plus matching grain, through a
    rounded (pill / circle) mask feathered at the edge, so a round icon does not leave a square patch."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    W, H = im.size
    x0, y0, x1, y1 = box
    x0, y0, x1, y1 = max(0, x0 - grow), max(0, y0 - grow), min(W, x1 + grow), min(H, y1 + grow)
    bw, bh = x1 - x0, y1 - y0
    pad = int(max(bw, bh) * 1.0) + 12
    px0, py0, px1, py1 = max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)
    patch = np.asarray(im.crop((px0, py0, px1, py1)).convert("RGB"), dtype=np.float32)
    mimg = Image.new("L", (px1 - px0, py1 - py0), 0)
    ImageDraw.Draw(mimg).rounded_rectangle((x0 - px0, y0 - py0, x1 - px0 - 1, y1 - py0 - 1),
                                           radius=max(2, min(bw, bh) // 2), fill=255)
    hole = (np.asarray(mimg, dtype=np.float32) > 127)
    valid = (~hole).astype(np.float32)
    fill = np.zeros_like(patch)
    done = valid.copy()
    for sigma in (max(3.0, bh / 8), max(6.0, bh / 4), max(12.0, bh / 2), max(24.0, float(bh))):
        num = _blur(patch * valid[..., None], sigma)
        den = _blur(valid, sigma)[..., None]
        est = num / np.maximum(den, 1e-4)
        use = (den[..., 0] > 0.02) & (done == 0)
        fill[use] = est[use]
        done[use] = 1
        if done.min() > 0:
            break
    fill[done == 0] = patch[done == 0]
    # grain: the fine detail (patch minus its own blur) of the surrounding pixels, as noise of the same strength
    detail = patch - _blur(patch, 1.5)
    sd = float(detail[valid > 0].std()) if (valid > 0).any() else 0.0
    rng = np.random.default_rng(7)
    fill = fill + rng.normal(0.0, sd, fill.shape).astype(np.float32) * 0.9
    feather = mimg.filter(ImageFilter.GaussianBlur(2.5))
    f = np.asarray(feather, dtype=np.float32)[..., None] / 255.0
    out = patch * (1 - f) + fill * f
    res = im.copy()
    res.paste(Image.fromarray(np.clip(out, 0, 255).astype("uint8")), (px0, py0))
    return res


def _trim_ui_edges(im, shot, box):
    """Removes a thin leftover strip of the screenshot's own background colour along the cut edges (max 3% per side)."""
    import numpy as np
    W, H = shot.size
    x0, y0, x1, y1 = box
    a = np.asarray(shot.convert("RGB"), dtype=np.float32)
    bands = []
    if y0 > 6:
        bands.append(a[max(0, y0 - 12):y0 - 2, :, :].reshape(-1, 3))
    if y1 < H - 6:
        bands.append(a[y1 + 2:min(H, y1 + 12), :, :].reshape(-1, 3))
    if x0 > 6:
        bands.append(a[:, max(0, x0 - 12):x0 - 2, :].reshape(-1, 3))
    if x1 < W - 6:
        bands.append(a[:, x1 + 2:min(W, x1 + 12), :].reshape(-1, 3))
    if not bands:
        return im
    ref = np.concatenate(bands)
    if ref.std(axis=0).max() > 12:
        return im                                   # background is not one flat colour: leave the crop alone
    c = np.median(ref, axis=0)
    b = np.asarray(im.convert("RGB"), dtype=np.float32)
    h, w = b.shape[:2]
    near = (np.abs(b - c).max(axis=2) < 14)

    def run(vec, limit):
        n = 0
        for v in vec[:limit]:
            if v > 0.97:
                n += 1
            else:
                break
        return n
    t = run(near.mean(axis=1), int(h * 0.03))
    bt = run(near.mean(axis=1)[::-1], int(h * 0.03))
    l = run(near.mean(axis=0), int(w * 0.03))
    r = run(near.mean(axis=0)[::-1], int(w * 0.03))
    return im.crop((l, t, w - r, h - bt)) if (t or bt or l or r) else im


def clean(shot, loc: dict):
    """The post picture out of the screenshot with overlay icons removed. None when the boxes make no sense."""
    W, H = shot.size
    x0, y0, x1, y1 = loc["image"]
    box = [int(x0 * W), int(y0 * H), int(round(x1 * W)), int(round(y1 * H))]
    if (box[2] - box[0]) * (box[3] - box[1]) < MIN_SHARE * W * H or (box[2] - box[0]) < 0.35 * W:
        return None
    ins = max(3, int(0.005 * W))
    box = [box[0] + ins, box[1] + ins, box[2] - ins, box[3] - ins]
    im = shot.crop(tuple(box)).convert("RGB")
    im = _trim_ui_edges(im, shot, tuple(box))
    # the trim may have moved edges a little: recompute overlays in picture coordinates from the untrimmed crop origin
    cw, ch = im.size
    # overlay boxes in crop pixels (relative to the cut-out before trimming; trimming is at most 3% so the error is tiny)
    ovs = []
    for (a, b, c, d) in loc.get("overlays", []):
        ox0, oy0, ox1, oy1 = int(a * W) - box[0], int(b * H) - box[1], int(round(c * W)) - box[0], int(round(d * H)) - box[1]
        if ox1 <= 0 or oy1 <= 0 or ox0 >= cw or oy0 >= ch:
            continue                                  # sits outside the picture (the Follow bar, say): already gone
        ovs.append((max(0, ox0), max(0, oy0), min(cw, ox1), min(ch, oy1)))
    cut = {"l": 0, "t": 0, "r": 0, "b": 0}
    left = []
    m = max(4, int(0.008 * cw))
    for (ax, ay, bx, by) in ovs:
        costs = {"l": (bx + m) / cw if (ax + bx) / 2 < EDGE_NEAR * cw else 9,
                 "r": (cw - ax + m) / cw if (ax + bx) / 2 > (1 - EDGE_NEAR) * cw else 9,
                 "t": (by + m) / ch if (ay + by) / 2 < EDGE_NEAR * ch else 9,
                 "b": (ch - ay + m) / ch if (ay + by) / 2 > (1 - EDGE_NEAR) * ch else 9}
        side = min(costs, key=costs.get)
        small = (bx - ax) * (by - ay) <= SMALL_AREA * cw * ch
        # a thin strip along an edge is cheapest to crop; a small icon on the artwork is painted over (cropping would
        # also cut the poster's credits or title); only a big overlay is cropped away at a higher cost
        if costs[side] <= THIN_STRIP or (not small and costs[side] <= EDGE_MAX_COST):
            cut[side] = max(cut[side], costs[side])
        else:
            left.append((ax, ay, bx, by))
    for k in cut:
        cut[k] = min(cut[k], MAX_SIDE_CUT)
    L, T, R, B = int(cut["l"] * cw), int(cut["t"] * ch), int(cut["r"] * cw), int(cut["b"] * ch)
    for (ax, ay, bx, by) in left:
        if bx <= L or ax >= cw - R or by <= T or ay >= ch - B:
            continue                                  # already cut away by the edge crop
        im = inpaint(im, (ax, ay, bx, by))
    im = im.crop((L, T, cw - R, ch - B))
    return im if min(im.size) >= 300 else None


def crop_to_file(data: bytes, out_path: str):
    """Cuts the post picture out of a screenshot (bytes) and writes it as JPEG. Returns out_path, or None."""
    try:
        from PIL import Image
        shot = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return None
    loc = locate(data)
    if not loc:
        return None
    im = clean(shot, loc)
    if im is None:
        return None
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    im.save(out_path, "JPEG", quality=93)
    return out_path
