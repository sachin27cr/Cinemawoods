"""
Checks Telegram for Approve / Reject taps and publishes approved drafts to
Facebook + Instagram. Runs on its own schedule (.github/workflows/approvals.yml).
Standard library only, so the workflow needs no pip install.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

import config
import deps
import notify_telegram as tg
import pending
import post_meta
import meme_request
import update_request
import ig_link
import brief
import reel_request
import ott_post
import tips


# Cloudflare often blocks Python's default "Python-urllib" identity as a bot (error 1010), so every call to
# the Worker introduces itself with a normal user agent.
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) CinemaWoodsBot/1.0"}
QUEUE_ERRORS = []


def _raw_image_url(item: dict) -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{item['image']}"


def _urls_for_path(path: str) -> list:
    """Public addresses for a picture file kept in the repo: the Worker first, raw GitHub as the backup."""
    urls = []
    base = os.environ.get("WORKER_URL", "").rstrip("/")
    if base:
        urls.append(f"{base}/i/{os.path.basename(path)}")
    urls.append(_raw_image_url({"image": path}))
    return urls


def _image_urls(item: dict) -> list:
    """Public addresses Instagram/Facebook can fetch the card from: the Cloudflare Worker first (proper image
    headers and no rate limits), then raw GitHub as a backup."""
    return _urls_for_path(item["image"])


def _carousel_slides(item: dict):
    """(slides, local paths) when the post is a carousel (card + the original photos), else (None, None)."""
    extras = [p for p in (item.get("extra_images") or []) if p and os.path.exists(p)]
    if not extras:
        return None, None
    paths = [item["image"]] + extras
    slides = []
    for pth in paths:
        urls = [u for u in _urls_for_path(pth) if _wait_public_image(u)] or _urls_for_path(pth)
        slides.append(urls)
    return slides, paths


def _wait_public_image(url: str, tries: int = 10) -> bool:
    """True once the address really serves a JPEG (the card was just committed, so it can take a few seconds)."""
    for _ in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as resp:
                ctype = resp.headers.get("Content-Type", "")
                if resp.status == 200 and ctype.startswith("image/") and len(resp.read(2048)) > 500:
                    return True
        except Exception:
            pass
        time.sleep(4)
    return False


def _reel_url(path: str) -> str:
    """Public address Meta can fetch the video from (the Cloudflare Worker when set up, else raw GitHub)."""
    name = os.path.basename(path)
    base = os.environ.get("WORKER_URL", "").rstrip("/")
    if base:
        return f"{base}/v/{name}"
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{path.replace(os.sep, '/')}"


def _wait_public(url: str, tries: int = 12) -> bool:
    """The video is committed to the repo; wait until the public address actually serves it."""
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1", **UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status in (200, 206):
                    return True
        except Exception:
            pass
        time.sleep(5)
    return False


def _drop_reel_file(reel: dict) -> None:
    path = reel.get("path", "")
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    reel["path"] = ""


def handle_reel_tap(action: str, item_id: str, item: dict, tap_id: str, chat_id, message_id) -> bool:
    """v = make a Reel from the draft, pr = post the Reel, dr = discard it."""
    reel = item.setdefault("reel", {})

    if action == "v":
        if reel.get("status") == "posted":
            tg.answer_tap(tap_id, "This Reel is already posted.")
            return False
        tg.answer_tap(tap_id, "Making the Reel - about a minute...")
        deps.ensure_pillow()
        import reel_maker
        try:
            path = reel_maker.make_reel(item_id, item["title"], item["caption"], item["image"],
                                        item.get("src_image", ""))
        except Exception as e:
            print(f"[ERROR] Reel render failed: {e}")
            tg.send_text(f"⚠️ I couldn't make the Reel: {str(e)[:250]}")
            return False
        reel_request.send_preview(item_id, item, path, old_message_id=reel.get("message_id"),
                                  seconds=reel_maker.LAST["seconds"], template=reel_maker.LAST["template"])
        return True

    if action == "hd":
        path = reel.get("path", "")
        if not path or not os.path.exists(path):
            tg.answer_tap(tap_id, "This Reel file is gone - make it again.")
            return False
        tg.answer_tap(tap_id, "Sending the HD file...")
        size_mb = os.path.getsize(path) / 1048576
        sent = tg.send_document(path, f"🎬 {item['title'][:200]}\n\nHD file ({size_mb:.1f} MB). The caption follows "
                                      "in the next message - long-press to copy.",
                                filename=f"cinemawoods-{item_id}.mp4")
        if not sent:
            tg.send_text("⚠️ Telegram would not take the HD file. Tap Download HD again in a minute.")
            return False
        tg.send_text(item["caption"])
        reel["downloads"] = reel.get("downloads", 0) + 1
        return True

    if action == "dr":
        _drop_reel_file(reel)
        reel["status"] = "discarded"
        tg.answer_tap(tap_id, "Reel discarded.")
        tg.set_status(chat_id, message_id, "🗑 Reel discarded")
        return True

    # action == "pr"
    if reel.get("status") == "posted":
        tg.answer_tap(tap_id, "Already posted.")
        return False
    path = reel.get("path", "")
    if not path or not os.path.exists(path):
        tg.answer_tap(tap_id, "This Reel file is gone - tap Make Reel again.")
        return False

    tg.answer_tap(tap_id, "Posting the Reel...")
    url = _reel_url(path)
    print(f"Posting Reel: {item['title']} -> {url}")
    done = reel.setdefault("posted", {})
    errors = []
    if not _wait_public(url):
        errors.append("The video is not reachable at its public address yet "
                      f"({url.split('/')[2]}). If you use the Cloudflare Worker, redeploy the newest worker.js.")
    else:
        if "instagram" not in done:
            try:
                done["instagram"] = post_meta.post_reel_to_instagram(url, item["caption"])
                print("  [OK] Instagram Reel")
            except Exception as e:
                errors.append(f"Instagram Reel: {str(e)[:300]}")
        if "facebook" not in done:
            try:
                done["facebook"] = post_meta.post_reel_to_facebook(url, item["caption"])
                print("  [OK] Facebook Reel")
            except Exception as e:
                errors.append(f"Facebook Reel: {str(e)[:300]}")

    if errors:
        reel["status"] = "failed"
        for err in errors:
            print(f"  [ERROR] {err}")
        tg.send_text(f"⚠️ Reel posting problem for: {item['title']}\n\n" + "\n".join(errors)
                     + "\n\nTap Post Reel again to retry the part that failed.")
        return True

    reel["status"] = "posted"
    _drop_reel_file(reel)
    tg.set_status(chat_id, message_id, "✅ Reel posted to Instagram + Facebook")
    return True


def handle_tap(tap: dict, store: dict) -> bool:
    """Handles one button tap. Returns True if pending.json changed."""
    message = tap.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    tap_id = tap.get("id", "")

    # Only taps from your own chat count.
    if str(chat_id) != str(config.TELEGRAM_CHAT_ID):
        print("[WARN] Ignoring a button tap from a different chat.")
        return False

    data = tap.get("data", "")
    if ":" not in data:  # status labels use callback_data "noop"
        tg.answer_tap(tap_id)
        return False

    action, item_id = data.split(":", 1)
    item = store["items"].get(item_id)
    if not item:
        tg.answer_tap(tap_id, "This draft has expired.")
        return False

    if action in ("v", "pr", "dr", "hd"):
        return handle_reel_tap(action, item_id, item, tap_id, chat_id, message_id)

    if action in ("ai", "tc"):
        tg.answer_tap(tap_id, "Building the post...")
        return _apply_quick(item_id, item, action)

    if item["status"] == "posted":
        tg.answer_tap(tap_id, "Already posted.")
        tg.set_status(chat_id, message_id, "✅ Posted", reel_for=item_id)
        return False

    if action == "r":
        item["status"] = "rejected"
        tg.answer_tap(tap_id, "Rejected.")
        tg.set_status(chat_id, message_id, "❌ Rejected")
        print(f"Rejected: {item['title']}")
        return True

    if action != "a":
        tg.answer_tap(tap_id)
        return False

    if not item.get("image") or not os.path.exists(item["image"]):
        tg.answer_tap(tap_id, "This draft has no picture yet.")
        tg.send_text("This story has no picture yet. Reply to the story message with the picture you want.")
        return False

    tg.answer_tap(tap_id, "Posting...")
    print(f"Approved: {item['title']}")
    tg.set_buttons(chat_id, message_id, [[{"text": "⏳ Posting... (tap again if nothing happens)", "callback_data": f"a:{item_id}"}]])

    done = item.setdefault("posted", {})
    errors = []
    urls = [u for u in _image_urls(item) if _wait_public_image(u)]
    print(f"  Reachable picture addresses: {[u.split('/')[2] for u in urls] or 'none'}")
    if not urls:
        urls = _image_urls(item)  # try anyway; the error text will say what Instagram saw

    slides, slide_paths = _carousel_slides(item)
    if slides:
        print(f"  Carousel: the card + {len(slides) - 1} original picture(s)")

    if "facebook" not in done:
        try:
            if slides:
                done["facebook"] = post_meta.post_carousel_to_facebook(slides, slide_paths, post_meta.facebook_caption(item["caption"]))
            else:
                done["facebook"] = post_meta.post_to_facebook(urls, post_meta.facebook_caption(item["caption"]), local_path=item["image"],
                                                              alt_text=post_meta.alt_text_for(item.get("headline") or item["title"]))
            print("  [OK] Facebook")
        except Exception as e:
            errors.append(f"Facebook: {str(e)[:350]}")
    if "instagram" not in done:
        try:
            if slides:
                done["instagram"] = post_meta.post_carousel_to_instagram(slides, item["caption"])
            else:
                done["instagram"] = post_meta.post_to_instagram(urls, item["caption"], alt_text=post_meta.alt_text_for(item.get("headline") or item["title"]))
            print("  [OK] Instagram")
        except Exception as e:
            errors.append(f"Instagram: {str(e)[:450]}")

    if post_meta.threads_configured() and "threads" not in done:
        try:
            from caption_gen import threads_text
            text = item.get("threads_text") or threads_text(item.get("headline") or item["title"], item["caption"])
            from caption_gen import one_hashtag
            text = one_hashtag(text, item.get("headline") or item["title"], item["caption"])   # one hashtag only
            item["threads_text"] = text
            if slides:
                try:
                    done["threads"] = post_meta.post_carousel_to_threads(slides, text)
                except Exception as ce:
                    print(f"  [Threads] carousel failed ({str(ce)[:150]}); posting the card alone")
                    done["threads"] = post_meta.post_to_threads(urls, text)
            else:
                done["threads"] = post_meta.post_to_threads(urls, text)
            print("  [OK] Threads")
        except Exception as e:
            errors.append(f"Threads: {str(e)[:350]}")

    if errors:
        item["status"] = "failed"
        for err in errors:
            print(f"  [ERROR] {err}")
        ok_parts = [n.title() for n in done]
        tg.send_text(
            f"⚠️ Posting problem for: {item.get('headline') or item['title']}\n\n"
            + ("Already posted to: " + ", ".join(ok_parts) + "\n\n" if ok_parts else "")
            + "\n".join(errors)
            + "\n\nTap Retry posting under the draft (only the part that failed is retried)."
        )
        tg.set_retry(chat_id, message_id, item_id)
        return True

    item["status"] = "posted"
    where = "Facebook + Instagram" + (" + Threads" if "threads" in done else "")
    tg.set_status(chat_id, message_id, f"✅ Posted to {where}", reel_for=item_id)
    return True


def _photo_file_id(message: dict):
    """File id of an image you sent: a normal photo (largest size) or an image sent as a file."""
    if message.get("photo"):
        return message["photo"][-1]["file_id"]
    doc = message.get("document") or {}
    if str(doc.get("mime_type", "")).startswith("image/"):
        return doc.get("file_id")
    return None


def _threads_preview(item: dict) -> str:
    """The short Threads version of the post, written now so you can read it before approving
    (it is saved with the draft and posted exactly as shown)."""
    if not post_meta.threads_configured():
        return ""
    try:
        if not item.get("threads_text"):
            from caption_gen import threads_text
            item["threads_text"] = threads_text(item.get("headline") or item["title"], item["caption"])
        from caption_gen import one_hashtag
        item["threads_text"] = one_hashtag(item["threads_text"], item.get("headline") or item["title"], item["caption"])
        return item["threads_text"]
    except Exception as e:
        print(f"[WARN] Could not prepare the Threads text ({type(e).__name__}); it will be written when you approve.")
        return ""


def _finish_draft(item_id: str, item: dict, out_path: str, src_path: str = "", note: str = "Your picture") -> bool:
    """Sends the finished card + caption for approval and retires the earlier message of this story."""
    old_message_id = item.get("message_id")
    item["image"] = out_path.replace(os.sep, "/")
    if src_path:
        item["src_image"] = src_path.replace(os.sep, "/")
    threads = _threads_preview(item)
    new_message_id = tg.send_draft(out_path, item_id, item["caption"], note, item["link"], threads)
    if not new_message_id:
        tg.send_text(f"The post was ready but Telegram would not take it ({tg.LAST_ERROR or 'no reason given'}). Please send the picture again.")
        return False
    item["message_id"] = new_message_id
    if old_message_id:
        tg.set_status(config.TELEGRAM_CHAT_ID, old_message_id, "🖼 Picture added - post is below ⬇")
    item["status"] = "pending"
    print(f"Post card built for: {item.get('headline') or item['title']}")
    return True


def _apply_image(item_id: str, item: dict, file_id: str, reply_text: str = "", extra_ids=None) -> bool:
    """Builds the post card around the picture you replied with.
    Start your reply's caption with  poster:  to keep the picture completely untouched."""
    if item["status"] in ("posted", "rejected"):
        tg.send_text(f"That story is already {item['status']}, so the picture was not used.")
        return False

    data = tg.download_file(file_id)
    if not data:
        tg.send_text("Could not download that image from Telegram. Please send it again.")
        return False

    deps.ensure_pillow()
    from graphic_gen import OUT_DIR, make_original_card, make_photo_card, save_source_copy

    os.makedirs(OUT_DIR, exist_ok=True)
    raw_path = os.path.join(OUT_DIR, f"{item_id}-src.bin")
    with open(raw_path, "wb") as f:
        f.write(data)
    out_path = os.path.join(OUT_DIR, f"{item_id}-p{int(time.time()) % 100000}.jpg")
    untouched = bool(tips.POSTER_PREFIX_RE.match(reply_text or ""))
    headline = item.get("headline") or item["title"]
    try:
        if untouched:
            make_original_card(raw_path, out_path)
        else:
            make_photo_card(headline, raw_path, out_path, summary=tips._card_summary(item.get("caption", ""), headline))
        src = save_source_copy(raw_path, os.path.join(OUT_DIR, f"{item_id}-src.jpg"))
        extras = meme_request.make_extras(item_id, extra_ids) if extra_ids else []
        if extras:
            from graphic_gen import add_swipe_hint
            add_swipe_hint(out_path)
            item["extra_images"] = extras
    except Exception as e:
        tg.send_text(f"Could not use that image ({type(e).__name__}). Please send a JPG or PNG.")
        return False
    finally:
        try:
            os.remove(raw_path)
        except OSError:
            pass
    note = "Picture untouched" if untouched else "Your picture"
    if item.get("extra_images"):
        note += f" · carousel: card + {len(item['extra_images'])} photo(s)"
    return _finish_draft(item_id, item, out_path, src, note)


