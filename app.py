import os
import re
import glob
import json
import shutil
import tempfile
import subprocess
from collections import Counter
from datetime import timedelta
import imageio_ffmpeg
import streamlit as st

FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

# Ensure deno is on PATH for yt-dlp JS runtime
_deno_dir = os.path.join(os.path.expanduser("~"), ".deno", "bin")
if os.path.isdir(_deno_dir) and _deno_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _deno_dir + os.pathsep + os.environ.get("PATH", "")


def get_yt_dlp_js_args():
    """Detects available JS runtimes (deno, node) and returns explicit yt-dlp arguments."""
    args = []
    # 1. Deno (primary yt-dlp runtime)
    deno_path = shutil.which("deno")
    if not deno_path:
        local_deno = os.path.join(os.path.expanduser("~"), ".deno", "bin", "deno.exe")
        if os.path.exists(local_deno):
            deno_path = local_deno
    if deno_path:
        args.extend(["--js-runtimes", f"deno:{deno_path}"])

    # 2. Node.js (fallback runtime)
    node_path = shutil.which("node")
    if not node_path:
        common_nodes = [
            r"C:\Program Files\nodejs\node.exe",
            r"C:\Program Files (x86)\nodejs\node.exe",
        ]
        for np in common_nodes:
            if os.path.exists(np):
                node_path = np
                break
    if node_path:
        args.extend(["--js-runtimes", f"node:{node_path}"])

    return args

st.set_page_config(page_title="Auto Video Clipper", page_icon="✂️", layout="centered")
st.title("✂️ Auto Video Clipper + Viral Moment Finder")
st.write("Paste a YouTube URL to automatically download the video, cut only the viral moments, burn captions, and auto-delete the full source video & temporary files.")

STOPWORDS = {
    "the", "and", "that", "have", "for", "not", "with", "you", "this", "but",
    "his", "from", "they", "say", "her", "she", "will", "one", "all", "would",
    "there", "their", "what", "about", "which", "when", "make", "can", "like",
    "time", "just", "know", "take", "into", "year", "your", "good", "some",
    "could", "them", "see", "other", "than", "then", "now", "look", "only",
    "come", "its", "over", "think", "also", "back", "after", "use", "two",
    "how", "our", "work", "first", "well", "way", "even", "new", "want",
    "because", "any", "these", "give", "most", "really", "very", "yeah", "right"
}

HOOK_PATTERNS = [
    r"\b(secret|mistake|truth|lie|wrong|never|always|nobody|everyone|stop|worst|best|crazy|insane|shocking)\b",
    r"\b(why|how i|how we|here is|here's|the reason|what happens|imagine|listen|wait)\b",
    r"\b\d+(\.\d+)?(%|k|m|b|x| dollars| years| days| hours| minutes)\b",
    r"\?"
]


def safe_remove(path):
    """Deletes a file immediately if it exists."""
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def parse_vtt_to_segments(vtt_path):
    segments = []
    with open(vtt_path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()

    time_pattern = re.compile(
        r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})\.(\d{3})"
    )
    current_start, current_end, current_text = None, None, []

    for raw_line in lines:
        line = raw_line.strip()
        match = time_pattern.search(line)
        if match:
            if current_text and current_start is not None:
                clean = re.sub(r"<[^>]+>", "", " ".join(current_text)).strip()
                if clean and (not segments or segments[-1]["text"] != clean):
                    segments.append({"start": current_start, "end": current_end, "text": clean})
                current_text = []
            h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, match.groups())
            current_start = timedelta(hours=h1, minutes=m1, seconds=s1, milliseconds=ms1).total_seconds()
            current_end = timedelta(hours=h2, minutes=m2, seconds=s2, milliseconds=ms2).total_seconds()
        elif line and not line.startswith(("WEBVTT", "Kind:", "Language:")):
            current_text.append(line)

    if current_text and current_start is not None:
        clean = re.sub(r"<[^>]+>", "", " ".join(current_text)).strip()
        if clean:
            segments.append({"start": current_start, "end": current_end, "text": clean})
    return segments


