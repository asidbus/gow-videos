#!/usr/bin/env python3
"""
Autonomous Instagram Reels Performance Optimizer Agent (GitHub Actions + Local)

Continuously audits live Instagram Graph API performance (views, reach, likes,
saves, shares, 3s skip rate, avg watch time) against queue.json and local MP4
metadata, then dynamically optimizes upcoming unposted Reels to maximize reach:
1. Cadence & Peak Timing Optimization: enforces 3 posts/day (morning, afternoon,
   evening) anchored to Instagram online_followers peaks (and empirical Reel
   views) so every drop hits maximum active users.
2. Hashtag Bandit Selection: scores niche hashtag pools by historical views/reach,
   retires underperforming/off-niche tags, and rotates top-performing fantasy/drama pools.
3. Hook, Caption & Poll Optimization: uses Gemini (when GEMINI_API_KEY is set) or
   empirical retention templates to rewrite weak titles/captions/CTAs/first comments
   on upcoming posts and syncs exact 3x/day appointment text.
4. Video Optimization (ffmpeg): trims voice-band leading dead silence, adds 0-2.5s
   kinetic punch-in motion, caps duration <= 30s when skip rate is high, enforces
   48 kHz AAC +faststart, and applies crisp 2-line solid curiosity banners.
"""

import argparse
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from typing import Dict, List, Optional, Tuple

import requests

API_BASE = "https://graph.instagram.com/v21.0"
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
OPTIMIZER_VERSION = 4
OPTIMIZER_VIDEO_VERSION = 3
POST_AUDIT_DELAY_HOURS = 4.0

# Default peak IST windows validated against @citykahani online_followers + hourly reach:
# - Morning 10:30 IST (online peak in 08:30-11:30 window; US evening + IN mid-morning + AU afternoon)
# - Afternoon 16:00 IST (climbs out of 13:30 trough; EU midday + IN 4pm + BR morning)
# - Evening 21:30 IST (launches into 134->152 overnight peak plateau; US + EU + IN overlap)
DEFAULT_DAILY_SLOTS = [
    ("morning", "10:30", "Morning"),
    ("afternoon", "16:00", "Afternoon"),
    ("evening", "21:30", "Evening"),
]

FANTASY_TAG_POOLS = {
    "dark_fantasy_core": "#darkfantasy #hiddenidentity #plottwist #fantasyseries #miniseries",
    "royal_blood_drama": "#supernaturaldrama #hiddenpower #royalblood #dramashorts #storytime",
    "dark_revenge": "#darkfantasy #revenge #plottwist #thrillerseries #watchtillend",
    "fantasy_thriller": "#fantasythriller #secretpower #twistending #dramaclips #reelseries",
    "shadow_overlord": "#darkfantasy #demonking #hiddenpower #fantasyedits #miniseries",
}

BANNED_TAGS = {
    "#viralreels", "#trendingreels", "#explorepage", "#reelsindia",
    "#animereels", "#animeedit", "#sololeveling", "#manhwa", "#manhwaedit",
    "#opmc", "#animelovers", "#billionairedrama", "#crimedrama", "#familysecrets",
}

SAVE_HOOKS = [
    "Save this before Part {next_ep} drops! 🔖",
    "Bookmark this twist — you'll need it for Part {next_ep}. 🔖",
    "Wait until the final 5 seconds... Save this reel! 🔖",
]

SHARE_HOOKS = [
    "Send this twist to a dark fantasy fan! 🔁",
    "Share this before the next reveal drops tonight! 🔁",
]

POV_OPENERS = [
    "POV: Nobody realized who just walked in —",
    "Wait until the last 3 seconds:",
    "POV: The exact moment the truth slipped out —",
    "Nobody in that room survived this mistake:",
]

POLL_TEMPLATES = [
    "Would you stay silent like him or strike back immediately? 👇",
    "Who holds the real power in this scene? Drop your verdict 👇",
    "Did you spot that twist before the reveal? YES or NO 👇",
    "If you had that hidden power, would you hide it or reveal it? 👇",
    "Team Mercy or Team Vengeance here? Comment below 👇",
]

DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def log(*args):
    now = datetime.datetime.now(IST).strftime("%d %b %H:%M:%S")
    print(f"[{now} IST] [IGOptimizer]", *args, flush=True)