def _apply_quick(item_id: str, item: dict, kind: str) -> bool:
    """Quick buttons on a news message: ai = the article's own picture, tc = a text card."""
    if item["status"] in ("posted", "rejected"):
        return False
    deps.ensure_pillow()
    import image_fetch
    from graphic_gen import OUT_DIR, make_headline_card, make_photo_card, save_source_copy

    os.makedirs(OUT_DIR, exist_ok=True)
    headline = item.get("headline") or item["title"]
    out_path = os.path.join(OUT_DIR, f"{item_id}-p{int(time.time()) % 100000}.jpg")
    src = ""
    if kind == "ai":
        lead = os.path.join(OUT_DIR, f"{item_id}-lead.tmp.jpg")
        if item.get("article_image") and image_fetch.save_image_url(item["article_image"], lead):
            try:
                make_photo_card(headline, lead, out_path, summary=tips._card_summary(item.get("caption", ""), headline))
                src = save_source_copy(lead, os.path.join(OUT_DIR, f"{item_id}-src.jpg"))
            finally:
                if os.path.exists(lead):
                    os.remove(lead)
            return _finish_draft(item_id, item, out_path, src, "Article picture")
        tg.send_text("I couldn't download the article's picture. Reply with your own picture, or tap Text card.")
        return False
    make_headline_card(headline, item.get("source", ""), out_path=out_path)
    return _finish_draft(item_id, item, out_path, "", "Text card")


