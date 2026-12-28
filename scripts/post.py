#!/usr/bin/env python3
"""Queue-based X posting script, run by GitHub Actions on a schedule.

Determines the current slot from JST time, looks for
queue/YYYY-MM-DD-<slot>.txt, posts its contents to X, then moves the
file to posted/. If a matching .png exists alongside the .txt, it is
uploaded and attached to the post (falls back to text-only if the
media upload fails). Missing queue file = skip quietly (exit 0).

Slots (JST): morning 08-11 / noon 12-14 / afternoon 15-17 / evening 18-20 / night 21-23
The workflow fires every ~20 minutes inside these windows; the first
run that finds the slot's queue file posts it (the file is then moved
to posted/, so later runs in the same window do nothing).
"""
import datetime
import json
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request

import tweepy

JST = datetime.timezone(datetime.timedelta(hours=9))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def current_slot(now):
    h = now.hour
    # Windows are wide so a trigger (poke/cron) delayed by up to ~1-3h still
    # lands in the right slot. Each slot's queue file is posted once, then moved.
    if 8 <= h <= 11:
        return "morning"
    if 12 <= h <= 14:
        return "noon"
    if 15 <= h <= 17:
        return "afternoon"
    if 18 <= h <= 20:
        return "evening"
    if 21 <= h <= 23:
        return "night"
    return None


def notify_chatwork(message):
    """Send a message to Chatwork; never raise (notification is best-effort)."""
    token = os.environ.get("CHATWORK_API_TOKEN")
    room = os.environ.get("CHATWORK_ROOM_ID")
    if not token or not room:
        return
    try:
        req = urllib.request.Request(
            f"https://api.chatwork.com/v2/rooms/{room}/messages",
            # self_unread=1 marks the message unread even for the sender, so the
            # room shows an unread badge (Chatwork otherwise treats messages
            # posted with the owner's own token as already read).
            data=urllib.parse.urlencode({"body": message, "self_unread": 1}).encode(),
            headers={"X-ChatWorkToken": token},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15)
        print("Chatwork notified.")
    except Exception as e:  # noqa: BLE001
        print(f"Chatwork notification failed: {e}", file=sys.stderr)



def upload_video_v2(path, ak, category="tweet_video"):
    """X API v2 のチャンク分割アップロード（/2/media/upload/initialize など）。
    v1.1（tweepy.API.media_upload）は2分を超える動画を投稿で使えないため（2026-12-09 の長尺で 403）。"""
    import time
    import requests
    from requests_oauthlib import OAuth1
    oa = OAuth1(ak["consumer_key"], ak["consumer_secret"], ak["access_token"], ak["access_token_secret"])
    size = os.path.getsize(path)
    r = requests.post("https://api.x.com/2/media/upload/initialize", auth=oa, timeout=60,
                      json={"media_type": "video/mp4", "total_bytes": size, "media_category": category})
    r.raise_for_status()
    mid = r.json()["data"]["id"]
    with open(path, "rb") as f:
        i = 0
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            r = requests.post(f"https://api.x.com/2/media/upload/{mid}/append", auth=oa, timeout=300,
                              data={"segment_index": str(i)}, files={"media": ("chunk", chunk, "application/octet-stream")})
            r.raise_for_status()
            i += 1
    r = requests.post(f"https://api.x.com/2/media/upload/{mid}/finalize", auth=oa, timeout=120)
    r.raise_for_status()
    info = (r.json().get("data") or {}).get("processing_info")
    waited = 0
    while info and info.get("state") in ("pending", "in_progress") and waited < 900:
        sec = int(info.get("check_after_secs", 5))
        time.sleep(sec); waited += sec
        r = requests.get("https://api.x.com/2/media/upload", auth=oa, timeout=60,
                         params={"command": "STATUS", "media_id": mid})
        r.raise_for_status()
        info = (r.json().get("data") or {}).get("processing_info")
    if info and info.get("state") != "succeeded":
        raise RuntimeError(f"動画の処理に失敗: {info}")
    return mid