def fetch_account_and_reels(token: str, limit: int = 45) -> Tuple[dict, List[dict]]:
    acc = requests.get(
        f"{API_BASE}/me",
        params={"fields": "id,username,followers_count,media_count", "access_token": token},
        timeout=20,
    ).json()

    media_resp = requests.get(
        f"{API_BASE}/me/media",
        params={
            "fields": "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink",
            "limit": limit,
            "access_token": token,
        },
        timeout=25,
    ).json()

    posts = []
    for p in media_resp.get("data", []):
        if p.get("media_product_type") not in (None, "REELS"):
            continue
        pid = p["id"]
        ins = {}
        for _ in range(2):
            try:
                ins = requests.get(
                    f"{API_BASE}/{pid}/insights",
                    params={
                        "metric": "views,reach,saved,shares,reels_skip_rate,ig_reels_avg_watch_time,total_interactions",
                        "access_token": token,
                    },
                    timeout=15,
                ).json()
                break
            except Exception:
                continue
        im = {x["name"]: x["values"][0]["value"] for x in ins.get("data", []) if x.get("values")}
        cap = p.get("caption") or ""
        first_line = cap.splitlines()[0] if cap else ""
        m = re.search(r"\bPart\s+(\d+)\b", first_line, re.I)
        ep_num = int(m.group(1)) if m else None
        tags = [w.lower() for w in cap.split() if w.startswith("#")]

        ts = p.get("timestamp", "")
        ist_slot = "evening"
        if len(ts) >= 16:
            try:
                dt_utc = datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
                dt_ist = dt_utc.astimezone(IST)
                mins = dt_ist.hour * 60 + dt_ist.minute
                if 360 <= mins < 840:
                    ist_slot = "morning"
                elif 1050 <= mins < 1320:
                    ist_slot = "evening"
                else:
                    ist_slot = "late_night"
            except Exception:
                pass

        posts.append({
            "id": pid,
            "ep_num": ep_num,
            "title": first_line,
            "timestamp": ts,
            "ist_slot": ist_slot,
            "views": int(im.get("views") or 0),
            "reach": int(im.get("reach") or 0),
            "likes": int(p.get("like_count") or 0),
            "comments": int(p.get("comments_count") or 0),
            "saved": int(im.get("saved") or 0),
            "shares": int(im.get("shares") or 0),
            "total_interactions": int(im.get("total_interactions") or 0),
            "skip_rate": float(im["reels_skip_rate"]) if im.get("reels_skip_rate") is not None else None,
            "avg_watch_s": round(float(im.get("ig_reels_avg_watch_time") or 0) / 1000.0, 1),
            "tags": tags,
        })
    return acc, posts


def fetch_online_follower_peaks(token: str, ig_user_id: Optional[str] = None) -> List[Tuple[str, str, str]]:
    """
    Queries Instagram Graph API online_followers (hourly PST UTC-8 buckets),
    maps them to IST (+13:30), and picks peak timings in Morning, Afternoon, and Evening
    while keeping daytime spacing <= 5h30m for single-runner CloudBridge execution.
    """
    default = list(DEFAULT_DAILY_SLOTS)
    try:
        uid = ig_user_id
        if not uid:
            me = requests.get(f"{API_BASE}/me", params={"fields": "id", "access_token": token}, timeout=15).json()
            uid = me.get("id")
        if not uid:
            return default
        resp = requests.get(
            f"{API_BASE}/{uid}/insights",
            params={"metric": "online_followers", "period": "lifetime", "access_token": token},
            timeout=15,
        ).json()
        vals = None
        for entry in (resp.get("data") or [{}])[0].get("values", []):
            if isinstance(entry.get("value"), dict) and entry["value"]:
                vals = entry["value"]
        if not vals:
            return default

        ist_counts: Dict[int, int] = {}
        for h_str, cnt in vals.items():
            ist_mins = (int(h_str) * 60 + 810) % 1440
            ist_counts[ist_mins] = int(cnt)

        def best_in_window(min_m: int, max_m: int, fallback_m: int) -> int:
            cands = [
                (ist_counts.get(m, 0) + ist_counts.get((m + 60) % 1440, 0), ist_counts.get(m, 0), m)
                for m in ist_counts if min_m <= m <= max_m
            ]
            if not cands:
                return fallback_m
            cands.sort(reverse=True)
            return cands[0][2]

        def fmt_m(m: int) -> str:
            return f"{m // 60:02d}:{m % 60:02d}"

        m_min = best_in_window(510, 690, 630)     # 08:30-11:30 IST (default 10:30)
        a_min = best_in_window(870, 990, 960)     # 14:30-16:30 IST (default 16:00)
        e_min = best_in_window(1170, 1320, 1290)  # 19:30-22:00 IST (default 21:30)
        if a_min - m_min > 335:
            a_min = m_min + 330
        if e_min - a_min > 335:
            e_min = min(1350, a_min + 330)
        return [
            ("morning", fmt_m(m_min), "Morning"),
            ("afternoon", fmt_m(a_min), "Afternoon"),
            ("evening", fmt_m(e_min), "Evening"),
        ]
    except Exception:
        return default