def _restyle_news(item_id: str, item: dict, kind: str, style: str, message: dict, store: dict, file_ids: list) -> bool:
    """Builds a meme or update card from a news draft's own text and your photo(s); the draft is replaced by the new one."""
    head = item.get("headline") or item.get("title") or ""
    caption = item.get("caption") or ""
    if kind == "meme":
        written = meme_request.write_from_text(head, caption)
        if not written:
            tg.send_text("I couldn't write the meme text for that story just now (Gemini is busy). Please send the photo "
                         "again as a reply in a minute, or reply with no caption for the normal post.")
            return False
        top, bottom, desc = written
        text = ("meme: " + style if style else "meme:") + "\n" + top + "\n---\n" + bottom + "\n---\n" + desc
        msg = dict(message, text=text, caption=text)
        msg.pop("reply_to_message", None)
        changed = meme_request.handle_meme_request(msg, store, file_ids)
    else:
        fields = update_request.write_from_text(head, caption)
        if not fields:
            tg.send_text("I couldn't write the update card for that story just now (Gemini is busy). Please send the photo "
                         "again as a reply in a minute, or reply with no caption for the normal post.")
            return False
        text = update_request.as_message(fields)
        msg = dict(message, text=text, caption=text)
        msg.pop("reply_to_message", None)
        changed = update_request.handle_update_request(msg, store, file_ids[:1])
    if changed:
        store["items"].pop(item_id, None)
    return changed