def post_long_video_fallback(client, text, mp4_path, ak, base):
    """2分を超える動画で投稿がはじかれたときの代わりの出し方（2026-12-10 本人「弾かれても別の方法考えろ」）。
    ① amplify_video で上げ直して投稿 → ② だめなら2分10秒ずつに切ってスレッドで全部出す（どちらも動画は X に直接）。"""
    import subprocess
    import tempfile
    try:
        vid = upload_video_v2(mp4_path, ak, category="amplify_video")
        resp = client.create_tweet(text=text, media_ids=[vid])
        print(f"Posted with amplify_video: {resp.data['id']}")
        return resp, "amplify_video で投稿"
    except Exception as e:  # noqa: BLE001
        print(f"amplify_video also failed: {e}", file=sys.stderr)
    tmp = tempfile.mkdtemp()
    if not shutil.which("ffmpeg"):
        subprocess.run(["sudo", "apt-get", "update", "-qq"], check=False)
        subprocess.run(["sudo", "apt-get", "install", "-y", "-qq", "ffmpeg"], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", mp4_path,
                    "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
                    "-force_key_frames", "expr:gte(t,n_forced*130)",
                    "-c:a", "aac", "-b:a", "128k",
                    "-f", "segment", "-segment_time", "130", "-reset_timestamps", "1",
                    os.path.join(tmp, "part%02d.mp4")], check=True)
    parts = sorted(f for f in os.listdir(tmp) if f.startswith("part"))
    n = len(parts)
    first = None
    prev = None
    for i, f in enumerate(parts, 1):
        vid = upload_video_v2(os.path.join(tmp, f), ak)
        body = (text + f"\n\n（{i}/{n}）") if i == 1 else f"（{i}/{n}）続き"
        if prev is None:
            r = client.create_tweet(text=body, media_ids=[vid])
            first = r
        else:
            r = client.create_tweet(text=body, media_ids=[vid], in_reply_to_tweet_id=prev)
        prev = r.data["id"]
        print(f"Posted part {i}/{n}: {prev}")
    return first, f"{n}本に分けてスレッドで投稿"