def median(vals: List[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


def analyze_performance(posts: List[dict], daily_slots: Optional[List[Tuple[str, str, str]]] = None) -> dict:
    reels = [p for p in posts if p["views"] > 0]
    recent_3 = reels[:3]
    recent_7 = reels[:7]
    slots_cfg = daily_slots or list(DEFAULT_DAILY_SLOTS)

    slot_stats = {}
    for sl in ("morning", "afternoon", "evening", "late_night"):
        sub = [p for p in reels if p["ist_slot"] == sl]
        if sub:
            skips = [p["skip_rate"] for p in sub if p["skip_rate"] is not None]
            slot_stats[sl] = {
                "count": len(sub),
                "median_views": round(median([p["views"] for p in sub]), 1),
                "avg_views": round(sum(p["views"] for p in sub) / len(sub), 1),
                "avg_skip": round(sum(skips) / len(skips), 1) if skips else None,
                "avg_watch_s": round(sum(p["avg_watch_s"] for p in sub) / len(sub), 1),
            }

    # Score hashtag pools by historical engagement-weighted median (views + saved*40 + shares*60)
    pool_scores = {}
    for pname, tag_str in FANTASY_TAG_POOLS.items():
        pool_tags = set(tag_str.lower().split())
        matched = [p for p in reels if len(set(p["tags"]) & pool_tags) >= 2]
        if matched:
            pool_scores[pname] = round(
                median([p["views"] + p["saved"] * 40 + p["shares"] * 60 for p in matched]), 1
            )
        else:
            pool_scores[pname] = 350.0  # exploration bonus for untested pools

    latest_post = reels[0] if reels else None
    lp_age_h = None
    if latest_post and len(latest_post.get("timestamp", "")) >= 19:
        try:
            l_dt = datetime.datetime.strptime(latest_post["timestamp"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            lp_age_h = round((datetime.datetime.now(datetime.timezone.utc) - l_dt).total_seconds() / 3600.0, 2)
        except Exception:
            pass

    lp_skip = (latest_post or {}).get("skip_rate")
    lp_reach = (latest_post or {}).get("reach", 0)
    lp_views = (latest_post or {}).get("views", 0)
    diagnosis = []
    if latest_post:
        if lp_reach < 150 or lp_views < 250:
            diagnosis.append("low_reach")
        if lp_skip is not None and lp_skip > 30.0:
            diagnosis.append("high_skip")
        if (latest_post.get("saved") or 0) < 2:
            diagnosis.append("low_saves")
        if (latest_post.get("shares") or 0) == 0:
            diagnosis.append("low_shares")

    recent_3_views = round(sum(p["views"] for p in recent_3) / max(1, len(recent_3)), 1)
    recent_3_reach = round(sum(p["reach"] for p in recent_3) / max(1, len(recent_3)), 1)
    skips_3 = [p["skip_rate"] for p in recent_3 if p["skip_rate"] is not None]
    recent_3_skip = round(sum(skips_3) / len(skips_3), 1) if skips_3 else 0.0
    recent_3_watch = round(sum(p["avg_watch_s"] for p in recent_3) / max(1, len(recent_3)), 1)

    slot_desc = " / ".join(f"{s[2]} {s[1]}" for s in slots_cfg)
    ranked_pools = sorted(pool_scores.items(), key=lambda x: x[1], reverse=True)
    top_reels = sorted(reels, key=lambda x: x["views"], reverse=True)[:5]

    return {
        "total_reels_analyzed": len(reels),
        "latest_post": latest_post,
        "latest_post_age_h": lp_age_h,
        "latest_diagnosis": diagnosis,
        "recent_3_avg": {
            "views": recent_3_views,
            "reach": recent_3_reach,
            "skip_rate": recent_3_skip,
            "avg_watch_s": recent_3_watch,
        },
        "recent_7_avg_views": round(sum(p["views"] for p in recent_7) / max(1, len(recent_7)), 1),
        "slot_stats": slot_stats,
        "daily_slots": slots_cfg,
        "recommended_slot": f"3x_daily ({slot_desc} IST)",
        "slot_reason": f"Morning/Afternoon/Evening peaks via online_followers ({slot_desc} IST)",
        "ranked_tag_pools": ranked_pools,
        "top_hooks": [p["title"] for p in top_reels],
    }


def detect_leading_silence(mp4_path: str, clip_dur: float = 30.0) -> float:
    """Returns duration (seconds) of voice-band leading non-speech intro, capped safely."""
    if not shutil.which("ffmpeg"):
        return 0.0
    try:
        # Filter to speech band (300-3000 Hz) so procedural BGM bass/drone doesn't mask silent actors
        res = subprocess.run(
            [
                "ffmpeg", "-i", mp4_path, "-t", "9",
                "-af", "highpass=f=300,lowpass=f=3000,silencedetect=noise=-34dB:d=0.4",
                "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=25,
        )
        start_0 = False
        for line in res.stderr.splitlines():
            if "silence_start: 0" in line or re.search(r"silence_start:\s*0(\.0+)?\b", line):
                start_0 = True
            elif start_0 and "silence_end:" in line:
                m = re.search(r"silence_end:\s*([0-9.]+)", line)
                if m:
                    raw = max(0.0, float(m.group(1)) - 0.35)
                    max_safe = max(0.0, clip_dur - 17.5)
                    return min(raw, 7.5, max_safe)
        return 0.0
    except Exception:
        return 0.0


def probe_video(mp4_path: str) -> dict:
    if not shutil.which("ffprobe") or not os.path.exists(mp4_path):
        return {}
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,sample_rate", "-of", "json", mp4_path],
            timeout=15,
        ).decode()
        d = json.loads(out)
        dur = float(d.get("format", {}).get("duration") or 0.0)
        sr = None
        for s in d.get("streams", []):
            if s.get("codec_type") == "audio":
                sr = int(s.get("sample_rate") or 0)
        return {"duration": dur, "sample_rate": sr}
    except Exception:
        return {}


def clean_ascii_wrap(text: str, width: int = 28) -> List[str]:
    cleaned = "".join(c if 32 <= ord(c) < 127 else " " for c in text)
    lines = []
    for raw_line in cleaned.split("\n"):
        raw_line = " ".join(raw_line.split())
        if raw_line:
            lines.extend(textwrap.wrap(raw_line, width=width))
    if len(lines) > 2:
        lines = textwrap.wrap(" ".join(lines), width=32)[:2]
    return lines


def _esc_drawtext(s: str) -> str:
    return s.replace("\\", "").replace("'", "").replace(":", " -").replace("%", "pct")


def optimize_upcoming_video(mp4_path: str, item: dict, skip_rate_high: bool, gemini_key: str = "") -> Tuple[bool, List[str]]:
    """
    Applies targeted ffmpeg optimizations to an upcoming MP4:
    - Trims voice-band leading non-speech intro (>0.35s) to cut 3s skip rate
    - Adds fast 0-2.5s kinetic punch-in zoom on linear filtergraph (no concat deadlock)
    - Ensures 48 kHz AAC +faststart and <=30s sweet-spot duration when skip rate is high
    - Replaces unfixed banners with clean 2-line solid bars
    """
    if not shutil.which("ffmpeg") or not os.path.exists(mp4_path):
        return False, []
    if item.get("optimizer_video_version", 0) >= OPTIMIZER_VIDEO_VERSION:
        return False, []

    info = probe_video(mp4_path)
    if not info:
        return False, []

    notes = []
    dur = info.get("duration", 0.0)
    lead_sil = detect_leading_silence(mp4_path, clip_dur=dur) if skip_rate_high else 0.0
    needs_audio_fix = (info.get("sample_rate") != 48000)

    ep = item.get("ep_num") or 0
    needs_banner_fix = (
        item.get("series_id") == "series_drifter_1794014570"
        and ((ep >= 61 and not item.get("banner_fixed")) or skip_rate_high)
        and os.path.exists(DEFAULT_FONT)
    )
    needs_motion_hook = skip_rate_high

    eff_dur = max(0.0, dur - lead_sil)
    trim_tail = None
    if skip_rate_high and eff_dur > 33.0:
        trim_tail = 30.0
        notes.append(f"capped duration {eff_dur:.1f}s->30.0s")

    if lead_sil > 0.35:
        notes.append(f"trimmed {lead_sil:.2f}s pre-speech intro")
    if needs_motion_hook:
        notes.append("0-2.5s kinetic hook zoom")
    if needs_audio_fix:
        notes.append(f"audio {info.get('sample_rate')}Hz->48kHz")
    if needs_banner_fix:
        notes.append("solid 2-line curiosity banner")

    if not (needs_audio_fix or needs_banner_fix or needs_motion_hook or lead_sil > 0.35 or trim_tail):
        item["optimizer_video_version"] = OPTIMIZER_VIDEO_VERSION
        return False, []

    tmp_out = f"{mp4_path}.opt_tmp.mp4"
    cmd = ["ffmpeg", "-y"]
    if lead_sil > 0.35:
        cmd += ["-ss", f"{lead_sil:.2f}"]
    cmd += ["-i", mp4_path]
    if trim_tail:
        cmd += ["-t", f"{trim_tail:.2f}"]

    with tempfile.TemporaryDirectory() as td:
        vf_parts = []
        if needs_motion_hook:
            vf_parts.append(
                "scale=w='if(lte(t,2.5),trunc(720*(1+0.07*sin(PI*t/2.5))/2)*2,720)':h=-2:eval=frame,"
                "crop=720:1280:(iw-720)/2:(ih-1280)/2"
            )
        if needs_banner_fix:
            raw_hook = re.sub(r"^Part\s*\d+\s*:\s*", "", item.get("title", ""), flags=re.I)
            lines = clean_ascii_wrap(raw_hook, width=28)
            l1_txt = lines[0].upper() if len(lines) > 0 else "WATCH UNTIL THE END..."
            l2_txt = lines[1].upper() if len(lines) > 1 else ""
            f_l1 = os.path.join(td, "l1.txt")
            open(f_l1, "w", encoding="utf-8").write(l1_txt)
            fs = 24 if max(len(l1_txt), len(l2_txt)) > 27 else 27
            if l2_txt:
                f_l2 = os.path.join(td, "l2.txt")
                open(f_l2, "w", encoding="utf-8").write(l2_txt)
                vf_parts.append(
                    f"drawbox=x=0:y=64:w=720:h=96:color=black:t=fill,"
                    f"drawtext=fontfile='{DEFAULT_FONT}':textfile='{f_l1}':"
                    f"x=(w-text_w)/2:y=78:fontsize={fs}:fontcolor=#FFDD00,"
                    f"drawtext=fontfile='{DEFAULT_FONT}':textfile='{f_l2}':"
                    f"x=(w-text_w)/2:y=116:fontsize={fs}:fontcolor=#FFFFFF"
                )
            else:
                vf_parts.append(
                    f"drawbox=x=0:y=64:w=720:h=92:color=black:t=fill,"
                    f"drawtext=fontfile='{DEFAULT_FONT}':textfile='{f_l1}':"
                    f"x=(w-text_w)/2:y=96:fontsize={fs}:fontcolor=#FFDD00"
                )

        if vf_parts:
            cmd += ["-vf", ",".join(vf_parts), "-c:v", "libx264", "-preset", "superfast", "-crf", "21"]
        elif lead_sil > 0.35 or trim_tail:
            cmd += ["-c:v", "libx264", "-preset", "superfast", "-crf", "21"]
        else:
            cmd += ["-c:v", "copy"]

        cmd += ["-map_metadata", "-1", "-c:a", "aac", "-ar", "48000", "-b:a", "192k", "-movflags", "+faststart", tmp_out]

        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300)
            if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 200_000:
                shutil.move(tmp_out, mp4_path)
                item["optimizer_video_version"] = OPTIMIZER_VIDEO_VERSION
                if needs_banner_fix:
                    item["banner_fixed"] = True
                return True, notes
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except Exception as e:
            log(f"Video optimization error on {mp4_path}: {e}")
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
    return False, []


def rewrite_with_gemini(items_batch: List[dict], analysis: dict, gemini_key: str) -> Dict[str, dict]:
    """Uses Gemini REST API (requests only, zero extra deps) to sharpen upcoming hooks/captions/polls."""
    if not gemini_key or not items_batch:
        return {}
    top_hooks = "\n".join(f"- {h}" for h in analysis.get("top_hooks", [])[:5])
    payload_items = [
        {
            "id": it["id"],
            "ep_num": it.get("ep_num"),
            "current_title": it.get("title"),
            "current_body": "\n".join(it.get("caption", "").splitlines()[1:-1]),
            "current_poll": it.get("first_comment"),
        }
        for it in items_batch
    ]
    prompt = (
        f"You are an Instagram Reels growth strategist for @citykahani (dark-fantasy / hidden-identity drama).\n"
        f"Recent 3 Reels averaged {analysis['recent_3_avg']['views']} views and {analysis['recent_3_avg']['skip_rate']}% 3s skip rate.\n"
        f"Historical top-performing hooks on this account:\n{top_hooks}\n\n"
        f"Rewrite the title, 1-sentence curiosity-gap body (NO spoilers, encourage watch-till-end & Save), and a polarizing 2-choice comment poll "
        f"(NO 'Rate 1-100' or 'Pinning' spam) for each upcoming item below to cut the 3s skip rate.\n"
        f"Return ONLY valid JSON mapping item_id -> {{\"title\": ..., \"body\": ..., \"poll\": ...}}.\n"
        f"Items:\n{json.dumps(payload_items, ensure_ascii=False)}"
    )
    for model in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}},
                timeout=35,
            )
            if r.status_code == 200:
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                txt = re.sub(r"^```(?:json)?|```$", "", txt, flags=re.M).strip()
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return parsed
        except Exception as e:
            log(f"Gemini ({model}) metadata fallback: {e}")
    return {}