def _post_from_shot(message: dict, store: dict, file_id: str, brief_txt: str = "", carousel: bool = False) -> bool:
    """`post` + screenshot: writes the post from the screenshot, then builds the card around the picture cut out of the
    same screenshot (falls back to waiting for a photo)."""
    plain = dict(message, _brief=brief_txt)
    plain["caption"] = plain["text"] = ""
    before = set(store["items"])
    changed = tips.handle_tip(plain, store, file_id)
    new = [k for k in store["items"] if k not in before and store["items"][k].get("status") == "awaiting_image"]
    if not new:
        return changed
    pic = ""
    try:
        data = tg.download_file(file_id)
        pic = update_request.shot_pic(data) if data else ""
    except Exception as e:
        print(f"[WARN] Picture from screenshot failed ({type(e).__name__})")
    if pic:
        tg.send_text("I cut the picture out of your screenshot (Instagram's icons removed) and I'm building the post card now. "
                     "To use a better picture, reply to the finished draft with it.")
        _apply_image(new[0], store["items"][new[0]], "file:" + pic, "")
        return True
    store["open_req"] = {"kind": "post", "item_id": new[0], "ts": time.time(), "carousel": carousel}
    if carousel:
        tg.send_text("Carousel post: now REPLY TO THIS MESSAGE with the picture(s) as one album - the first becomes the card, "
                     "and all of them follow as swipe photos.")
    return True