def parse_ts_to_seconds(ts_str):
    parts = [float(p) for p in str(ts_str).strip().split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return float(parts[0])


def format_ts(seconds):
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_srt_ts(seconds):
    ms = int(round((seconds - int(seconds)) * 1000))
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def download_video_resilient(url, output_path, cookie_args, po_token=""):
    """Tries multiple YouTube client strategies automatically until one succeeds.
    Always downloads the best quality available (prefers 1080p+)."""
    js_args = get_yt_dlp_js_args()

    # Prioritize default when no po_token is provided (standard yt-dlp JS challenge solver).
    # Prioritize android_vr only when a dedicated po_token is provided.
    if po_token.strip():
        base_clients = [
            "android_vr,tv",
            "default",
            "tv,mweb",
            "mweb,web",
        ]
    else:
        base_clients = [
            "default",
            "mweb,web",
            "tv,mweb",
            "android_vr,tv",
        ]

    last_stderr = ""

    for client_str in base_clients:
        safe_remove(output_path)
        cmd = [
            "yt-dlp",
            *cookie_args,
            *js_args,
            "--ffmpeg-location", FFMPEG_BIN,
            "--no-playlist",
            "-f", "bv*[height>=1080]+ba/bv*[height>=720]+ba/bv*+ba/b",
            "-S", "res:1080,fps,vcodec:h264",
            "--merge-output-format", "mp4",
            "-o", output_path,
        ]
        if client_str != "default":
            ext_arg = f"youtube:player_client={client_str}"
            if po_token.strip():
                tok = po_token.strip()
                if not tok.startswith("android_vr.gvs+"):
                    tok = f"android_vr.gvs+{tok}"
                ext_arg += f";po_token={tok}"
            cmd.extend(["--extractor-args", ext_arg])

        cmd.append(url)
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
            return True, ""
        last_stderr = res.stderr or ""

    return False, last_stderr


def find_viral_highlights_llm(segments, top_n, api_base, api_key, model_name):
    from openai import OpenAI
    client = OpenAI(base_url=api_base, api_key=api_key)

    blocks = []
    buf_start = None
    buf_words = []
    for seg in segments:
        if buf_start is None:
            buf_start = seg["start"]
        buf_words.append(seg["text"])
        if seg["end"] - buf_start >= 10.0:
            blocks.append(f"[{format_ts(buf_start)}] {' '.join(buf_words)}")
            buf_start = None
            buf_words = []
    if buf_words and buf_start is not None:
        blocks.append(f"[{format_ts(buf_start)}] {' '.join(buf_words)}")

    compact_transcript = "\n".join(blocks)[:18000]

    prompt = f"""You are the #1 YouTube Shorts viral strategist. You have helped creators get millions of views by picking the perfect clip moments and writing scroll-stopping copy.

Analyze this timestamped transcript and pick the top {top_n} highest-retention, standalone viral moments (20 to 60 seconds each) that will BLOW UP on YouTube Shorts even without any editing.

=== CLIP SELECTION RULES ===
1. SCROLL-STOPPING HOOK (first 1-2 seconds): Must open with a bold claim, shocking revelation, contrarian take, jaw-dropping stat, intense emotion, or an irresistible curiosity gap. NEVER start on filler ("So", "Yeah", "Um", "Like", "And", "Okay").
2. COMPLETE STORY ARC: Each clip must be fully self-contained — hook → tension/buildup → satisfying payoff/punchline/twist. A random viewer must "get it" without seeing the full video.
3. REWATCHABILITY: Prioritize moments that make viewers replay, share, save, or immediately comment.
4. EMOTIONAL SPIKES: Funny, shocking, inspiring, controversial, or deeply relatable moments rank highest.

HARD AVOID: sponsor segments, intros/outros ("like and subscribe", "what's up guys"), slow buildups, mid-thought cuts, or anything that needs context from outside the clip.

=== COPY WRITING RULES ===
For each clip, write copy that maximizes impressions and engagement:

- "hook": A punchy, provocative 1-liner that makes someone stop scrolling. Use curiosity gaps, power words, or hot-take framing. Examples: "Nobody talks about this...", "This changes everything about X", "The truth they don't want you to know".
- "description": A 4-6 sentence engaging caption. Start with an attention-grabbing opener that expands on the hook. Add context about why this matters. Include a strong opinion or insight. End with a compelling call-to-comment question that sparks debate (e.g., "Do you agree or am I crazy?", "What would you do in this situation?"). Use line breaks for readability.
- "hashtags": 8-10 strategic hashtags mixing high-volume discovery tags (#shorts #viral #fyp) with niche topic-specific tags relevant to the content. Include trending format tags when applicable (#storytime #motivation #mindblown #facts).

Return ONLY a valid JSON array of {top_n} objects with this exact schema:
[
  {{
    "start": "MM:SS",
    "end": "MM:SS",
    "virality_score": 9.2,
    "reason": "2-3 sentences explaining exactly why this hook grabs attention, why the payoff lands, and what emotional trigger will drive shares and comments",
    "hook": "Punchy scroll-stopping 1-line text hook",
    "description": "4-6 sentence engaging caption with line breaks and a call-to-comment ending",
    "hashtags": "#tag1 #tag2 #tag3 #tag4 #tag5 #tag6 #tag7 #tag8"
  }}
]

Transcript:
{compact_transcript}"""

    resp = client.chat.completions.create(
        model=model_name,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = resp.choices[0].message.content.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    items = json.loads(raw)

    highlights = []
    for item in items[:top_n]:
        s_sec = parse_ts_to_seconds(item["start"])
        e_sec = parse_ts_to_seconds(item["end"])
        if e_sec <= s_sec:
            continue
        clip_text = " ".join(
            seg["text"] for seg in segments if seg["end"] > s_sec and seg["start"] < e_sec
        )
        highlights.append({
            "start": s_sec,
            "end": e_sec,
            "duration": e_sec - s_sec,
            "text": clip_text or item.get("hook", ""),
            "score": float(item.get("virality_score", 8.5)),
            "reason": item.get("reason", "AI-selected high-retention hook and standalone payoff."),
            "hook": item.get("hook", ""),
            "description": item.get("description", ""),
            "hashtags": item.get("hashtags", ""),
        })

    highlights.sort(key=lambda x: x["score"], reverse=True)
    return highlights


def score_viral_triggers(text, opening_text):
    score = 0.0
    low_all = text.lower()
    low_open = opening_text.lower()

    for pat in HOOK_PATTERNS:
        if re.search(pat, low_open):
            score += 3.5
        score += len(re.findall(pat, low_all)) * 1.2

    score += text.count("?") * 2.0
    score += len(re.findall(r"\b(but|however|actually|instead|suddenly|turned out)\b", low_all)) * 1.5
    return score


def find_highlights_offline(segments, min_dur=35, max_dur=75, top_n=4):
    candidates = []
    n = len(segments)
    for i in range(n):
        if i > 0 and not re.search(r"[.!?]$", segments[i - 1]["text"].strip()):
            continue

        start = segments[i]["start"]
        words = []
        opening_words = []

        for j in range(i, n):
            end = segments[j]["end"]
            seg_text = segments[j]["text"]
            words.append(seg_text)
            dur = end - start
            if dur <= 7.0:
                opening_words.append(seg_text)

            if dur >= min_dur:
                if dur <= max_dur:
                    ends_cleanly = bool(re.search(r"[.!?]$", seg_text.strip()))
                    full_text = " ".join(words)
                    open_text = " ".join(opening_words)
                    trigger_score = score_viral_triggers(full_text, open_text)
                    pacing_score = min(len(full_text.split()) / max(dur, 1), 3.5)
                    total_score = trigger_score + pacing_score + (2.0 if ends_cleanly else 0.0)

                    candidates.append({
                        "start": start,
                        "end": end,
                        "duration": dur,
                        "text": full_text,
                        "score": round(min(total_score / 2.5, 9.8), 1),
                        "reason": "High hook-trigger density in the opening seconds with strong contrast/storytelling cues."
                    })
                if ends_cleanly or dur >= max_dur:
                    break

    candidates.sort(key=lambda x: x["score"], reverse=True)
    selected = []
    for cand in candidates:
        if not any(not (cand["end"] <= s["start"] or cand["start"] >= s["end"]) for s in selected):
            selected.append(cand)
        if len(selected) >= top_n:
            break
    selected.sort(key=lambda x: x["start"])
    return selected


def build_clip_srt(segments, clip_start, clip_end, srt_path):
    idx = 1
    with open(srt_path, "w", encoding="utf-8") as f:
        for seg in segments:
            if seg["end"] <= clip_start or seg["start"] >= clip_end:
                continue
            rel_start = max(0.0, seg["start"] - clip_start)
            rel_end = min(clip_end - clip_start, seg["end"] - clip_start)
            if rel_end - rel_start < 0.2:
                continue
            f.write(f"{idx}\n{format_srt_ts(rel_start)} --> {format_srt_ts(rel_end)}\n{seg['text']}\n\n")
            idx += 1
    return idx > 1


def generate_offline_copy(transcript_text):
    sentences = [s.strip() for s in re.split(r"[.!?]+", transcript_text) if len(s.strip().split()) >= 5]

    # Pick the most interesting sentence from the opening for the hook
    hook_candidates = sentences[:5] if sentences else [transcript_text[:90]]
    # Prefer sentences with questions, numbers, or strong words
    best_hook = max(hook_candidates, key=lambda s: (
        s.count("?") * 3 +
        len(re.findall(r"\d+", s)) * 2 +
        len(re.findall(r"\b(never|always|secret|truth|nobody|everyone|shocking|insane|crazy|wrong|actually|changed)\b", s.lower())) * 2 +
        len(s)
    ))
    hook = f'"{best_hook[:120].strip()}..." — this will change how you think about it 🤯'

    # Build a richer 4-5 sentence description
    desc_parts = []
    if len(sentences) >= 1:
        desc_parts.append(f"🔥 {sentences[0].strip()}.")
    if len(sentences) >= 2:
        desc_parts.append(f"\n\n{sentences[1].strip()}.")
    if len(sentences) >= 3:
        desc_parts.append(f" {sentences[2].strip()}.")
    if len(sentences) >= 4:
        desc_parts.append(f"\n\n💡 {sentences[3].strip()}.")
    desc_parts.append("\n\n👇 What's your take on this? Drop your honest thoughts below — I want to hear both sides!")
    description = "".join(desc_parts)

    words = re.findall(r"\b[a-zA-Z]{4,}\b", transcript_text.lower())
    top_words = [w for w, _ in Counter(w for w in words if w not in STOPWORDS).most_common(5)]
    base_tags = ["#shorts", "#viral", "#fyp", "#podcastclips", "#mustwatch", "#mindblown", "#trending", "#facts"]
    topic_tags = [f"#{w}" for w in top_words]
    hashtags = " ".join(dict.fromkeys(topic_tags + base_tags))[:200]
    return hook, description, hashtags


def get_secret(key, default=""):
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


with st.sidebar:
    st.header("AI Viral Detector (Recommended)")
    st.caption("Connect OmniRoute or any OpenAI-compatible API so an LLM picks real hooks & payoffs.")
    api_base = st.text_input("OpenAI-Compatible Base URL", value=get_secret("API_BASE"))
    api_key = st.text_input("API Key", type="password", value=get_secret("API_KEY"))
    model_name = st.text_input("Model ID", value=get_secret("MODEL_NAME"))
    st.divider()
    st.subheader("YouTube Auth (Only if Cloud IP Blocked)")
    po_token = st.text_input("Optional PO Token", value=get_secret("PO_TOKEN"))
    cookies_file = st.file_uploader("Optional YouTube cookies.txt", type=["txt"])

url = st.text_input("YouTube Video URL", placeholder="https://www.youtube.com/watch?v=...")
col1, col2 = st.columns(2)
with col1:
    top_n = st.slider("Number of clips", min_value=1, max_value=5, value=3)
with col2:
    burn_captions = st.checkbox("Burn captions onto video", value=True)

if st.button("Auto-Download, Cut & Clean Up", type="primary") and url:
    # Everything runs inside TemporaryDirectory so all temp files are auto-wiped on exit
    with tempfile.TemporaryDirectory() as tmpdir:
        cookie_args = []
        cookie_path = None
        if cookies_file is not None:
            cookie_path = os.path.join(tmpdir, "cookies.txt")
            with open(cookie_path, "wb") as cf:
                cf.write(cookies_file.getvalue())
            cookie_args = ["--cookies", cookie_path]

        with st.spinner("1/4 Fetching transcript and detecting viral moments..."):
            sub_res = subprocess.run(
                [
                    "yt-dlp",
                    *cookie_args,
                    *get_yt_dlp_js_args(),
                    "--ignore-no-formats-error",
                    "--skip-download",
                    "--write-auto-subs",
                    "--write-subs",
                    "--sub-langs", "en.*",
                    "--sub-format", "vtt",
                    "-o", os.path.join(tmpdir, "sub"),
                    url
                ],
                capture_output=True, text=True
            )
            vtt_files = glob.glob(os.path.join(tmpdir, "sub*.vtt"))
            if not vtt_files:
                st.error("No English subtitles found, or YouTube blocked transcript access.")
                if sub_res.stderr:
                    st.code(sub_res.stderr[-600:])
                st.stop()

            segments = parse_vtt_to_segments(vtt_files[0])
            for vf in vtt_files:
                safe_remove(vf)  # Delete raw subtitle files immediately after parsing

            highlights = []
            used_llm = False
            if api_base and api_key and model_name:
                try:
                    highlights = find_viral_highlights_llm(segments, top_n, api_base, api_key, model_name)
                    used_llm = bool(highlights)
                except Exception as e:
                    st.warning(f"LLM viral detector failed ({e}); falling back to offline hook-trigger scorer.")

            if not highlights:
                highlights = find_highlights_offline(segments, top_n=top_n)

        if not highlights:
            st.warning("Could not find highlight blocks between 35–75 seconds.")
            st.stop()

        full_video_path = os.path.join(tmpdir, "source.mp4")
        with st.spinner("2/4 Auto-downloading video from URL..."):
            ok, err_log = download_video_resilient(url, full_video_path, cookie_args, po_token)

        safe_remove(cookie_path)  # Immediately wipe temporary cookies file

        if not ok:
            st.error("YouTube blocked the server IP (HTTP 403) during video download. Add a valid `cookies.txt` or PO Token in the sidebar, or run locally via `streamlit run app.py`.")
            with st.expander("Show yt-dlp error log"):
                st.code(err_log[-800:] if err_log else "Unknown download error")
            st.stop()

        results = []
        for idx, h in enumerate(highlights, 1):
            start_str, end_str = format_ts(h["start"]), format_ts(h["end"])
            duration_sec = max(1.0, h["end"] - h["start"])
            raw_path = os.path.join(tmpdir, f"raw_{idx}.mp4")
            final_path = os.path.join(tmpdir, f"clip_{idx}.mp4")
            srt_path = os.path.join(tmpdir, f"clip_{idx}.srt")

            with st.spinner(f"3/4 Slicing & captioning viral clip {idx}/{len(highlights)} ({start_str} – {end_str})..."):
                cut_res = subprocess.run(
                    [
                        FFMPEG_BIN, "-y",
                        "-ss", str(h["start"]),
                        "-i", full_video_path,
                        "-t", str(duration_sec),
                        "-vf", "scale=-2:1080",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-b:a", "192k", "-ar", "48000",
                        "-c:a", "aac",
                        raw_path
                    ],
                    capture_output=True, text=True
                )

                if cut_res.returncode != 0 or not os.path.exists(raw_path):
                    safe_remove(raw_path)
                    continue

                has_srt = build_clip_srt(segments, h["start"], h["end"], srt_path)
                if burn_captions and has_srt:
                    escaped_srt = srt_path.replace("\\", "/").replace(":", "\\:")
                    style = "FontName=Arial,FontSize=22,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2.5,Shadow=1,Alignment=2,MarginV=36"
                    ff_res = subprocess.run(
                        [
                            FFMPEG_BIN, "-y", "-i", raw_path,
                            "-vf", f"subtitles='{escaped_srt}':force_style='{style}'",
                            "-c:a", "copy", final_path
                        ],
                        capture_output=True, text=True
                    )
                    if ff_res.returncode == 0 and os.path.exists(final_path):
                        safe_remove(raw_path)  # Auto-delete uncaptioned intermediate clip
                    else:
                        final_path = raw_path
                else:
                    final_path = raw_path

                safe_remove(srt_path)  # Auto-delete temporary SRT file

                if used_llm and h.get("hook"):
                    hook, description, hashtags = h["hook"], h["description"], h["hashtags"]
                else:
                    hook, description, hashtags = generate_offline_copy(h["text"])

                if os.path.exists(final_path):
                    with open(final_path, "rb") as f:
                        video_bytes = f.read()
                    safe_remove(final_path)  # Auto-delete clip from disk once loaded for download

                    results.append({
                        "idx": idx,
                        "time": f"{start_str} – {end_str}",
                        "score": h.get("score", 8.0),
                        "reason": h.get("reason", ""),
                        "video_bytes": video_bytes,
                        "hook": hook,
                        "description": description,
                        "hashtags": hashtags,
                        "transcript": h["text"],
                    })

        # 4/4 Immediately delete the full downloaded source video (unwanted full file)
        with st.spinner("4/4 Auto-deleting full source video and temporary files..."):
            safe_remove(full_video_path)

        st.session_state["clips"] = results

if st.session_state.get("clips"):
    st.success(f"Done! {len(st.session_state['clips'])} viral clips ready — full source video and temporary files were automatically deleted.")
    for item in st.session_state["clips"]:
        st.divider()
        st.subheader(f"Clip {item['idx']} ({item['time']}) — Virality Score: {item['score']}/10")
        if item.get("reason"):
            st.info(f"**Why this moment works:** {item['reason']}")
        st.video(item["video_bytes"])

        st.markdown(f"**🎣 Hook:**\n> {item['hook']}")
        st.markdown(f"**📝 Description / Caption:**")
        st.markdown(item['description'])
        st.markdown(f"**🏷️ Hashtags:**\n\n`{item['hashtags']}`")

        full_post_copy = f"{item['hook']}\n\n{item['description']}\n\n{item['hashtags']}"
        with st.expander("📋 Copy Full Post Text & Transcript"):
            st.code(full_post_copy, language="text")
            st.caption("Clip Transcript:")
            st.write(item["transcript"])

        st.download_button(
            label=f"⬇️ Download clip_{item['idx']}.mp4",
            data=item["video_bytes"],
            file_name=f"clip_{item['idx']}.mp4",
            mime="video/mp4",
            key=f"dl_video_{item['idx']}"
        )