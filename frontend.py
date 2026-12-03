import os
import io
import csv
import json
import uuid
import base64
import hashlib
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
import streamlit as st
import requests

try:
    from gtts import gTTS
    HAS_GTTS = True
except ImportError:
    HAS_GTTS = False

try:
    from pypdf import PdfReader
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False


def get_groq_api_key() -> str:
    try:
        if "GROQ_API_KEY" in st.secrets and st.secrets["GROQ_API_KEY"]:
            return str(st.secrets["GROQ_API_KEY"]).strip()
    except Exception:
        pass
    return (os.getenv("GROQ_API_KEY") or "").strip()


SESSIONS_FILE = "chat_sessions.json"
PROFILE_FILE = "user_profile.json"
DEFAULT_GREETING = [
    {
        "role": "assistant",
        "content": "Hi! This is **QueryMind AI**. Ask me anything."
    }
]


def load_profile() -> dict:
    if os.path.exists(PROFILE_FILE):
        try:
            with open(PROFILE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and data.get("name"):
                    return {
                        "name": str(data["name"]).strip(),
                        "email": str(data.get("email", "")).strip(),
                    }
        except Exception:
            pass
    return {"name": "siva krishna", "email": ""}


def save_profile(profile: dict):
    try:
        with open(PROFILE_FILE, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Profile save warning: {e}")


def get_initials(name: str) -> str:
    parts = [p[0].upper() for p in (name or "U").strip().split() if p]
    return "".join(parts[:2]) or "U"


def load_sessions() -> dict:
    if os.path.exists(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and len(data) > 0:
                    return data
        except Exception:
            pass
    first_id = str(uuid.uuid4())[:8]
    return {first_id: {"title": "New Chat", "messages": DEFAULT_GREETING.copy()}}


def save_sessions(sessions: dict):
    """Save chat sessions to disk while keeping JSON lightweight for fast UI loading"""
    try:
        lightweight = {}
        for sid, sdata in sessions.items():
            clean_msgs = []
            for m in sdata.get("messages", []):
                m_copy = {
                    k: v for k, v in m.items()
                    if k not in ("uploaded_image_b64", "edited_image_b64", "edited_video_b64", "edited_audio_b64")
                }
                clean_msgs.append(m_copy)
            lightweight[sid] = {
                "title": sdata.get("title", "New Chat"),
                "messages": clean_msgs,
            }
        with open(SESSIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(lightweight, f, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        print(f"Session save warning: {e}")


def build_chat_markdown(session_obj: dict) -> str:
    title = session_obj.get("title", "QueryMind AI Chat")
    lines = [f"# {title}", ""]
    for msg in session_obj.get("messages", []):
        role_label = "Assistant (QueryMind AI)" if msg.get("role") == "assistant" else "User"
        lines.append(f"### {role_label}")
        lines.append(msg.get("content", ""))
        if msg.get("sql"):
            lines.append("\n```sql")
            lines.append(msg["sql"])
            lines.append("```")
        lines.append("")
    return "\n".join(lines).strip()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_image_bytes(url: str) -> bytes | None:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = resp.read()
            return data if data else None
    except Exception:
        return None


def text_to_speech_bytes(text: str) -> bytes | None:
    if not HAS_GTTS:
        return None
    clean_text = text.replace("**", "").replace("*", "").replace("#", "").replace("`", "")
    is_telugu = any("\u0c00" <= ch <= "\u0c7f" for ch in clean_text)
    lang = "te" if is_telugu else "en"
    tts = gTTS(text=clean_text[:800], lang=lang, slow=False)
    buf = io.BytesIO()
    tts.write_to_fp(buf)
    buf.seek(0)
    return buf.read()


def _clean_image_query(q: str) -> str:
    text = (q or "").strip()
    prefixes = [
        "[Search the web with images]",
        "[Search the web]",
        "[Disease Prediction]",
        "[Query our PostgreSQL database]",
        "[Answer as a coding assistant]",
    ]
    for p in prefixes:
        if text.startswith(p):
            text = text[len(p):].strip()
    cleaned = re.sub(
        r"\b(image|images|photo|photos|picture|pictures|wallpaper|wallpapers|pic|pics|eimages|show|me|please|find|search)\b",
        " ",
        text.lower(),
    )
    compact = re.sub(r"\s+", " ", cleaned).strip()
    return compact or "good evening sunset"


def _has_image_ext(url: str) -> bool:
    try:
        path = urllib.parse.urlparse(url).path.lower()
        return path.endswith((".jpg", ".jpeg", ".png", ".webp"))
    except Exception:
        return False


def _fallback_seed_images(clean_query: str, exclude_urls: set[str], limit: int = 3) -> list[str]:
    slug = urllib.parse.quote(clean_query.replace(" ", "-"))
    candidates = [
        f"https://picsum.photos/seed/{slug}-1/800/520",
        f"https://picsum.photos/seed/{slug}-2/800/520",
        f"https://picsum.photos/seed/{slug}-3/800/520",
        f"https://picsum.photos/seed/{slug}-4/800/520",
    ]
    chosen = [u for u in candidates if u not in exclude_urls]
    return (chosen or candidates)[:limit]


class _DDGLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            attr_map = dict(attrs)
            href = str(attr_map.get("href") or "")
            if "uddg=" in href:
                q_part = href.split("uddg=", 1)[1].split("&", 1)[0]
                decoded = urllib.parse.unquote(q_part)
                if decoded.startswith("http"):
                    self.links.append(decoded)


def search_web_images(query: str, exclude_urls: list[str] | None = None, limit: int = 3) -> list[str]:
    clean_q = _clean_image_query(query)
    excluded = set(exclude_urls or [])
    found: list[str] = []

    # 1. Wikimedia Commons API
    try:
        wm = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": clean_q,
                "gsrnamespace": "6",
                "gsrlimit": "10",
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": "600",
                "format": "json",
            },
            headers={"User-Agent": "QueryMindAI/1.0"},
            timeout=7,
        )
        if wm.status_code == 200:
            pages = (wm.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                if not isinstance(page, dict):
                    continue
                ii_list = page.get("imageinfo") or []
                if ii_list and isinstance(ii_list[0], dict):
                    img_u = str(ii_list[0].get("thumburl") or ii_list[0].get("url") or "").strip()
                    if img_u and img_u not in excluded and img_u not in found and _has_image_ext(img_u):
                        found.append(img_u)
                        if len(found) >= limit:
                            return found[:limit]
    except Exception:
        pass

    # 2. DuckDuckGo HTML fallback for direct image links
    if len(found) < limit:
        try:
            r = requests.post(
                "https://html.duckduckgo.com/html/",
                data={"q": f"{clean_q} filetype:jpg OR filetype:png", "kl": "in-en"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=7,
            )
            if r.status_code == 200:
                parser = _DDGLinkParser()
                parser.feed(r.text)
                for u in parser.links:
                    if u not in excluded and u not in found and _has_image_ext(u):
                        found.append(u)
                        if len(found) >= limit:
                            break
        except Exception:
            pass

    # 3. Reliable fallback images so UI stays populated
    if len(found) < limit:
        for fb_url in _fallback_seed_images(clean_q, excluded | set(found), limit=limit - len(found)):
            if fb_url not in found:
                found.append(fb_url)

    return found[:limit]


def call_groq_chat(messages_payload: list[dict], model: str = "llama-3.3-70b-versatile", temperature: float = 0.4) -> str:
    api_key = get_groq_api_key()
    if not api_key:
        return "⚠️ `GROQ_API_KEY` set చేయలేదు. Streamlit Cloud **Secrets** లో `GROQ_API_KEY = \"gsk_...\"` add చేయండి."

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    models_to_try = [model, "llama-3.1-8b-instant"]
    last_err = ""
    for m in models_to_try:
        try:
            res = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json={"model": m, "messages": messages_payload, "temperature": temperature},
                timeout=30,
            )
            if res.status_code == 200:
                data = res.json()
                choices = data.get("choices") or []
                if choices:
                    return str((choices[0].get("message") or {}).get("content") or "").strip()
            last_err = f"({m} -> {res.status_code}): {res.text[:160]}"
        except Exception as e:
            last_err = f"({m}): {e}"
    return f"Groq request failed: {last_err}"


def transcribe_with_groq(audio_bytes: bytes, filename: str = "voice.wav") -> str:
    api_key = get_groq_api_key()
    if not api_key:
        return ""
    try:
        res = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (filename, audio_bytes, "audio/wav")},
            data={"model": "whisper-large-v3-turbo"},
            timeout=30,
        )
        if res.status_code == 200:
            return str(res.json().get("text") or "").strip()
    except Exception:
        pass
    return ""


def analyze_image_with_groq(img_bytes: bytes, mime_type: str, question: str) -> str:
    api_key = get_groq_api_key()
    if not api_key:
        return "⚠️ `GROQ_API_KEY` set చేయలేదు."
    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    data_url = f"data:{mime_type};base64,{b64_img}"
    payload = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    return call_groq_chat(payload, model="meta-llama/llama-4-scout-17b-16e-instruct", temperature=0.4)


def run_local_chat(question: str, history: list[dict], forced_image_mode: bool = False, web_search_mode: bool = False) -> dict:
    q_low = question.lower()
    is_disease = question.startswith("[Disease Prediction]") or any(
        w in q_low for w in ["disease", "symptom", "fever", "cough", "headache", "pain", "infection"]
    )
    is_img = forced_image_mode or question.startswith("[Search the web with images]") or any(
        w in q_low for w in ["image", "images", "eimages", "photo", "photos", "picture", "wallpaper", "show pic"]
    )

    if is_img:
        clean_q = _clean_image_query(question)
        imgs = search_web_images(clean_q, limit=3)
        ans = f"Here are image results for **{clean_q}**:" if imgs else f"No matching images found right now for **{clean_q}**."
        return {"answer": ans, "web_images": imgs}

    if is_disease:
        clean_q = question.replace("[Disease Prediction]", "").strip()
        sys_msg = (
            "You are QueryMind AI Health Assistant. List possible conditions in clear bullet points, "
            "general precautions/self-care, and red-flag symptoms requiring urgent care. "
            "Remind the user that this is informational and not a medical diagnosis."
        )
        msgs = [{"role": "system", "content": sys_msg}]
        for h in history[-6:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
        msgs.append({"role": "user", "content": clean_q})
        return {"answer": call_groq_chat(msgs, temperature=0.35), "web_images": []}

    sys_msg = (
        "You are QueryMind AI, a helpful, clear AI assistant. "
        "Format responses cleanly using Markdown and code blocks where helpful."
    )
    if web_search_mode:
        sys_msg += " Provide structured key facts, verified details, and note when live external verification is needed."

    msgs = [{"role": "system", "content": sys_msg}]
    for h in history[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
    msgs.append({"role": "user", "content": question})
    return {"answer": call_groq_chat(msgs, temperature=0.4), "web_images": []}


def run_local_file_analysis(fname: str, raw_bytes: bytes, mime_t: str, question: str) -> dict:
    low_name = fname.lower()
    if mime_t.startswith("image/") or low_name.endswith((".png", ".jpg", ".jpeg", ".webp")):
        ans = analyze_image_with_groq(raw_bytes, mime_t or "image/jpeg", question)
        return {"answer": ans}

    if low_name.endswith(".pdf") or mime_t == "application/pdf":
        if not HAS_PYPDF:
            return {"answer": "Install `pypdf` in `requirements.txt` to read PDF files."}
        reader = PdfReader(io.BytesIO(raw_bytes))
        doc_text = "\n".join([(p.extract_text() or "") for p in reader.pages]).strip()
        if not doc_text:
            return {"answer": "No readable text found inside this PDF."}
        msgs = [
            {"role": "system", "content": "You are QueryMind AI. Summarize and answer questions based on the document content clearly."},
            {"role": "user", "content": f"Document ({fname}):\n{doc_text[:15000]}\n\nQuestion: {question}"},
        ]
        return {"answer": call_groq_chat(msgs, temperature=0.35)}

    if low_name.endswith(".csv") or mime_t == "text/csv":
        decoded = raw_bytes.decode("utf-8", errors="ignore")
        rows = list(csv.reader(io.StringIO(decoded)))
        preview = "\n".join([", ".join(r) for r in rows[:100]])
        msgs = [
            {"role": "system", "content": "You are QueryMind AI. Analyze this CSV data clearly."},
            {"role": "user", "content": f"CSV ({fname}):\n{preview[:15000]}\n\nQuestion: {question}"},
        ]
        return {"answer": call_groq_chat(msgs, temperature=0.35)}

    decoded_text = raw_bytes.decode("utf-8", errors="ignore")
    msgs = [
        {"role": "system", "content": "You are QueryMind AI. Analyze the file content clearly."},
        {"role": "user", "content": f"File ({fname}):\n{decoded_text[:15000]}\n\nQuestion: {question}"},
    ]
    return {"answer": call_groq_chat(msgs, temperature=0.35)}


st.set_page_config(
    page_title="QueryMind AI",
    page_icon="🧠",
    layout="wide",
    initial_sidebar_state="expanded"
)

st.markdown("""
<style>
    .block-container {
        max-width: 920px;
        padding-top: 2.6rem;
        padding-bottom: 4rem;
    }
    .hero-box {
        background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
        padding: 1.5rem 2.2rem;
        border-radius: 24px;
        color: white;
        margin: 0.75rem 0 1.4rem 0;
        border: 1.5px solid #3b82f6;
        box-shadow: 0 8px 24px rgba(15, 23, 42, 0.25);
        overflow: hidden;
        box-sizing: border-box;
    }
    .hero-title {
        font-size: 2rem;
        font-weight: 700;
        line-height: 1.25;
        padding-bottom: 2px;
        margin: 0;
        background: linear-gradient(90deg, #38bdf8, #818cf8);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
    }
    .hero-sub {
        color: #94a3b8;
        font-size: 0.95rem;
        line-height: 1.45;
        margin-top: 0.35rem;
    }
    .stButton > button, .stDownloadButton > button {
        border-radius: 12px;
        font-weight: 500;
    }

    section[data-testid="stSidebar"] .block-container {
        padding-top: 1.2rem !important;
        padding-left: 0.9rem !important;
        padding-right: 0.9rem !important;
    }
    .sb-top-brand {
        display: flex;
        align-items: center;
        gap: 0.55rem;
        font-size: 1.25rem;
        font-weight: 700;
        color: #0f172a;
        margin-bottom: 0.85rem;
    }
    .sb-group-title {
        font-size: 0.78rem;
        font-weight: 600;
        color: #64748b;
        margin: 0.55rem 0 0.35rem 0.25rem;
    }

    .st-key-new_chat_btn button {
        background: transparent !important;
        color: #1e293b !important;
        border: none !important;
        border-radius: 999px !important;
        padding: 0.5rem 0.75rem !important;
        font-weight: 600 !important;
        font-size: 0.92rem !important;
        text-align: left !important;
        justify-content: flex-start !important;
        box-shadow: none !important;
        height: auto !important;
        min-height: 36px !important;
        transition: background-color 0.15s ease, color 0.15s ease !important;
    }
    .st-key-new_chat_btn button:hover {
        background-color: #f1f5f9 !important;
        color: #0f172a !important;
    }

    section[data-testid="stSidebar"] button[kind="secondary"] {
        text-align: left !important;
        justify-content: flex-start !important;
        background-color: transparent !important;
        border: none !important;
        color: #334155 !important;
        border-radius: 999px !important;
        padding: 0.42rem 0.75rem !important;
        font-size: 0.86rem !important;
        font-weight: 400 !important;
        box-shadow: none !important;
        height: auto !important;
        min-height: 34px !important;
        transition: background-color 0.15s ease !important;
    }
    section[data-testid="stSidebar"] button[kind="secondary"]:hover {
        background-color: #f1f5f9 !important;
        color: #0f172a !important;
    }

    section[data-testid="stSidebar"] button[kind="primary"] {
        text-align: left !important;
        justify-content: flex-start !important;
        background: #e8eefc !important;
        background-color: #e8eefc !important;
        border: none !important;
        color: #0f172a !important;
        border-radius: 999px !important;
        padding: 0.42rem 0.75rem !important;
        font-size: 0.86rem !important;
        font-weight: 600 !important;
        box-shadow: none !important;
        width: 100% !important;
        height: auto !important;
        min-height: 34px !important;
    }
    section[data-testid="stSidebar"] button[kind="primary"]:hover {
        background: #dce6fb !important;
        transform: none !important;
        box-shadow: none !important;
    }

    section[data-testid="stSidebar"] div[data-testid="column"]:last-child button {
        background: transparent !important;
        border: none !important;
        color: #64748b !important;
        padding: 0.25rem !important;
        font-size: 0.85rem !important;
        box-shadow: none !important;
        min-width: 28px !important;
        width: 28px !important;
        height: 28px !important;
    }
    section[data-testid="stSidebar"] div[data-testid="column"]:last-child button:hover {
        color: #0f172a !important;
        background: #f1f5f9 !important;
    }

    .sb-profile-footer {
        margin-top: 0.65rem;
        padding: 0.55rem 0.65rem;
        border-radius: 14px;
        background-color: #f8fafc;
        border: 1px solid #e2e8f0;
        display: flex;
        align-items: center;
        justify-content: space-between;
        min-width: 0;
    }
    .sb-profile-info {
        min-width: 0;
        flex: 1;
    }
    .sb-profile-name {
        font-size: 0.88rem;
        font-weight: 600;
        color: #0f172a;
        line-height: 1.25;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .sb-profile-plan {
        font-size: 0.73rem;
        color: #64748b;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    [data-testid="stImage"] img {
        max-height: 260px;
        object-fit: contain;
        border-radius: 10px;
    }
    div[data-testid="stDialog"] [data-testid="stImage"] img {
        max-height: 78vh !important;
        width: 100% !important;
        object-fit: contain !important;
    }

    .st-key-plus_toggle_btn button {
        border-radius: 50% !important;
        width: 40px !important;
        height: 40px !important;
        min-width: 40px !important;
        padding: 0 !important;
        border: 1px solid #cbd5e1 !important;
        background-color: #f8fafc !important;
        color: #1e293b !important;
        font-size: 1.35rem !important;
        font-weight: 500 !important;
        line-height: 1 !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
        box-shadow: 0 2px 6px rgba(0, 0, 0, 0.05) !important;
        transition: all 0.15s ease !important;
    }
    .st-key-plus_toggle_btn button:hover {
        background-color: #e2e8f0 !important;
        border-color: #4285f4 !important;
        color: #1a73e8 !important;
        transform: scale(1.06);
    }

    div[data-testid="InputInstructions"],
    div[data-testid="stTextInput"] small {
        display: none !important;
        visibility: hidden !important;
    }

    div[data-testid="stTextInput"] > div,
    div[data-testid="stTextInput"] > div > div,
    div[data-testid="stTextInput"] div[data-baseweb="input"],
    div[data-testid="stTextInput"] div[data-baseweb="base-input"] {
        border-radius: 30px !important;
    }
    div[data-testid="stTextInput"] div[data-baseweb="input"] {
        border: 1px solid #cbd5e1 !important;
        background-color: #f8fafc !important;
        padding: 4px 18px !important;
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.05) !important;
        transition: border-color 0.2s ease, box-shadow 0.2s ease !important;
    }
    div[data-testid="stTextInput"] div[data-baseweb="input"]:focus-within {
        border-color: #4285f4 !important;
        background-color: #ffffff !important;
        box-shadow: 0 3px 12px rgba(66, 133, 244, 0.16) !important;
    }
    div[data-testid="stTextInput"] input {
        border: none !important;
        background: transparent !important;
        font-size: 0.98rem !important;
    }

    [data-testid="stAudioInput"] {
        width: 38px !important;
        min-width: 38px !important;
        max-width: 38px !important;
        overflow: hidden !important;
    }
    [data-testid="stAudioInput"] > div {
        background: transparent !important;
        border: none !important;
        box-shadow: none !important;
        padding: 0 !important;
        width: 38px !important;
        min-height: 38px !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
    }
    [data-testid="stAudioInput"] button {
        background: transparent !important;
        border: none !important;
        box-shadow: none !important;
        outline: none !important;
        width: 36px !important;
        height: 36px !important;
        padding: 0 !important;
        color: #475569 !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
    }
    [data-testid="stAudioInput"] button:hover {
        background: transparent !important;
        color: #1a73e8 !important;
        transform: scale(1.12);
    }
    [data-testid="stAudioInput"] canvas,
    [data-testid="stAudioInput"] [data-testid="stAudioInputWaveformTimeCode"] {
        display: none !important;
    }

    button[kind="primary"] {
        border-radius: 50% !important;
        width: 40px !important;
        height: 40px !important;
        min-width: 40px !important;
        padding: 0 !important;
        background: linear-gradient(135deg, #1a73e8, #4285f4) !important;
        border: none !important;
        color: white !important;
        font-size: 1.05rem !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
        box-shadow: 0 2px 6px rgba(26, 115, 232, 0.35) !important;
        transition: transform 0.15s ease, box-shadow 0.15s ease !important;
    }
    button[kind="primary"]:hover {
        transform: scale(1.06) !important;
        box-shadow: 0 4px 10px rgba(26, 115, 232, 0.45) !important;
    }
</style>
""", unsafe_allow_html=True)

if "user_profile" not in st.session_state:
    st.session_state.user_profile = load_profile()

if "sessions" not in st.session_state:
    existing = load_sessions()
    cleaned = {
        k: v for k, v in existing.items()
        if not (v.get("title") == "New Chat" and len(v.get("messages", [])) <= 1)
    }
    fresh_id = str(uuid.uuid4())[:8]
    st.session_state.sessions = {
        fresh_id: {"title": "New Chat", "messages": DEFAULT_GREETING.copy()},
        **cleaned,
    }
    st.session_state.current_session_id = fresh_id

if st.session_state.current_session_id not in st.session_state.sessions:
    st.session_state.current_session_id = list(st.session_state.sessions.keys())[0]

if "last_audio_hash" not in st.session_state:
    st.session_state.last_audio_hash = None
if "input_counter" not in st.session_state:
    st.session_state.input_counter = 0
if "show_plus_menu" not in st.session_state:
    st.session_state.show_plus_menu = False
if "selected_mode" not in st.session_state:
    st.session_state.selected_mode = "✨ Auto (Smart AI)"

sid_now = st.session_state.current_session_id
current_session = st.session_state.sessions[sid_now]


@st.dialog("🔐 Login to QueryMind AI")
def show_login_dialog(current_profile: dict):
    with st.form("querymind_login_form", clear_on_submit=False):
        name_val = st.text_input(
            "Your Name",
            value=current_profile.get("name", ""),
            placeholder="Enter your name (e.g., Paidi Sivakrishna)",
        )
        email_val = st.text_input(
            "Email (optional)",
            value=current_profile.get("email", ""),
            placeholder="name@example.com",
        )
        col_sub, col_out = st.columns([0.65, 0.35])
        with col_sub:
            submitted = st.form_submit_button("Save & Continue", type="primary", use_container_width=True)
        with col_out:
            signed_out = st.form_submit_button("Guest", use_container_width=True)

    if submitted:
        clean_name = (name_val or "").strip()
        if not clean_name:
            st.warning("Please enter your name to login.")
        else:
            st.session_state.user_profile = {
                "name": clean_name,
                "email": (email_val or "").strip(),
            }
            save_profile(st.session_state.user_profile)
            st.rerun()

    if signed_out:
        st.session_state.user_profile = {"name": "Guest User", "email": ""}
        save_profile(st.session_state.user_profile)
        st.rerun()


@st.dialog("🖼️ Full Size Photo", width="large")
def show_full_image_dialog(img_bytes: bytes):
    st.image(img_bytes, use_container_width=True)
    st.download_button(
        "⬇️ Download Photo (PNG)",
        data=img_bytes,
        file_name="querymind_photo.png",
        mime="image/png",
        use_container_width=True,
    )


# Sidebar
with st.sidebar:
    st.markdown('<div class="sb-top-brand">✦ QueryMind AI</div>', unsafe_allow_html=True)

    if st.button("📝  New chat", key="new_chat_btn", use_container_width=True):
        new_id = str(uuid.uuid4())[:8]
        st.session_state.sessions = {
            new_id: {"title": "New Chat", "messages": DEFAULT_GREETING.copy()},
            **st.session_state.sessions,
        }
        st.session_state.current_session_id = new_id
        save_sessions(st.session_state.sessions)
        st.rerun()

    st.markdown('<div class="sb-group-title">Recent</div>', unsafe_allow_html=True)

    for sid, sdata in list(st.session_state.sessions.items()):
        c1, c2 = st.columns([0.86, 0.14], vertical_alignment="center")
        is_active = sid == st.session_state.current_session_id
        label = f"{sdata['title'][:28]}"
        btn_type = "primary" if is_active else "secondary"
        with c1:
            if st.button(label, key=f"sel_{sid}", use_container_width=True, type=btn_type):
                st.session_state.current_session_id = sid
                st.rerun()
        with c2:
            if st.button("×", key=f"del_{sid}", use_container_width=True, help="Delete chat"):
                del st.session_state.sessions[sid]
                if not st.session_state.sessions:
                    fresh_id = str(uuid.uuid4())[:8]
                    st.session_state.sessions[fresh_id] = {
                        "title": "New Chat",
                        "messages": DEFAULT_GREETING.copy(),
                    }
                st.session_state.current_session_id = list(st.session_state.sessions.keys())[0]
                save_sessions(st.session_state.sessions)
                st.rerun()

    st.divider()

    st.download_button(
        "⬇️ Export Chat (.md)",
        data=build_chat_markdown(current_session).encode("utf-8"),
        file_name=f"{current_session.get('title', 'querymind_chat').replace(' ', '_')[:24]}.md",
        mime="text/markdown",
        use_container_width=True,
    )

    active_user = st.session_state.user_profile
    active_name = active_user.get("name") or "Guest User"
    active_sub = active_user.get("email") or "QueryMind AI • Pro"
    initials = get_initials(active_name)

    p_left, p_right = st.columns([0.80, 0.20], vertical_alignment="center")
    with p_left:
        st.markdown(f"""
        <div class="sb-profile-footer">
            <div style="display:flex; align-items:center; gap:0.55rem; min-width:0; width:100%;">
                <div style="
                    width:32px; height:32px; border-radius:50%; flex-shrink:0;
                    background:linear-gradient(135deg,#2563eb,#4f46e5);
                    color:#fff; font-size:0.78rem; font-weight:700;
                    display:flex; align-items:center; justify-content:center;
                ">{initials}</div>
                <div class="sb-profile-info">
                    <div class="sb-profile-name">{active_name}</div>
                    <div class="sb-profile-plan" title="{active_sub}">{active_sub}</div>
                </div>
            </div>
        </div>
        """, unsafe_allow_html=True)
    with p_right:
        if st.button("⚙️", key="open_login_btn", help="Login / Switch User", use_container_width=True):
            show_login_dialog(active_user)

# Top Hero Header
st.markdown("""
<div class="hero-box">
    <div class="hero-title">🧠 QueryMind AI</div>
    <div class="hero-sub">Upload media & files (+) • Image & doc analysis • Disease prediction • Text or 🎙️ voice</div>
</div>
""", unsafe_allow_html=True)

st.divider()


def render_web_images(images: list, msg_idx: int, user_query: str):
    clean_q = _clean_image_query(user_query)
    if images and isinstance(images, list):
        items_to_show = images[:3]
        if items_to_show:
            cols = st.columns(3)
            for idx, url in enumerate(items_to_show):
                with cols[idx % 3]:
                    img_bytes = fetch_image_bytes(url)
                    try:
                        if img_bytes:
                            st.image(img_bytes, width=200)
                            v_col, d_col = st.columns(2)
                            with v_col:
                                if st.button("🔍 View", key=f"view_web_{msg_idx}_{idx}", use_container_width=True):
                                    show_full_image_dialog(img_bytes)
                            with d_col:
                                st.download_button(
                                    "⬇️ Save",
                                    data=img_bytes,
                                    file_name=f"querymind_img_{idx + 1}.jpg",
                                    mime="image/jpeg",
                                    key=f"dl_web_{msg_idx}_{idx}",
                                    use_container_width=True,
                                )
                        else:
                            st.image(url, width=200)
                    except Exception:
                        pass

        if st.button("🔄 Regenerate Images", key=f"regen_{msg_idx}"):
            with st.spinner("Fetching new images..."):
                new_imgs = search_web_images(clean_q, exclude_urls=images, limit=3)
                if new_imgs:
                    current_session["messages"][msg_idx]["web_images"] = new_imgs
                    save_sessions(st.session_state.sessions)
                    st.rerun()


for m_idx, msg in enumerate(current_session["messages"]):
    avatar = "🧠" if msg["role"] == "assistant" else "👤"
    with st.chat_message(msg["role"], avatar=avatar):
        if msg.get("uploaded_image_b64"):
            try:
                st.image(base64.b64decode(msg["uploaded_image_b64"]), width=180)
            except Exception:
                pass

        st.markdown(msg["content"])

        if msg.get("web_images"):
            prev_q = current_session["messages"][m_idx - 1]["content"] if m_idx > 0 else "images"
            render_web_images(msg["web_images"], m_idx, prev_q)

        if msg["role"] == "assistant" and m_idx > 0:
            if st.button("🔊 Listen", key=f"tts_{m_idx}"):
                if not HAS_GTTS:
                    st.warning("Add `gTTS` to `requirements.txt` to enable voice playback.")
                else:
                    try:
                        audio_mp3 = text_to_speech_bytes(msg["content"])
                        if audio_mp3:
                            st.session_state[f"audio_player_{m_idx}"] = audio_mp3
                    except Exception as e:
                        st.error(f"Voice error: {e}")
            if f"audio_player_{m_idx}" in st.session_state:
                st.audio(
                    st.session_state[f"audio_player_{m_idx}"],
                    format="audio/mp3",
                    autoplay=True,
                    key=f"tts_audio_{m_idx}",
                )

uploaded_file = None
if st.session_state.show_plus_menu:
    with st.container(border=True):
        m_col1, m_col2 = st.columns([0.55, 0.45])
        with m_col1:
            st.markdown("**📎 Upload Image or File**")
            uploaded_file = st.file_uploader(
                "PNG, JPG, WEBP, PDF, CSV, or TXT",
                type=["png", "jpg", "jpeg", "webp", "pdf", "csv", "txt"],
                key=f"uploader_{st.session_state.input_counter}",
            )
        with m_col2:
            st.markdown("**🛠️ Choose QueryMind AI Tool**")
            modes = [
                "✨ Auto (Smart AI)",
                "🩺 Disease Prediction",
                "🌐 Deep Web & Image Search",
                "🎨 Find & Show Images",
                "💻 Code & Reasoning Helper",
            ]
            st.session_state.selected_mode = st.radio(
                "Mode",
                modes,
                index=modes.index(st.session_state.selected_mode),
                label_visibility="collapsed",
            )

selected_mode = st.session_state.selected_mode

st.markdown("<div style='height: 10px;'></div>", unsafe_allow_html=True)
plus_col, in_col, mic_col, btn_col = st.columns([0.07, 0.77, 0.08, 0.08], vertical_alignment="center")

with plus_col:
    if st.button("＋", key="plus_toggle_btn", help="Upload Image/PDF/CSV or choose QueryMind AI Tools"):
        st.session_state.show_plus_menu = not st.session_state.show_plus_menu
        st.rerun()

with in_col:
    if uploaded_file is not None:
        placeholder_txt = f"📎 {uploaded_file.name} attached — ask a question or summarize..."
    elif selected_mode == "🩺 Disease Prediction":
        placeholder_txt = "🩺 Enter symptoms (e.g. fever, cough, headache)..."
    elif selected_mode == "🌐 Deep Web & Image Search":
        placeholder_txt = "🌐 Search live web & news..."
    elif selected_mode == "🎨 Find & Show Images":
        placeholder_txt = "🎨 Search & download images..."
    elif selected_mode == "💻 Code & Reasoning Helper":
        placeholder_txt = "💻 Ask coding or logic questions..."
    else:
        placeholder_txt = "Ask QueryMind AI..."

    user_input = st.text_input(
        "Ask",
        key=f"chat_box_{st.session_state.input_counter}",
        placeholder=placeholder_txt,
        label_visibility="collapsed"
    )

with mic_col:
    audio_val = st.audio_input(
        "Mic",
        key=f"mic_box_{st.session_state.input_counter}",
        label_visibility="collapsed"
    )

with btn_col:
    send_clicked = st.button("➤", key="send_btn", type="primary")

voice_prompt = None
if audio_val is not None:
    audio_bytes = audio_val.getvalue()
    audio_hash = hashlib.md5(audio_bytes).hexdigest()
    if audio_hash != st.session_state.last_audio_hash:
        st.session_state.last_audio_hash = audio_hash
        with st.spinner("🎙️ Listening..."):
            voice_prompt = transcribe_with_groq(audio_bytes, "voice.wav") or None

typed_prompt = user_input.strip() if user_input and user_input.strip() else None
prompt = voice_prompt or typed_prompt

if not prompt and send_clicked and uploaded_file is not None:
    prompt = f"Analyze this uploaded file: {uploaded_file.name}"

if prompt:
    file_to_send = None
    uploaded_img_b64 = None
    is_new_upload = False

    if uploaded_file is not None:
        raw_bytes = uploaded_file.getvalue()
        mime_t = uploaded_file.type or "application/octet-stream"
        file_to_send = (uploaded_file.name, raw_bytes, mime_t)
        is_new_upload = True
        if mime_t.startswith("image/") or uploaded_file.name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            uploaded_img_b64 = base64.b64encode(raw_bytes).decode("utf-8")

    clean_display = prompt.replace("[Disease Prediction]", "").strip() if prompt.startswith("[Disease Prediction]") else prompt
    display_prompt = f"📎 **{file_to_send[0]}**\n\n{clean_display}" if is_new_upload else clean_display

    if current_session["title"] == "New Chat":
        current_session["title"] = (file_to_send[0] if is_new_upload else clean_display).strip()[:32]

    user_msg_obj = {"role": "user", "content": display_prompt}
    if uploaded_img_b64 and file_to_send:
        user_msg_obj["uploaded_image_b64"] = uploaded_img_b64
        user_msg_obj["uploaded_image_name"] = file_to_send[0]
        user_msg_obj["uploaded_image_mime"] = file_to_send[2]

    current_session["messages"].append(user_msg_obj)
    save_sessions(st.session_state.sessions)

    with st.chat_message("user", avatar="👤"):
        if uploaded_img_b64:
            st.image(base64.b64decode(uploaded_img_b64), width=180)
        st.markdown(display_prompt)

    with st.chat_message("assistant", avatar="🧠"):
        spinner_msg = "Processing..." if file_to_send is not None else "Thinking..."
        with st.spinner(spinner_msg):
            if file_to_send is not None:
                result = run_local_file_analysis(file_to_send[0], file_to_send[1], file_to_send[2], clean_display)
            else:
                history_payload = [
                    {"role": m["role"], "content": m["content"]}
                    for m in current_session["messages"][:-1]
                ]
                mode_prefix = ""
                forced_img = False
                is_web_mode = selected_mode == "🌐 Deep Web & Image Search"
                if prompt.startswith("[Disease Prediction]") or selected_mode == "🩺 Disease Prediction":
                    mode_prefix = "[Disease Prediction] "
                elif selected_mode == "🎨 Find & Show Images":
                    forced_img = True
                result = run_local_chat(
                    mode_prefix + clean_display,
                    history_payload,
                    forced_image_mode=forced_img,
                    web_search_mode=is_web_mode,
                )

            current_session["messages"].append({
                "role": "assistant",
                "content": result.get("answer", ""),
                "web_images": result.get("web_images", []),
            })
            save_sessions(st.session_state.sessions)
            st.session_state.input_counter += 1
            st.session_state.show_plus_menu = False
            st.rerun()