def _handle_ig_link(message: dict, store: dict, parsed: tuple) -> bool:
    """`update|meme|post <Instagram link>`: reads the post (caption + picture) and builds the draft with no screenshots."""
    kind, style, code, url_user, hints, brief_txt = parsed
    info, note = ig_link.fetch(code, url_user, hints)
    if not info:
        store["open_req"] = {"kind": "ig_shot", "type": kind, "brief": brief_txt, "style": style, "ts": time.time(),
                             "carousel": bool(message.get("_carousel"))}
        tg.send_text("\u26a0\ufe0f I could not read that Instagram post: " + note + ".\n\n"
                     "No problem: send a SCREENSHOT of the post now (photo only, no caption) and I'll continue as a "
                     + kind.upper() + (" with your brief" if brief_txt else "") + ".")
        return False
    if not info["caption"]:
        tg.send_text(f"I found @{info['username']}'s post but it has no caption text to write from. "
                     "Send it as a screenshot with the word " + kind + " instead.")
        return False
    ids = ["url:" + u for u in info["images"]]
    print(f"Instagram link: @{info['username']} {code} -> {kind}, {len(ids)} picture(s)")
    if not ids:
        tg.send_text("I read the caption, but the post has no picture I can download (Instagram hides it for some reels with "
                     "licensed music). I'll write the text now; then send the picture as ONE photo with no caption.")
    elif info["video"]:
        tg.send_text("That post is a video, so I'm using its cover frame as the picture.")
    story = ig_link.story_text(info, brief_txt)
    if kind == "update":
        fields = update_request.write_from_text("", story)
        if not fields:
            tg.send_text("I couldn't write the update card just now (Gemini is busy). Please send the link again in a minute.")
            return False
        text = update_request.as_message(fields)
        msg = dict(message, text=text, caption=text)
        return update_request.handle_update_request(msg, store, ids[:1])
    if kind == "meme":
        written = meme_request.write_from_text("", story)
        if not written:
            tg.send_text("I couldn't write the meme text just now (Gemini is busy). Please send the link again in a minute.")
            return False
        top, bottom, desc = written
        text = ("meme: " + style if style else "meme:") + "\n" + top + "\n---\n" + bottom + "\n---\n" + desc
        msg = dict(message, text=text, caption=text)
        return meme_request.handle_meme_request(msg, store, ids[:4])
    import brief as _brief
    _tip = "!" + info["caption"] + _brief.block(brief_txt)
    plain = dict(message, text=_tip, caption=_tip)
    before = set(store["items"])
    changed = tips.handle_tip(plain, store, None)
    new = [k for k in store["items"] if k not in before and store["items"][k].get("status") == "awaiting_image"]
    if not new:
        return changed
    if ids:
        return _apply_image(new[0], store["items"][new[0]], ids[0], "",
                            extra_ids=ids if message.get("_carousel") and len(ids) > 1 else None) or True
    store["open_req"] = {"kind": "post", "item_id": new[0], "ts": time.time(), "carousel": bool(message.get("_carousel"))}
    return True


