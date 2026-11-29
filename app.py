import os
import re
import glob
import json
import tempfile
import subprocess
from collections import Counter
from datetime import timedelta
import streamlit as st

st.set_page_config(page_title="Auto Video Clipper", page_icon="✂️", layout="centered")
st.title("✂️ Auto Video Clipper + Hooks & Captions")
st.write("Paste a video URL to extract the best 35–75s clips with burned-in captions, hooks, descriptions, and hashtags.")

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


def find_highlights(segments, min_dur=35, max_dur=75, top_n=4):
    candidates = []
    n = len(segments)
    for i in range(n):
        start = segments[i]["start"]
        words = []
        for j in range(i, n):
            end = segments[j]["end"]
            words.append(segments[j]["text"])
            dur = end - start
            if dur >= min_dur:
                if dur <= max_dur:
                    full_text = " ".join(words)
                    score = len(full_text.split()) / max(dur, 1)
                    candidates.append({
                        "start": start, "end": end, "duration": dur,
                        "text": full_text, "score": score
                    })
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


def build_clip_srt(segments, clip_start, clip_end, srt_path):
    """Creates a relative-timestamp .srt subtitle file for the sliced clip."""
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


def generate_social_copy(transcript_text, api_base="", api_key="", model_name=""):
    """Generates hook, description, and hashtags via LLM if configured, else offline heuristic."""
    if api_base and api_key and model_name:
        try:
            from openai import OpenAI
            client = OpenAI(base_url=api_base, api_key=api_key)
            prompt = (
                "Write a viral short-form video hook, a 2-sentence engaging description, "
                "and 8 relevant hashtags for this clip transcript. "
                'Return ONLY valid JSON: {"hook": "...", "description": "...", "hashtags": "#tag1 #tag2 ..."}\n\n'
                f"Transcript:\n{transcript_text[:2500]}"
            )
            resp = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = resp.choices[0].message.content.strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            data = json.loads(raw)
            return data.get("hook", ""), data.get("description", ""), data.get("hashtags", "")
        except Exception:
            pass

    # Zero-cost offline fallback
    sentences = [s.strip() for s in re.split(r"[.!?]+", transcript_text) if len(s.strip().split()) >= 5]
    hook_sentence = max(sentences[:5], key=len) if sentences else transcript_text[:90]
    hook = f"Wait until you hear this: \"{hook_sentence[:110].strip()}...\""

    summary_body = ". ".join(sentences[:2]) if len(sentences) >= 2 else transcript_text[:220]
    description = f"{summary_body.strip()}.\n\nWhat do you think about this take? Drop your thoughts below 👇"

    words = re.findall(r"\b[a-zA-Z]{4,}\b", transcript_text.lower())
    top_words = [w for w, _ in Counter(w for w in words if w not in STOPWORDS).most_common(5)]
    base_tags = ["#clips", "#viral", "#fyp", "#podcastclips", "#mustwatch"]
    topic_tags = [f"#{w}" for w in top_words]
    hashtags = " ".join(dict.fromkeys(topic_tags + base_tags))[:160]

    return hook, description, hashtags


def get_secret(key, default=""):
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


# Sidebar optional AI copywriter settings
with st.sidebar:
    st.header("Optional AI Copywriter")
    st.caption("Leave blank to use the built-in zero-token hook & hashtag generator.")
    api_base = st.text_input("OpenAI-Compatible Base URL", value=get_secret("API_BASE"))
    api_key = st.text_input("API Key", type="password", value=get_secret("API_KEY"))
    model_name = st.text_input("Model ID", value=get_secret("MODEL_NAME"))

url = st.text_input("Video URL", placeholder="https://www.youtube.com/watch?v=...")
col1, col2 = st.columns(2)
with col1:
    top_n = st.slider("Number of clips", min_value=1, max_value=5, value=3)
with col2:
    burn_captions = st.checkbox("Burn captions onto video", value=True)

if st.button("Find & Cut Best Clips", type="primary") and url:
    with tempfile.TemporaryDirectory() as tmpdir:
        with st.spinner("Fetching subtitles and finding best moments..."):
            sub_res = subprocess.run(
                [
                    "yt-dlp", "--skip-download", "--write-auto-subs", "--write-subs",
                    "--sub-langs", "en.*", "--sub-format", "vtt",
                    "-o", os.path.join(tmpdir, "sub"), url
                ],
                capture_output=True, text=True
            )
            vtt_files = glob.glob(os.path.join(tmpdir, "sub*.vtt"))
            if not vtt_files:
                st.error("No English subtitles found, or the server IP was blocked by YouTube.")
                if sub_res.stderr:
                    st.code(sub_res.stderr[-600:])
                st.stop()

            segments = parse_vtt_to_segments(vtt_files[0])
            highlights = find_highlights(segments, top_n=top_n)

        if not highlights:
            st.warning("Could not find highlight blocks between 35–75 seconds.")
            st.stop()

        results = []
        for idx, h in enumerate(highlights, 1):
            start_str, end_str = format_ts(h["start"]), format_ts(h["end"])
            raw_path = os.path.join(tmpdir, f"raw_{idx}.mp4")
            final_path = os.path.join(tmpdir, f"clip_{idx}.mp4")
            srt_path = os.path.join(tmpdir, f"clip_{idx}.srt")

            with st.spinner(f"Cutting & captioning Clip {idx} ({start_str} – {end_str})..."):
                subprocess.run(
                    [
                        "yt-dlp", "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]",
                        "--download-sections", f"*{start_str}-{end_str}",
                        "--force-keyframes-at-cuts", "-o", raw_path, url
                    ],
                    check=True
                )

                has_srt = build_clip_srt(segments, h["start"], h["end"], srt_path)
                if burn_captions and has_srt and os.path.exists(raw_path):
                    # Burn styled subtitles directly into the MP4
                    escaped_srt = srt_path.replace("\\", "/").replace(":", "\\:")
                    style = "FontName=Arial,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=28"
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", raw_path,
                            "-vf", f"subtitles='{escaped_srt}':force_style='{style}'",
                            "-c:a", "copy", final_path
                        ],
                        check=True
                    )
                else:
                    final_path = raw_path

                hook, description, hashtags = generate_social_copy(
                    h["text"], api_base=api_base, api_key=api_key, model_name=model_name
                )

                if os.path.exists(final_path):
                    with open(final_path, "rb") as f:
                        video_bytes = f.read()
                    results.append({
                        "idx": idx,
                        "time": f"{start_str} – {end_str}",
                        "video_bytes": video_bytes,
                        "hook": hook,
                        "description": description,
                        "hashtags": hashtags,
                        "transcript": h["text"],
                    })

        st.session_state["clips"] = results

# Display generated clips from session_state so downloads don't clear the page
if st.session_state.get("clips"):
    st.success(f"Ready! {len(st.session_state['clips'])} clips generated.")
    for item in st.session_state["clips"]:
        st.divider()
        st.subheader(f"Clip {item['idx']} ({item['time']})")
        st.video(item["video_bytes"])

        st.markdown(f"**🎣 Best Hook:** {item['hook']}")
        st.markdown(f"**📝 Description:**\n{item['description']}")
        st.markdown(f"**🏷️ Best Hashtags:** `{item['hashtags']}`")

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