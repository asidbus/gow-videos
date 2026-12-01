#!/usr/bin/env python3
"""
Autonomous Instagram Reels Performance Optimizer Agent (GitHub Actions + Local)

Continuously audits live Instagram Graph API performance (views, reach, likes,
saves, shares, 3s skip rate, avg watch time) against queue.json and local MP4
metadata, then dynamically optimizes upcoming unposted Reels to maximize reach:
1. Slot & Cadence Optimization: compares morning (09:00 IST) vs evening (19:30 IST)
   median views and skip rates; shifts upcoming slots toward the winning window.
2. Hashtag Bandit Selection: scores niche hashtag pools by historical views/reach,
   retires underperforming/off-niche tags, and rotates top-performing fantasy/drama pools.
3. Hook, Caption & Poll Optimization: uses Gemini (when GEMINI_API_KEY is set) or
   empirical retention templates to rewrite weak titles/captions/CTAs/first comments
   on upcoming posts and syncs appointment text ("09:00 AM" / "07:30 PM").
4. Video Optimization (ffmpeg): trims leading dead silence (>0.25s) to cut 3s skip
   rates, enforces 48 kHz AAC +faststart, and fixes unclipped 2-line solid banners
   on upcoming MP4s (e.g. Parts 61+) before they publish.
"""

import argparse
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import textwrap
from typing import Dict, List, Optional, Tuple

import requests

API_BASE = "https://graph.instagram.com/v21.0"
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
OPTIMIZER_VERSION = 2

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
        ins = requests.get(
            f"{API_BASE}/{pid}/insights",
            params={
                "metric": "views,reach,saved,shares,reels_skip_rate,ig_reels_avg_watch_time,total_interactions",
                "access_token": token,
            },
            timeout=15,
        ).json()
        im = {x["name"]: x["values"][0]["value"] for x in ins.get("data", [])}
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