def handle_message(message: dict, store: dict) -> bool:
    """Your messages: a reply with an image to a draft's picture swaps in that poster;
    anything else is a new story tip (see tips.py). Returns True if pending.json changed."""
    if str((message.get("chat") or {}).get("id")) != str(config.TELEGRAM_CHAT_ID):
        return False
    file_id = _photo_file_id(message)
    file_ids = message.get("_file_ids") or ([file_id] if file_id else [])
    text = (message.get("text") or message.get("caption") or "")
    new_text, carousel = meme_request.split_flag(text)
    if carousel:
        message = dict(message, _carousel=True)
        if new_text != text:
            key = "text" if message.get("text") else "caption"
            message[key] = new_text
            text = new_text

    if not message.get("reply_to_message") and not file_ids:
        _igp = ig_link.parse(text)
        if _igp:
            return _handle_ig_link(message, store, _igp)

    if ott_post.is_request(text) and not message.get("reply_to_message"):
        # weekly OTT CAROUSEL: cover + one slide per film (album of posters + a caption that starts with  ottpost: )
        return ott_post.handle(message, store, file_ids)
    if reel_request.is_reel_request(text) and not message.get("reply_to_message"):
        return reel_request.handle_reel_request(message, store, file_ids)
    if meme_request.is_meme_request(text) and not message.get("reply_to_message"):
        _mb = bool(re.match(r"(?is)^\s*/?meme(?:@\w+)?\s*(?:\w+\s*)?[:\-]?\s*(?:brief|focus)\s*[:\-]", text))
        if file_ids and (_mb or not meme_request.parse(text)[1]):
            # just the word "meme" (optionally  brief: ...) with a screenshot: write the meme text first, the photos come next
            return meme_request.handle_meme_screenshot(message, store, file_ids[0], brief.split(text)[1] if _mb else "")
        return meme_request.handle_meme_request(message, store, file_ids)
    if update_request.is_update_request(text) and not message.get("reply_to_message") and (file_ids or "---" in text):
        # UPDATE card (news card with 4 pointers): `update:` + one photo, or `update` + a screenshot
        _ub = bool(re.match(r"(?is)^\s*/?update(?:@\w+)?\s*[:\-]?\s*(?:brief|focus)\s*[:\-]", text))
        _rest, _b = brief.split(text) if _ub else (text, "")
        if file_ids and not update_request.parse(_rest)["headline"]:
            return update_request.handle_update_screenshot(message, store, file_ids[0], _b)
        return update_request.handle_update_request(message, store, file_ids)
    if file_ids and re.match(r"(?is)^\s*post\s*:\s*\S", text) and not message.get("reply_to_message"):
        # `post: your description` + photo(s): same as a photo with a caption (the explicit name for the photo post)
        text = re.sub(r"(?is)^\s*post\s*:\s*", "", text, count=1)
        message = dict(message, text=text, caption=text)
    if not file_ids and re.match(r"(?is)^\s*post\s*:\s*\S", text) and not message.get("reply_to_message"):
        # `post: text` sent WITHOUT a photo (a long text does not fit Telegram's 1024-character caption):
        # keep it and wait for the picture
        store["open_req"] = {"kind": "post_text", "text": re.sub(r"(?is)^\s*post\s*:\s*", "", text, count=1).strip(),
                             "ts": time.time(), "carousel": bool(message.get("_carousel"))}
        tg.send_text("📝 Post text saved. Now REPLY TO THIS MESSAGE with the picture as ONE photo, no caption" +
                     (" (several photos as one album for a carousel)." if message.get("_carousel") else "."))
        return True
    _post_rest, _post_brief = brief.split(re.sub(r"(?i)^\s*post\s*[:\-]?\s*", "", text, count=1)) if re.match(r"(?i)^\s*post\b", text) else (None, "")
    if file_ids and _post_rest == "" and not message.get("reply_to_message"):
        # just the word "post" (optionally  brief: ...) with a screenshot: write the post from it, the picture comes next
        return _post_from_shot(message, store, file_ids[0], _post_brief, bool(message.get("_carousel")))
    _replied = (message.get("reply_to_message") or {}).get("message_id")
    _reply_to_draft = bool(_replied) and any(v.get("message_id") == _replied for v in store["items"].values())
    if file_ids and not text.strip() and not _reply_to_draft:
        req = store.get("open_req") or {}
        # A waiting text (update / meme / post) takes ONLY a photo sent as a REPLY to its message; a fresh photo starts a
        # new post instead, so an old request can never grab the next post's picture. The one exception is the
        # screenshot the bot just asked for after it could not read an Instagram link (valid for 15 minutes).
        if req and not message.get("reply_to_message"):
            if not (req.get("kind") == "ig_shot" and time.time() - req.get("ts", 0) < 900):
                print(f"Dropped the stale open request ({req.get('kind')}): a new photo arrived that is not a reply")
                store.pop("open_req", None)
                req = {}
        if req.get("kind") == "ig_shot" and time.time() - req.get("ts", 0) < 900:
            store.pop("open_req", None)
            if req["type"] == "update":
                return update_request.handle_update_screenshot(message, store, file_ids[0], req.get("brief", ""))
            if req["type"] == "meme":
                return meme_request.handle_meme_screenshot(dict(message, **({"_carousel": True} if req.get("carousel") else {})),
                                                           store, file_ids[0], req.get("brief", ""))
            return _post_from_shot(message, store, file_ids[0], req.get("brief", ""), bool(req.get("carousel")))
        if req.get("kind") == "post_text" and time.time() - req.get("ts", 0) < meme_request.OPEN_TTL:
            store.pop("open_req", None)
            ids = file_ids if req.get("carousel") else file_ids[:1]
            return tips.handle_tip(dict(message, _file_ids=ids, text=req["text"], caption=req["text"],
                                        **({"_carousel": True} if req.get("carousel") else {})), store, ids[0])
        if meme_request.open_meme(store):
            return meme_request.build_from_open(message, store, file_ids)
        if update_request.open_update(store):
            return update_request.build_from_open(message, store, file_ids)
        if req.get("kind") == "post" and time.time() - req.get("ts", 0) < meme_request.OPEN_TTL \
                and (len(file_ids) == 1 or req.get("carousel")) and req.get("item_id") in store["items"]:
            item = store["items"][req["item_id"]]
            if item.get("status") == "awaiting_image":
                store.pop("open_req", None)
                _apply_image(req["item_id"], item, file_ids[0], "", extra_ids=file_ids if req.get("carousel") else None)
                return True
    if message.get("_carousel") and file_ids and text.strip() and not message.get("reply_to_message"):
        # post+photo with a description: card from the first picture, then all your pictures as swipe photos
        clean = re.sub(r"(?i)^\s*/?post\s*[:\-]\s*", "", text, count=1).strip()
        return tips.handle_tip(dict(message, _file_ids=file_ids, text=clean, caption=clean), store, file_ids[0])
    # a reply with  meme  /  update  (+ photo) to a news draft that waits for its picture: build that card style from the
    # story's own text instead of the plain post style
    _rq = re.match(r"(?is)^\s*(meme|update)\b\s*[:\-]?\s*(classic|brand|royal|studio|logo|forest|warm|logoexact)?\s*$", text or "")
    if _rq and file_ids and _replied:
        _iid, _it = next(((k, v) for k, v in store["items"].items() if v.get("message_id") == _replied), (None, None))
        if _it and _it.get("status") == "awaiting_image":
            return _restyle_news(_iid, _it, _rq.group(1).lower(), (_rq.group(2) or "").lower(), message, store, file_ids)
    if len(file_ids) > 1:
        tg.send_text("For several photos, start the caption with  reel:  and I'll make a Reel from them. "
                     "(A single photo with a description becomes a normal post.)")
        return False

    replied = (message.get("reply_to_message") or {}).get("message_id")
    item_id, item = next(
        ((k, v) for k, v in store["items"].items() if replied and v.get("message_id") == replied),
        (None, None),
    )
    if item and file_id:
        return _apply_image(item_id, item, file_id, text)
    if item:
        return False  # a text reply to a draft is not a tip
    if file_id and not (text or "").strip() and not message.get("reply_to_message"):
        # a bare screenshot (no words): same as  post  + screenshot - write the post AND build the card from the picture
        # cut out of the screenshot, instead of waiting for a separate photo
        return _post_from_shot(message, store, file_id, "", bool(message.get("_carousel")))
    return tips.handle_tip(message, store, file_id)