def main():
    # 動作確認用：queue/upload-test.mp4 があれば、v2 でアップロードだけして（投稿はしない）消す
    _t = os.path.join(ROOT, "queue", "upload-test.mp4")
    if os.path.exists(_t):
        ak = dict(consumer_key=os.environ["CONSUMER_KEY"], consumer_secret=os.environ["CONSUMER_SECRET"],
                  access_token=os.environ["ACCESS_TOKEN"], access_token_secret=os.environ["ACCESS_TOKEN_SECRET"])
        try:
            vid = upload_video_v2(_t, ak)
            print(f"UPLOAD TEST OK: media_id={vid} (not posted)")
        except Exception as e:  # noqa: BLE001
            print(f"UPLOAD TEST FAILED: {e}", file=sys.stderr)
            try:
                print(getattr(e, "response").text, file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
        os.remove(_t)
        return
    now = datetime.datetime.now(JST)
    slot = os.environ.get("FORCE_SLOT") or current_slot(now)
    if not slot:
        print(f"No slot for hour {now.hour} JST; nothing to do.")
        return

    base = f"{now:%Y-%m-%d}-{slot}"
    # 2026-12-09 本人のOK: 朝の起動が全部飛んだ日（12/8）に朝の投稿が出なかったため、
    # 今の時間帯のファイルが無ければ、同じ日の前の時間帯で出し損ねた投稿を（1本だけ）出す。
    # 2026-12-11: PC 側の起動は force_slot=evening などの枠名を指定して走るため、
    # 枠名の指定なら拾い直しを効かせる（long など枠名以外の指定では効かせない）。
    order = ["morning", "noon", "afternoon", "evening", "night"]
    _fs = os.environ.get("FORCE_SLOT")
    if (not _fs or _fs in order) and not os.path.exists(os.path.join(ROOT, "queue", base + ".txt")):
        for s in order[:order.index(slot)]:
            cand = f"{now:%Y-%m-%d}-{s}"
            if os.path.exists(os.path.join(ROOT, "queue", cand + ".txt")):
                print(f"Catch-up: {cand} was missed; posting it in the {slot} window.")
                base, slot = cand, s
                break
    txt_path = os.path.join(ROOT, "queue", base + ".txt")
    png_path = os.path.join(ROOT, "queue", base + ".png")
    mp4_path = os.path.join(ROOT, "queue", base + ".mp4")  # 2026-12-04: 動画投稿に対応
    # Optional sidecars (2026-11-16):
    #   <base>.reply.txt  -> posted as a self-reply right after the main post
    #                        (used to put the link in the reply instead of the body)
    #   <base>.poll.json  -> {"options": [...], "duration_minutes": 1440} makes it a poll
    reply_path = os.path.join(ROOT, "queue", base + ".reply.txt")
    poll_path = os.path.join(ROOT, "queue", base + ".poll.json")
    # 2026-12-05: 長尺動画は GitHub に置かず、Google ドライブから取りに行く。
    # <base>.drive.txt に、リンクを知っている全員が閲覧できるドライブのファイルIDを1行で書く。
    # 取得やアップロードに失敗したら、文字だけで出さずに止める（次の起動でやり直す）。
    drive_path = os.path.join(ROOT, "queue", base + ".drive.txt")
    from_drive = os.path.exists(drive_path) and os.path.exists(txt_path)
    if from_drive:
        with open(drive_path, encoding="utf-8") as f:
            drive_id = f.read().strip()
        tmp_mp4 = os.path.join("/tmp", base + ".mp4")
        try:
            dl = ("https://drive.usercontent.google.com/download?id="
                  + urllib.parse.quote(drive_id) + "&export=download&confirm=t")
            with urllib.request.urlopen(dl, timeout=900) as r, open(tmp_mp4, "wb") as out:
                shutil.copyfileobj(r, out, 1024 * 1024)
            with open(tmp_mp4, "rb") as f:
                head = f.read(16)
            if b"ftyp" not in head:
                raise RuntimeError("ダウンロードしたファイルがmp4ではない（共有設定を確認）")
            print(f"Downloaded video from Drive ({os.path.getsize(tmp_mp4)} bytes)")
            mp4_path = tmp_mp4
        except Exception as e:  # noqa: BLE001
            print(f"Drive download failed: {e}", file=sys.stderr)
            notify_chatwork(f"[info][title]X自動投稿: 長尺動画の取得に失敗[/title]{base}: {e}[/info]")
            sys.exit(1)

    if not os.path.exists(txt_path):
        print(f"No queued post at queue/{base}.txt; skipping.")
        return

    with open(txt_path, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        print(f"queue/{base}.txt is empty; skipping.")
        return

    # 2026-12-06 本人指示「初回のポストにいれろよ」: 診断リンクは返信ではなく本文に入れる。
    # .reply.txt があれば本文の最後に足し、返信は出さない。
    reply_merged = False
    if os.path.exists(reply_path):
        with open(reply_path, encoding="utf-8") as f:
            _reply_body = f.read().strip()
        if _reply_body:
            text = text + "\n\n" + _reply_body
        reply_merged = True

    auth_kwargs = dict(
        consumer_key=os.environ["CONSUMER_KEY"],
        consumer_secret=os.environ["CONSUMER_SECRET"],
        access_token=os.environ["ACCESS_TOKEN"],
        access_token_secret=os.environ["ACCESS_TOKEN_SECRET"],
    )
    client = tweepy.Client(**auth_kwargs)

    # 2026-12-28: <base>.replyto.txt に自分の投稿のURLを1行で書くと、その投稿への返信として出す。
    # 他人の投稿への自動返信はしない方針なので、@nespe_shacho の投稿のURL以外は受け付けない。
    reply_kwargs = {}
    replyto_path = os.path.join(ROOT, "queue", base + ".replyto.txt")
    if os.path.exists(replyto_path):
        with open(replyto_path, encoding="utf-8") as f:
            _m = re.fullmatch(r"https://x\.com/nespe_shacho/status/(\d+)", f.read().strip())
        if not _m:
            print("replyto is not an own post URL; not posting.", file=sys.stderr)
            sys.exit(1)
        reply_kwargs = {"in_reply_to_tweet_id": _m.group(1)}

    poll = None
    if os.path.exists(poll_path):
        try:
            with open(poll_path, encoding="utf-8") as f:
                pj = json.load(f)
            opts = [str(o)[:25] for o in pj.get("options", [])][:4]
            if len(opts) >= 2:
                poll = {"poll_options": opts,
                        "poll_duration_minutes": int(pj.get("duration_minutes", 1440))}
        except Exception as e:  # noqa: BLE001 - fall back to a normal post
            print(f"Poll spec unreadable, posting without poll: {e}", file=sys.stderr)

    media_ids = None
    if (os.path.exists(mp4_path) or os.path.exists(png_path)) and not poll:
        try:
            auth = tweepy.OAuth1UserHandler(
                auth_kwargs["consumer_key"],
                auth_kwargs["consumer_secret"],
                auth_kwargs["access_token"],
                auth_kwargs["access_token_secret"],
            )
            if os.path.exists(mp4_path):
                vid = upload_video_v2(mp4_path, auth_kwargs)
                print(f"Uploaded video {base}.mp4 via v2 (id={vid})")
                media = type("M", (), {"media_id": vid})()
            else:
                media = tweepy.API(auth).media_upload(png_path)
                print(f"Uploaded media {base}.png (id={media.media_id})")
            media_ids = [media.media_id]
        except Exception as e:  # noqa: BLE001 - fall back to text-only
            print(f"Media upload failed, posting text-only: {e}", file=sys.stderr)
            if from_drive or os.path.exists(mp4_path):
                notify_chatwork(f"[info][title]X自動投稿: 長尺動画のアップロードに失敗[/title]{base}: {e}[/info]")
                sys.exit(1)


    try:
        if poll:
            resp = client.create_tweet(text=text, **poll)
        elif media_ids:
            try:
                resp = client.create_tweet(text=text, media_ids=media_ids)
            except Exception as e1:  # noqa: BLE001
                try:
                    print(f"Post error detail: {getattr(e1, 'response').text}", file=sys.stderr)
                except Exception:  # noqa: BLE001
                    pass
                if os.path.exists(mp4_path) and ("longer than" in str(e1) or "403" in str(e1)):
                    print(f"Long video rejected ({e1}); trying fallbacks", file=sys.stderr)
                    resp, how = post_long_video_fallback(client, text, mp4_path, auth_kwargs, base)
                    notify_chatwork(f"[info][title]X自動投稿: 長尺を代わりの方法で投稿[/title]{base}: {how}[/info]")
                else:
                    raise
        else:
            resp = client.create_tweet(text=text, **reply_kwargs)
    except Exception as e:
        # e.g. duplicate content; archive so we don't retry forever
        print(f"Post failed: {e}", file=sys.stderr)
        shutil.move(txt_path, os.path.join(ROOT, "posted", "FAILED-" + base + ".txt"))
        for ext in (".png", ".mp4", ".reply.txt", ".poll.json", ".replyto.txt"):
            side = os.path.join(ROOT, "queue", base + ext)
            if os.path.exists(side):
                shutil.move(side, os.path.join(ROOT, "posted", "FAILED-" + base + ext))
        notify_chatwork(
            f"[info][title]X自動投稿: 失敗[/title]{base} の投稿に失敗しました。\n"
            f"エラー: {e}\n文面はリポジトリの posted/FAILED-{base}.txt に退避しています。[/info]"
        )
        sys.exit(1)

    tweet_id = resp.data["id"]
    url = f"https://x.com/nespe_shacho/status/{tweet_id}"
    print(f"Posted {base}: {url}")

    reply_note = ""
    if os.path.exists(reply_path) and not reply_merged:
        with open(reply_path, encoding="utf-8") as f:
            reply_text = f.read().strip()
        if reply_text:
            try:
                r2 = client.create_tweet(text=reply_text, in_reply_to_tweet_id=tweet_id)
                print(f"Replied with link: https://x.com/nespe_shacho/status/{r2.data['id']}")
                reply_note = "\n(リンクは返信に投稿済み)"
            except Exception as e:  # noqa: BLE001 - main post is out; just report
                print(f"Reply failed: {e}", file=sys.stderr)
                reply_note = f"\n※リンクの返信に失敗: {e}"
    slot_names = {"morning": "朝・用語解説", "noon": "昼・ITニュース",
                  "afternoon": "15時・RackShare", "evening": "18時・年収診断", "night": "夜・キャリア"}
    notify_chatwork(
        f"[info][title]X自動投稿: 完了 ({slot_names.get(slot, slot)})[/title]"
        f"{text[:60]}{'…' if len(text) > 60 else ''}\n{url}{reply_note}[/info]"
    )
    shutil.move(txt_path, os.path.join(ROOT, "posted", base + ".txt"))
    for ext in (".png", ".mp4", ".reply.txt", ".poll.json", ".replyto.txt"):
        side = os.path.join(ROOT, "queue", base + ext)
        if os.path.exists(side):
            shutil.move(side, os.path.join(ROOT, "posted", base + ext))


if __name__ == "__main__":
    main()