def median(vals: List[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


def analyze_performance(posts: List[dict]) -> dict:
    reels = [p for p in posts if p["views"] > 0]
    recent_3 = reels[:3]
    recent_7 = reels[:7]

    slot_stats = {}
    for sl in ("morning", "evening", "late_night"):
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

    # Score hashtag pools by historical performance (or default priors when unseen)
    pool_scores = {}
    for pname, tag_str in FANTASY_TAG_POOLS.items():
        pool_tags = set(tag_str.lower().split())
        matched = [p for p in reels if len(set(p["tags"]) & pool_tags) >= 2]
        if matched:
            pool_scores[pname] = round(median([p["views"] for p in matched]), 1)
        else:
            pool_scores[pname] = 100.0  # neutral exploration prior

    recent_3_views = round(sum(p["views"] for p in recent_3) / max(1, len(recent_3)), 1)
    recent_3_reach = round(sum(p["reach"] for p in recent_3) / max(1, len(recent_3)), 1)
    skips_3 = [p["skip_rate"] for p in recent_3 if p["skip_rate"] is not None]
    recent_3_skip = round(sum(skips_3) / len(skips_3), 1) if skips_3 else 0.0
    recent_3_watch = round(sum(p["avg_watch_s"] for p in recent_3) / max(1, len(recent_3)), 1)

    # Determine optimal daily slot
    m_stat = slot_stats.get("morning", {})
    e_stat = slot_stats.get("evening", {})
    recommended_slot = "evening"
    slot_reason = "Default evening peak (19:30 IST)"
    if m_stat.get("count", 0) >= 3 and e_stat.get("count", 0) >= 3:
        m_med = m_stat.get("median_views", 0)
        e_med = e_stat.get("median_views", 0)
        m_skip = m_stat.get("avg_skip") or 50.0
        e_skip = e_stat.get("avg_skip") or 50.0
        # Switch to morning if recent 3 evening-era reels are sluggish AND morning historically wins
        if recent_3_reach < 150 and (m_med > e_med * 1.25 or (m_skip + 3.0 < e_skip and m_med >= e_med)):
            recommended_slot = "morning"
            slot_reason = (
                f"Morning 09:00 IST outperforms evening (median {m_med} vs {e_med} views, "
                f"skip {m_skip}% vs {e_skip}%) while recent reach is {recent_3_reach}"
            )

    ranked_pools = sorted(pool_scores.items(), key=lambda x: x[1], reverse=True)
    top_reels = sorted(reels, key=lambda x: x["views"], reverse=True)[:5]

    return {
        "total_reels_analyzed": len(reels),
        "latest_post": reels[0] if reels else None,
        "recent_3_avg": {
            "views": recent_3_views,
            "reach": recent_3_reach,
            "skip_rate": recent_3_skip,
            "avg_watch_s": recent_3_watch,
        },
        "recent_7_avg_views": round(sum(p["views"] for p in recent_7) / max(1, len(recent_7)), 1),
        "slot_stats": slot_stats,
        "recommended_slot": recommended_slot,
        "slot_reason": slot_reason,
        "ranked_tag_pools": ranked_pools,
        "top_hooks": [p["title"] for p in top_reels],
    }


def detect_leading_silence(mp4_path: str) -> float:
    """Returns duration (seconds) of initial silence starting at t=0.0, if any."""
    if not shutil.which("ffmpeg"):
        return 0.0
    try:
        res = subprocess.run(
            ["ffmpeg", "-i", mp4_path, "-t", "3", "-af", "silencedetect=noise=-32dB:d=0.25", "-f", "null", "-"],
            capture_output=True, text=True, timeout=20,
        )
        start_0 = False
        for line in res.stderr.splitlines():
            if "silence_start: 0" in line or re.search(r"silence_start:\s*0(\.0+)?\b", line):
                start_0 = True
            elif start_0 and "silence_end:" in line:
                m = re.search(r"silence_end:\s*([0-9.]+)", line)
                if m:
                    return min(1.5, float(m.group(1)))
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


def optimize_upcoming_video(mp4_path: str, item: dict, skip_rate_high: bool) -> Tuple[bool, List[str]]:
    """
    Applies non-destructive or targeted ffmpeg optimizations to an upcoming MP4:
    - Trims leading dead silence (>0.25s) to cut 3s skip rate
    - Ensures 48 kHz AAC +faststart
    - Replaces unfixed clipped single-line banners (e.g. Part 61+) with clean 2-line solid bars
    """
    if not shutil.which("ffmpeg") or not os.path.exists(mp4_path):
        return False, []
    if item.get("optimizer_video_version", 0) >= OPTIMIZER_VERSION:
        return False, []

    info = probe_video(mp4_path)
    if not info:
        return False, []

    notes = []
    lead_sil = detect_leading_silence(mp4_path) if skip_rate_high else 0.0
    needs_audio_fix = (info.get("sample_rate") != 48000)

    # Fix clipped legacy single-line banners on Drifter Part 61+ (or items flagged unfixed)
    ep = item.get("ep_num") or 0
    needs_banner_fix = (
        item.get("series_id") == "series_drifter_1794014570"
        and ep >= 61
        and not item.get("banner_fixed")
        and os.path.exists(DEFAULT_FONT)
    )

    # Cap total duration around 32s if clip is overly long (>36s) and recent skip is high
    dur = info.get("duration", 0.0)
    trim_tail = None
    if skip_rate_high and dur > 36.0:
        trim_tail = 32.5
        notes.append(f"capped duration {dur:.1f}s->32.5s")

    if lead_sil > 0.25:
        notes.append(f"trimmed {lead_sil:.2f}s leading silence")
    if needs_audio_fix:
        notes.append(f"audio {info.get('sample_rate')}Hz->48kHz")
    if needs_banner_fix:
        notes.append("solid 2-line unclipped banner")

    if not (needs_audio_fix or needs_banner_fix or lead_sil > 0.25 or trim_tail):
        item["optimizer_video_version"] = OPTIMIZER_VERSION
        return False, []

    tmp_out = f"{mp4_path}.opt_tmp.mp4"
    cmd = ["ffmpeg", "-y"]
    if lead_sil > 0.25:
        cmd += ["-ss", f"{lead_sil:.2f}"]
    cmd += ["-i", mp4_path]
    if trim_tail:
        cmd += ["-t", f"{trim_tail:.2f}"]

    if needs_banner_fix:
        raw_hook = re.sub(r"^Part\s*\d+\s*:\s*", "", item.get("title", ""), flags=re.I)
        lines = clean_ascii_wrap(raw_hook, width=28)
        l1 = _esc_drawtext(lines[0].upper()) if len(lines) > 0 else "WATCH TILL THE END"
        l2 = _esc_drawtext(lines[1].upper()) if len(lines) > 1 else ""
        fs = 24 if max(len(l1), len(l2)) > 27 else 27
        if l2:
            vf = (
                f"drawbox=x=0:y=64:w=720:h=96:color=black:t=fill,"
                f"drawtext=fontfile='{DEFAULT_FONT}':text='{l1}':"
                f"x=(w-text_w)/2:y=78:fontsize={fs}:fontcolor=#FFDD00,"
                f"drawtext=fontfile='{DEFAULT_FONT}':text='{l2}':"
                f"x=(w-text_w)/2:y=116:fontsize={fs}:fontcolor=#FFFFFF"
            )
        else:
            vf = (
                f"drawbox=x=0:y=64:w=720:h=92:color=black:t=fill,"
                f"drawtext=fontfile='{DEFAULT_FONT}':text='{l1}':"
                f"x=(w-text_w)/2:y=96:fontsize={fs}:fontcolor=#FFDD00"
            )
        cmd += ["-vf", vf, "-c:v", "libx264", "-preset", "superfast", "-crf", "21"]
    elif lead_sil > 0.25 or trim_tail:
        cmd += ["-c:v", "libx264", "-preset", "superfast", "-crf", "21"]
    else:
        cmd += ["-c:v", "copy"]

    cmd += ["-map_metadata", "-1", "-c:a", "aac", "-ar", "48000", "-b:a", "192k", "-movflags", "+faststart", tmp_out]

    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=180)
        if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 200_000:
            shutil.move(tmp_out, mp4_path)
            item["optimizer_video_version"] = OPTIMIZER_VERSION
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

    # 1. Slot Optimization: shift future items (> tomorrow) to recommended slot if needed
    rec_slot = analysis["recommended_slot"]
    rec_time = "09:00" if rec_slot == "morning" else "19:30"
    tomorrow_date = (now_ist + datetime.timedelta(days=1)).date()

    # Check if next day+ items are on a different slot than recommended_slot
    next_batch = upcoming[:10]
    if any(it.get("slot") != rec_slot for it in next_batch):
        # Preserve today's item if it's already scheduled later today, shift starting tomorrow_date
        cur_date = tomorrow_date
        for it in upcoming:
            sched = it.get("scheduled_for", "")
            try:
                dt = datetime.datetime.strptime(sched, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
            except Exception:
                continue
            if dt.date() <= now_ist.date():
                # Keep today's evening post intact if already today
                continue
            # Ensure strictly after previous item
            new_dt = datetime.datetime.strptime(f"{cur_date.strftime('%Y-%m-%d')} {rec_time}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
            if (new_dt - now_ist).total_seconds() >= 10800:
                new_sched = new_dt.strftime("%Y-%m-%d %H:%M")
                if it.get("scheduled_for") != new_sched or it.get("slot") != rec_slot:
                    it["scheduled_for"] = new_sched
                    it["slot"] = rec_slot
                    it["date_str"] = f"{new_dt.strftime('%d %b')} ({rec_slot.capitalize()})"
                    changes["slot_shifted_count"] += 1
            cur_date = cur_date + datetime.timedelta(days=1)

    # 2. Metadata & Tag Bandit Optimization on next 5 upcoming items
    target_items = upcoming[:5]
    to_gemini = [it for it in target_items if it.get("optimizer_meta_version", 0) < OPTIMIZER_VERSION]
    gem_rewrites = rewrite_with_gemini(to_gemini[:3], analysis, gemini_key) if gemini_key else {}

    ranked_pool_names = [p[0] for p in analysis["ranked_tag_pools"]] or list(FANTASY_TAG_POOLS.keys())
    skip_high = analysis["recent_3_avg"]["skip_rate"] > 35.0
    low_saves = (analysis["latest_post"] or {}).get("saved", 0) < 3

    for idx, it in enumerate(upcoming[:6]):
        if it.get("series_id") != "series_drifter_1794014570":
            continue
        ep = it.get("ep_num", 1)
        handle = it.get("cta_handle") or "@citykahani"

        # Determine exact appointment time of the NEXT episode so CTA never lies
        next_it = upcoming[idx + 1] if idx + 1 < len(upcoming) else None
        if next_it:
            next_slot = next_it.get("slot", rec_slot)
            appt = "tomorrow at 09:00 AM 🔔" if next_slot == "morning" else "tomorrow at 07:30 PM 🔔"
        else:
            appt = "tomorrow 🔔"

        # Apply Gemini rewrite if available
        gr = gem_rewrites.get(it["id"], {})
        new_title = gr.get("title") or it.get("title", "")
        if new_title and not re.match(r"^Part\s+\d+:", new_title, re.I):
            new_title = f"Part {ep}: {new_title}"

        # Extract existing body
        cap_lines = (it.get("caption") or "").splitlines()
        body_lines = [
            ln for ln in cap_lines[1:]
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().lower().startswith("follow ")
        ]
        body = gr.get("body") or (" ".join(body_lines).strip() if body_lines else "Every secret in this room has a deadly price.")

        # Add save CTA if saves are low and not already present
        if low_saves and "save" not in body.lower() and "bookmark" not in body.lower():
            save_line = SAVE_HOOKS[ep % len(SAVE_HOOKS)].format(next_ep=ep + 1)
            body = f"{body}\n{save_line}"

        # 80% exploit top 2 pools, 20% explore remaining fantasy pools
        pool_name = ranked_pool_names[idx % min(2, len(ranked_pool_names))] if idx % 5 != 4 else ranked_pool_names[idx % len(ranked_pool_names)]
        tag_line = FANTASY_TAG_POOLS[pool_name]

        new_caption = (
            f"{new_title}\n\n"
            f"{body}\n\n"
            f"Follow {handle} for Part {ep + 1} {appt}\n\n"
            f"{tag_line}"
        )

        # Upgrade generic or spammy first_comment
        fc = gr.get("poll") or it.get("first_comment") or ""
        if not fc or "rate" in fc.lower() or "pinning" in fc.lower() or len(fc) < 12:
            fc = POLL_TEMPLATES[ep % len(POLL_TEMPLATES)]

        if it.get("title") != new_title or it.get("caption") != new_caption or it.get("first_comment") != fc:
            it["title"] = new_title
            it["caption"] = new_caption
            it["first_comment"] = fc
            it["optimizer_meta_version"] = OPTIMIZER_VERSION
            changes["metadata_updated_ids"].append(it["id"])

    # 3. Video-level optimization on next 2 upcoming MP4s
    repo_dir = os.path.dirname(os.path.abspath(queue_path))
    if optimize_videos and not dry_run:
        vid_checked = 0
        for it in upcoming:
            if vid_checked >= 2:
                break
            fn = it.get("video_filename") or f"{it['id']}.mp4"
            mp4_path = os.path.join(repo_dir, fn)
            if os.path.exists(mp4_path):
                vid_checked += 1
                changed, notes = optimize_upcoming_video(mp4_path, it, skip_rate_high=skip_high)
                if changed:
                    changes["video_updated_files"].append((fn, notes))

    q_data["optimizer_state"] = {
        "last_run_at": now_ist.isoformat(),
        "version": OPTIMIZER_VERSION,
        "latest_media_id": (analysis.get("latest_post") or {}).get("id"),
        "recent_3_avg": analysis["recent_3_avg"],
        "recommended_slot": rec_slot,
        "winning_tag_pool": changes["winning_tag_pool"],
        "last_changes": {
            "slot_shifted_count": changes["slot_shifted_count"],
            "metadata_updated_count": len(changes["metadata_updated_ids"]),
            "video_updated_count": len(changes["video_updated_files"]),
        },
    }

    if not dry_run:
        with open(queue_path, "w", encoding="utf-8") as f:
            json.dump(q_data, f, indent=2, ensure_ascii=False)

    return changes


def format_telegram_summary(acc: dict, analysis: dict, changes: dict) -> str:
    lp = analysis.get("latest_post") or {}
    r3 = analysis["recent_3_avg"]
    vid_lines = ", ".join(f"{fn} ({'; '.join(n)})" for fn, n in changes["video_updated_files"]) or "None needed"
    return (
        f"🤖 <b>GitHub IG Optimizer Report</b>\n"
        f"👤 @{html.escape(acc.get('username', 'citykahani'))} | 👥 Followers: <b>{acc.get('followers_count', 0)}</b>\n\n"
        f"📊 <b>Latest Reel:</b> {html.escape((lp.get('title') or 'n/a')[:45])}\n"
        f"• <b>{lp.get('views', 0)}</b> views | <b>{lp.get('reach', 0)}</b> reach | "
        f"❤️ {lp.get('likes', 0)} | 🔖 {lp.get('saved', 0)} | ⏭ {lp.get('skip_rate', 'n/a')}% skip | ⏱ {lp.get('avg_watch_s', 0)}s\n"
        f"• Last 3 Avg: <b>{r3['views']}</b> views | ⏭ <b>{r3['skip_rate']}%</b> skip | ⏱ <b>{r3['avg_watch_s']}s</b>\n\n"
        f"⚙️ <b>Actions Taken on Upcoming Queue:</b>\n"
        f"• Slot: <b>{changes['recommended_slot'].upper()}</b> ({changes['slot_shifted_count']} shifted) — {html.escape(changes['slot_reason'])}\n"
        f"• Winning Tag Pool: <code>{changes['winning_tag_pool']}</code>\n"
        f"• Metadata Tuned: <b>{len(changes['metadata_updated_ids'])}</b> upcoming posts\n"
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
    Entry point called by publish_reels.py (or standalone GitHub Actions workflow).
    Runs at most once every 16 hours, and only once the latest published Reel is >= 8h old.
    """
    if not os.path.exists(queue_path):
        return None
    with open(queue_path, "r", encoding="utf-8") as f:
        q_data = json.load(f)

    now_ist = datetime.datetime.now(IST)
    state = q_data.get("optimizer_state", {})
    last_run_str = state.get("last_run_at")
    if not force and last_run_str:
        try:
            last_dt = datetime.datetime.fromisoformat(last_run_str)
            if (now_ist - last_dt).total_seconds() < 16 * 3600:
                log(f"Skipping optimization (cooldown active; last run {last_run_str})")
                return None
        except Exception:
            pass

    acc_cfg = accounts.get("citykahani", {})
    ig_token = acc_cfg.get("ig_token") or os.environ.get("IG_TOKEN", "")
    if not ig_token:
        log("No Instagram token available for optimizer.")
        return None

    acc, posts = fetch_account_and_reels(ig_token, limit=45)
    if not posts:
        return None

    # Wait until latest post has at least 8h of insights unless forced
    latest_ts = posts[0].get("timestamp", "")
    if not force and len(latest_ts) >= 19:
        try:
            l_dt = datetime.datetime.strptime(latest_ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            age_h = (datetime.datetime.now(datetime.timezone.utc) - l_dt).total_seconds() / 3600.0
            if age_h < 8.0:
                log(f"Latest Reel is only {age_h:.1f}h old (<8h). Waiting for insights before optimizing.")
                return None
        except Exception:
            pass

    analysis = analyze_performance(posts)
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