# The worker's queue lives in Cloudflare KV, whose list() answer is cached for about 60s where it is read.
# So the rest of an album often only shows up after that cache refreshes: always wait past it.
ALBUM_QUIET = 10      # seconds without a new album photo before the album counts as complete
ALBUM_MIN_WAIT = 70   # always wait at least this long once an album shows up (> KV's 60s list cache)
ALBUM_MAX_WAIT = 120  # never wait longer than this


def _merge_albums(messages: list) -> list:
    """Photos sent together arrive as separate messages sharing a media_group_id; make them one message,
    keeping the photos in the order you sent them (Reel posters are matched to film lines by this order)."""
    out, groups = [], {}
    for m in sorted(messages, key=lambda x: x.get("message_id", 0)):
        gid = m.get("media_group_id")
        if not gid:
            out.append(m)
            continue
        merged = groups.get(gid)
        if merged is None:
            merged = dict(m)
            merged["_file_ids"] = []
            groups[gid] = merged
            out.append(merged)
        fid = _photo_file_id(m)
        if fid:
            merged["_file_ids"].append(fid)
        if (m.get("caption") or "").strip() and not (merged.get("caption") or "").strip():
            merged["caption"] = m["caption"]
    return out


def _skip_late_album_parts(messages: list, store: dict) -> list:
    """Photos of an album that was already handled (they reached the queue very late) are not treated as a new
    tip; you get a note instead. Albums handled now are remembered for a day."""
    done = store.setdefault("albums_done", {})
    now = time.time()
    for gid in [g for g, ts in done.items() if now - ts > 86400]:
        del done[gid]
    keep = []
    for m in messages:
        gid = m.get("media_group_id")
        if gid and gid in done:
            n = len(m.get("_file_ids") or [])
            tg.send_text(f"⚠️ {n} photo(s) from your last album arrived too late to be used. "
                         "If the Reel is missing posters, send the album again.")
            continue
        if gid:
            done[gid] = now
        keep.append(m)
    return keep