def apply_optimizations(
    queue_path: str,
    account_info: dict,
    analysis: dict,
    dry_run: bool = False,
    optimize_videos: bool = True,
    gemini_key: str = "",
) -> dict:
    with open(queue_path, "r", encoding="utf-8") as f:
        q_data = json.load(f)

    now_ist = datetime.datetime.now(IST)
    now_str = now_ist.strftime("%Y-%m-%d %H:%M")

    upcoming = [
        it for it in q_data.get("items", [])
        if it.get("status") in ("ready", "scheduled") and (it.get("scheduled_for") or "") > now_str
    ]
    upcoming.sort(key=lambda x: (x.get("scheduled_for", ""), x.get("ep_num", 0)))

    changes = {
        "slot_shifted_count": 0,
        "metadata_updated_ids": [],
        "video_updated_files": [],
        "recommended_slot": analysis["recommended_slot"],
        "slot_reason": analysis["slot_reason"],
        "winning_tag_pool": analysis["ranked_tag_pools"][0][0] if analysis["ranked_tag_pools"] else "dark_fantasy_core",
    }

    if not upcoming:
        return changes

    # 1. Strict 3x/day Cadence & Peak Timing (Morning, Afternoon, Evening)
    daily_slots = analysis.get("daily_slots") or list(DEFAULT_DAILY_SLOTS)
    lease_ep = (q_data.get("cloud_bridge_lease") or {}).get("target_ep")

    def build_future_slot_grid(start_after_dt: datetime.datetime, count: int) -> List[Tuple[datetime.datetime, str, str]]:
        out = []
        d = start_after_dt.date()
        while len(out) < count:
            for s_key, s_time, s_label in daily_slots:
                dt = datetime.datetime.strptime(f"{d.strftime('%Y-%m-%d')} {s_time}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
                if dt > start_after_dt:
                    out.append((dt, s_key, s_label))
                    if len(out) >= count:
                        break
            d += datetime.timedelta(days=1)
        return out

    # Preserve imminent items within 3.5h (12600s) or actively leased by CloudBridge unless expired
    anchor_dt = now_ist + datetime.timedelta(minutes=90)
    preserved_indices = set()
    for idx, it in enumerate(upcoming):
        sched = it.get("scheduled_for", "")
        try:
            dt = datetime.datetime.strptime(sched, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        except Exception:
            continue
        is_imminent = (dt - now_ist).total_seconds() < 12600
        is_leased = lease_ep is not None and it.get("ep_num") == lease_ep and (dt - now_ist).total_seconds() < 36000
        if is_imminent or is_leased:
            preserved_indices.add(idx)
            if dt > anchor_dt:
                anchor_dt = dt

    to_assign = [it for idx, it in enumerate(upcoming) if idx not in preserved_indices]
    grid = build_future_slot_grid(anchor_dt + datetime.timedelta(minutes=120), len(to_assign))
    for it, (dt, s_key, s_label) in zip(to_assign, grid):
        new_sched = dt.strftime("%Y-%m-%d %H:%M")
        new_dstr = f"{dt.strftime('%d %b')} ({s_label})"
        if it.get("scheduled_for") != new_sched or it.get("slot") != s_key:
            it["scheduled_for"] = new_sched
            it["slot"] = s_key
            it["date_str"] = new_dstr
            changes["slot_shifted_count"] += 1

    upcoming.sort(key=lambda x: (x.get("scheduled_for", ""), x.get("ep_num", 0)))

    # 2. Metadata, Hook & Tag Bandit Optimization on next 6 upcoming items
    latest_post = analysis.get("latest_post") or {}
    latest_id = latest_post.get("id")
    diag = set(analysis.get("latest_diagnosis") or [])
    low_reach = ("low_reach" in diag) or (analysis["recent_3_avg"]["reach"] < 150)
    skip_high = ("high_skip" in diag) or (analysis["recent_3_avg"]["skip_rate"] > 30.0)
    low_saves = ("low_saves" in diag) or (latest_post.get("saved", 0) < 2)
    low_shares = ("low_shares" in diag) or (latest_post.get("shares", 0) == 0)

    target_items = upcoming[:6]
    to_gemini = [it for it in target_items if it.get("optimizer_meta_version", 0) < OPTIMIZER_VERSION]
    gem_rewrites = rewrite_with_gemini(to_gemini[:3], analysis, gemini_key) if gemini_key else {}

    ranked_pool_names = [p[0] for p in analysis["ranked_tag_pools"]] or list(FANTASY_TAG_POOLS.keys())
    # If latest audited post had low reach on top pool, rotate exploration offset across upcoming posts
    lp_tags = set(latest_post.get("tags") or [])
    pool_offset = 1 if ("low_reach" in diag and len(ranked_pool_names) > 1 and (set(FANTASY_TAG_POOLS[ranked_pool_names[0]].split()) & lp_tags)) else 0

    def fmt_12h(hhmm: str) -> str:
        t = datetime.datetime.strptime(hhmm, "%H:%M")
        return t.strftime("%I:%M %p")

    for idx, it in enumerate(upcoming[:6]):
        if it.get("series_id") != "series_drifter_1794014570":
            continue
        ep = it.get("ep_num", 1)
        handle = it.get("cta_handle") or "@citykahani"

        # Determine exact appointment time of the NEXT episode so CTA matches 3x/day schedule
        next_it = upcoming[idx + 1] if idx + 1 < len(upcoming) else None
        if next_it and next_it.get("scheduled_for"):
            try:
                cur_dt = datetime.datetime.strptime(it["scheduled_for"], "%Y-%m-%d %H:%M").replace(tzinfo=IST)
                nxt_dt = datetime.datetime.strptime(next_it["scheduled_for"], "%Y-%m-%d %H:%M").replace(tzinfo=IST)
                hhmm_12 = nxt_dt.strftime("%I:%M %p IST")
                if nxt_dt.date() == cur_dt.date():
                    day_word = "tonight" if nxt_dt.hour >= 18 else "today"
                    appt = f"{day_word} at {hhmm_12} 🔔"
                elif (nxt_dt.date() - cur_dt.date()).days == 1:
                    appt = f"tomorrow at {hhmm_12} 🔔"
                else:
                    appt = f"on {nxt_dt.strftime('%d %b')} at {hhmm_12} 🔔"
            except Exception:
                appt = f"at {fmt_12h(daily_slots[0][1])} IST 🔔"
        else:
            appt = "soon 🔔"

        # Apply Gemini rewrite or empirical POV open-loop sharpening if 4h reach/skip is weak
        gr = gem_rewrites.get(it["id"], {})
        new_title = gr.get("title") or it.get("title", "")
        if not gr.get("title") and (low_reach or skip_high):
            bare = re.sub(r"^Part\s+\d+\s*:\s*", "", new_title, flags=re.I).strip()
            if bare and len(bare.split()) <= 5 and "pov:" not in bare.lower() and "wait " not in bare.lower():
                opener = POV_OPENERS[(ep + pool_offset) % len(POV_OPENERS)]
                new_title = f"Part {ep}: {opener} {bare}"
        if new_title and not re.match(r"^Part\s+\d+:", new_title, re.I):
            new_title = f"Part {ep}: {new_title}"

        # Extract existing body
        cap_lines = (it.get("caption") or "").splitlines()
        body_lines = [
            ln for ln in cap_lines[1:]
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().lower().startswith("follow ")
        ]
        body = gr.get("body") or (" ".join(body_lines).strip() if body_lines else "Every secret in this room has a deadly price.")

        # Add save / share triggers driven by 4h audit signals
        if low_saves and "save" not in body.lower() and "bookmark" not in body.lower():
            save_line = SAVE_HOOKS[ep % len(SAVE_HOOKS)].format(next_ep=ep + 1)
            body = f"{body}\n{save_line}"
        if low_shares and "send this" not in body.lower() and "share this" not in body.lower():
            body = f"{body}\n{SHARE_HOOKS[ep % len(SHARE_HOOKS)]}"

        # Bandit tag selection (shifted by pool_offset when 4h reach was low on previous top pool)
        n_pools = len(ranked_pool_names)
        pool_name = ranked_pool_names[(idx + pool_offset) % min(2, n_pools)] if idx % 4 != 3 else ranked_pool_names[(idx + pool_offset) % n_pools]
        tag_line = FANTASY_TAG_POOLS[pool_name]

        new_caption = (
            f"{new_title}\n\n"
            f"{body}\n\n"
            f"Follow {handle} for Part {ep + 1} {appt}\n\n"
            f"{tag_line}"
        )

        # Upgrade generic or weak first_comment poll
        fc = gr.get("poll") or it.get("first_comment") or ""
        if not fc or "rate" in fc.lower() or "pinning" in fc.lower() or len(fc) < 12 or (low_reach and idx < 2 and it.get("last_tuned_for_media_id") != latest_id):
            fc = POLL_TEMPLATES[(ep + pool_offset) % len(POLL_TEMPLATES)]

        if (
            it.get("title") != new_title
            or it.get("caption") != new_caption
            or it.get("first_comment") != fc
            or it.get("optimizer_meta_version", 0) < OPTIMIZER_VERSION
        ):
            it["title"] = new_title
            it["caption"] = new_caption
            it["first_comment"] = fc
            it["optimizer_meta_version"] = OPTIMIZER_VERSION
            if latest_id:
                it["last_tuned_for_media_id"] = latest_id
            changes["metadata_updated_ids"].append(it["id"])

    # 3. Video-level optimization on next 2 upcoming MP4s (skip anything due within 15 mins to avoid publish race)
    repo_dir = os.path.dirname(os.path.abspath(queue_path))
    if optimize_videos and not dry_run and (skip_high or low_reach):
        vid_checked = 0
        for it in upcoming:
            if vid_checked >= 2:
                break
            try:
                it_dt = datetime.datetime.strptime(it.get("scheduled_for", ""), "%Y-%m-%d %H:%M").replace(tzinfo=IST)
                if (it_dt - now_ist).total_seconds() < 900:
                    continue
            except Exception:
                pass
            fn = it.get("video_filename") or f"{it['id']}.mp4"
            mp4_path = os.path.join(repo_dir, fn)
            if os.path.exists(mp4_path):
                vid_checked += 1
                changed, notes = optimize_upcoming_video(mp4_path, it, skip_rate_high=skip_high, gemini_key=gemini_key)
                if changed:
                    changes["video_updated_files"].append((fn, notes))

    prev_state = q_data.get("optimizer_state") or {}
    audited_ids = list(prev_state.get("audited_media_ids") or [])
    if latest_id and latest_id not in audited_ids:
        audited_ids.append(latest_id)
    audited_ids = audited_ids[-30:]

    q_data["optimizer_state"] = {
        "last_run_at": now_ist.isoformat(),
        "version": OPTIMIZER_VERSION,
        "latest_media_id": latest_id,
        "last_audited_media_id": latest_id,
        "audited_media_ids": audited_ids,
        "latest_diagnosis": sorted(diag),
        "recent_3_avg": analysis["recent_3_avg"],
        "recommended_slot": changes["recommended_slot"],
        "winning_tag_pool": changes["winning_tag_pool"],
        "last_changes": {
            "slot_shifted_count": changes["slot_shifted_count"],
            "metadata_updated_count": len(changes["metadata_updated_ids"]),
            "video_updated_count": len(changes["video_updated_files"]),
        },
    }

    if not dry_run:
        # Preserve any concurrent CloudBridge lease written while optimization ran
        if os.path.exists(queue_path):
            try:
                with open(queue_path, "r", encoding="utf-8") as f_cur:
                    disk_q = json.load(f_cur)
                if "cloud_bridge_lease" in disk_q:
                    q_data["cloud_bridge_lease"] = disk_q["cloud_bridge_lease"]
                if "last_relay_handoff" in disk_q:
                    q_data["last_relay_handoff"] = disk_q["last_relay_handoff"]
            except Exception:
                pass
        with open(queue_path, "w", encoding="utf-8") as f:
            json.dump(q_data, f, indent=2, ensure_ascii=False)

    return changes


def format_telegram_summary(acc: dict, analysis: dict, changes: dict) -> str:
    lp = analysis.get("latest_post") or {}
    r3 = analysis["recent_3_avg"]
    age_h = analysis.get("latest_post_age_h")
    age_str = f"{age_h:.1f}h" if age_h is not None else ">=4h"
    diag_str = ", ".join(analysis.get("latest_diagnosis") or []) or "healthy"
    vid_lines = ", ".join(f"{fn} ({'; '.join(n)})" for fn, n in changes["video_updated_files"]) or "Already optimized / none needed"
    return (
        f"🤖 <b>GitHub 4-Hour IG Optimizer Report</b>\n"
        f"👤 @{html.escape(acc.get('username', 'citykahani'))} | 👥 Followers: <b>{acc.get('followers_count', 0)}</b>\n\n"
        f"📊 <b>Post Audit (+{age_str}):</b> {html.escape((lp.get('title') or 'n/a')[:45])}\n"
        f"• <b>{lp.get('views', 0)}</b> views | <b>{lp.get('reach', 0)}</b> reach | "
        f"❤️ {lp.get('likes', 0)} | 🔖 {lp.get('saved', 0)} | 🔁 {lp.get('shares', 0)} | ⏭ {lp.get('skip_rate', 'n/a')}% skip | ⏱ {lp.get('avg_watch_s', 0)}s\n"
        f"• Diagnosis: <code>{html.escape(diag_str)}</code> | Last 3 Avg: <b>{r3['views']}</b> views | ⏭ <b>{r3['skip_rate']}%</b> skip\n\n"
        f"⚙️ <b>Changes Applied to Upcoming Posts:</b>\n"
        f"• Schedule: <b>{html.escape(changes['recommended_slot'])}</b> ({changes['slot_shifted_count']} shifted)\n"
        f"• Winning Tag Pool: <code>{changes['winning_tag_pool']}</code>\n"
        f"• Metadata/Hooks Tuned: <b>{len(changes['metadata_updated_ids'])}</b> upcoming posts\n"
        f"• Videos Optimized: {html.escape(vid_lines)}"
    )


def maybe_optimize(
    queue_path: str,
    accounts: dict,
    commit_and_push_fn=None,
    telegram_fn=None,
    force: bool = False,
    dry_run: bool = False,
) -> Optional[dict]:
    """
    Entry point called every 15m by publish_reels.py on GitHub Actions.
    Checks each published Reel once it reaches >= 4.0 hours post-publish,
    diagnoses reach/skip/saves/shares, and tunes upcoming posts to boost reach.
    """
    if not os.path.exists(queue_path):
        return None
    with open(queue_path, "r", encoding="utf-8") as f:
        q_data = json.load(f)

    state = q_data.get("optimizer_state", {})
    audited_ids = set(state.get("audited_media_ids") or [])
    if state.get("last_audited_media_id"):
        audited_ids.add(state["last_audited_media_id"])

    acc_cfg = accounts.get("citykahani", {})
    ig_token = acc_cfg.get("ig_token") or os.environ.get("IG_TOKEN", "")
    if not ig_token:
        log("No Instagram token available for optimizer.")
        return None

    acc, posts = fetch_account_and_reels(ig_token, limit=45)
    if not posts:
        return None

    latest_post = posts[0]
    latest_id = latest_post.get("id")
    if not force and latest_id and latest_id in audited_ids:
        return None

    # Wait until latest published Reel has accumulated 4.0 hours of performance data
    latest_ts = latest_post.get("timestamp", "")
    if not force and len(latest_ts) >= 19:
        try:
            l_dt = datetime.datetime.strptime(latest_ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            age_h = (datetime.datetime.now(datetime.timezone.utc) - l_dt).total_seconds() / 3600.0
            if age_h < POST_AUDIT_DELAY_HOURS:
                log(f"Latest Reel (id={latest_id}) is {age_h:.2f}h old (<{POST_AUDIT_DELAY_HOURS:.0f}h). Waiting for 4h insights.")
                return None
        except Exception:
            pass

    daily_peaks = fetch_online_follower_peaks(ig_token, acc.get("id"))
    analysis = analyze_performance(posts, daily_slots=daily_peaks)
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    changes = apply_optimizations(
        queue_path=queue_path,
        account_info=acc,
        analysis=analysis,
        dry_run=dry_run,
        optimize_videos=True,
        gemini_key=gemini_key,
    )
    log(f"Optimization complete: slot={changes['recommended_slot']} shifted={changes['slot_shifted_count']} meta={len(changes['metadata_updated_ids'])} vids={len(changes['video_updated_files'])}")

    if not dry_run and commit_and_push_fn:
        repo_dir = os.path.dirname(os.path.abspath(queue_path))
        for fn, _ in changes["video_updated_files"]:
            fp = os.path.join(repo_dir, fn)
            commit_and_push_fn(fp, f"[IGOptimizer] Optimize upcoming video {fn}", trigger_ci=False)
        commit_and_push_fn(queue_path, "[IGOptimizer] Optimize upcoming slots, metadata & hashtags", trigger_ci=False)

    if not dry_run and telegram_fn:
        telegram_fn(format_telegram_summary(acc, analysis, changes))

    return {"analysis": analysis, "changes": changes}


def main():
    parser = argparse.ArgumentParser(description="Autonomous Instagram Reels Optimizer Agent")
    parser.add_argument("--queue", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue.json"))
    parser.add_argument("--force", action="store_true", help="Ignore 16h cooldown and 8h post age check")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and preview changes without saving or pushing")
    parser.add_argument("--no-push", action="store_true", help="Save changes locally without git push or Telegram")
    args = parser.parse_args()

    import publish_reels
    accounts = publish_reels.load_accounts_config()

    # Load optional local GEMINI_API_KEY from /root/gow/config.json if running locally
    if not os.environ.get("GEMINI_API_KEY") and os.path.exists("/root/gow/config.json"):
        try:
            with open("/root/gow/config.json", "r", encoding="utf-8") as f:
                os.environ["GEMINI_API_KEY"] = json.load(f).get("GEMINI_API_KEY", "")
        except Exception:
            pass

    commit_fn = None if (args.dry_run or args.no_push) else publish_reels.git_commit_and_push
    tg_fn = None if (args.dry_run or args.no_push) else publish_reels.send_telegram_alert

    res = maybe_optimize(
        queue_path=args.queue,
        accounts=accounts,
        commit_and_push_fn=commit_fn,
        telegram_fn=tg_fn,
        force=args.force,
        dry_run=args.dry_run,
    )
    if res and args.dry_run:
        print(json.dumps({"analysis": res["analysis"], "changes": res["changes"]}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