def _drain_worker_queue() -> list:
    """Updates the Cloudflare worker kept for us (see cloudflare/worker.js)."""
    base = os.environ.get("WORKER_URL", "").rstrip("/")
    secret = os.environ.get("WORKER_SECRET", "")
    if not base:
        return []
    try:
        req = urllib.request.Request(base + "/queue", data=b"", method="POST",
                                     headers={"X-Queue-Secret": secret, **UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8")).get("updates", [])
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:160].replace("\n", " ")
        why = "the WORKER_SECRET GitHub secret does not match QUEUE_SECRET in the Worker" if e.code == 403 \
            and "forbidden" in body.lower() else body
        QUEUE_ERRORS.append(f"HTTP {e.code}: {why}")
        print(f"[WARN] Could not read the worker queue: HTTP {e.code} {body}")
        return []
    except Exception as e:
        QUEUE_ERRORS.append(type(e).__name__)
        print(f"[WARN] Could not read the worker queue: {type(e).__name__}")
        return []


def collect_updates(store: dict) -> dict:
    """Instant mode: the tap that started this run + anything queued by the worker.
    Classic mode (no worker set up): read Telegram directly."""
    raw = os.environ.get("TELEGRAM_UPDATE", "").strip()
    instant = bool(raw) or bool(os.environ.get("WORKER_URL"))
    if not instant:
        return tg.get_updates()

    updates = []
    if raw:
        try:
            updates.append(json.loads(raw))
        except ValueError:
            print("[WARN] Could not read the update that started this run.")
    updates += _drain_worker_queue()
    if any((u.get("message") or {}).get("media_group_id") for u in updates):
        # The other photos of the album arrive as separate updates, and the worker's queue can take several
        # seconds to show them. Keep collecting until no new album photo has turned up for ALBUM_QUIET seconds.
        seen = {u.get("update_id") for u in updates}
        start = last_new = time.time()
        while time.time() - start < ALBUM_MAX_WAIT:
            time.sleep(5)
            new = [u for u in _drain_worker_queue() if u.get("update_id") not in seen]
            if new:
                updates += new
                seen.update(u.get("update_id") for u in new)
                if any((u.get("message") or {}).get("media_group_id") for u in new):
                    last_new = time.time()
            now = time.time()
            if now - last_new >= ALBUM_QUIET and now - start >= ALBUM_MIN_WAIT:
                break
        n = sum(1 for u in updates if (u.get("message") or {}).get("media_group_id"))
        print(f"Album: collected {n} photo(s) in {time.time() - start:.0f}s")
        if QUEUE_ERRORS:
            tg.send_text("⚠️ I couldn't read the Worker's queue, so only the first photo of your album reached me "
                         f"({QUEUE_ERRORS[-1]}). Please forward this to fix the setup.")

    done = set(store.get("done_updates", []))
    fresh, seen = [], set()
    for u in sorted(updates, key=lambda x: x.get("update_id", 0)):
        uid = u.get("update_id")
        if uid in done or uid in seen:
            continue
        seen.add(uid)
        fresh.append(u)
    store["done_updates"] = (list(done) + [u.get("update_id") for u in fresh])[-300:]
    return {
        "taps": [u["callback_query"] for u in fresh if "callback_query" in u],
        "messages": [u["message"] for u in fresh if "message" in u],
    }


def main():
    if not tg.is_configured():
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set - nothing to do.")
        return

    store = pending.load()
    updates = collect_updates(store)
    taps, messages = updates["taps"], _merge_albums(updates["messages"])
    messages = _skip_late_album_parts(messages, store)
    if not taps and not messages:
        print("No button taps or messages waiting.")
        pending.save(store)  # keeps the processed-update list current
        return

    changed = True  # the processed-update list changed
    try:
        for message in messages:
            try:
                changed = handle_message(message, store) or changed
            except Exception as e:
                print(f"[ERROR] Could not handle a message: {type(e).__name__}: {str(e)[:200]}")
                try:
                    tg.send_text(f"⚠️ I hit an error handling that message ({type(e).__name__}: {str(e)[:150]}). "
                                 "Please send it again; if it repeats, check the Actions log for 'approvals'.")
                except Exception:
                    pass
        for tap in taps:
            try:
                changed = handle_tap(tap, store) or changed
            except Exception as e:
                print(f"[ERROR] Could not handle a tap: {type(e).__name__}: {str(e)[:200]}")
    finally:
        if changed:
            pending.save(store)


if __name__ == "__main__":
    main()
