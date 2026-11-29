import os
import io
import json
import uuid
import base64
import urllib.request
import streamlit as st
import requests

BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")

try:
    from gtts import gTTS
    HAS_GTTS = True
except ImportError:
    HAS_GTTS = False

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
        req = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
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


def get_latest_session_image(session_obj: dict) -> tuple[str, bytes, str] | None:
    """Retrieve the last uploaded image in the current chat session for continuous editing"""
    for m in reversed(session_obj.get("messages", [])):
        if m.get("uploaded_image_b64"):
            try:
                raw = base64.b64decode(m["uploaded_image_b64"])
                fname = m.get("uploaded_image_name", "photo.png")
                mime = m.get("uploaded_image_mime", "image/png")
                return (fname, raw, mime)
            except Exception:
                pass
    return None


def is_image_edit_intent(text: str) -> bool:
    q = text.strip().lower()
    keywords = [
        "background", "bg ", "bg?", "remove bg", "marchu", "marchandi",
        "transparent", "birthday", "bday", "wish", "gradient", "studio", "change bg",
        "white", "black", "blue", "red", "green", "yellow", "pink",
        "purple", "orange", "grey", "gray", "passport", "colourful", "colorful",
        "regenerate", "photo", "image", "name", "peru"
    ]
    if any(k in q for k in keywords):
        return True
    words = q.split()
    if 1 <= len(words) <= 2 and "?" not in q:
        return True
    return False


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
    return text or "good morning sunrise nature"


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

    /* Gemini-Inspired Clean Sidebar & New Chat Styling */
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

    .compact-edit-actions .stButton > button,
    .compact-edit-actions .stDownloadButton > button {
        font-size: 0.8rem !important;
        padding: 0.28rem 0.65rem !important;
        min-height: 32px !important;
        height: 32px !important;
        border-radius: 9px !important;
    }
    [data-testid="stImage"] img {
        max-height: 260px;
        object-fit: contain;
        border-radius: 10px;
    }
    div[data-testid="stDialog"] [data-testid="stImage"] img,
    .full-preview-box [data-testid="stImage"] img {
        max-height: 78vh !important;
        width: 100% !important;
        object-fit: contain !important;
    }

    /* Clean Round '+' Button on exact same level as Search Box */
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

    /* Hide Streamlit's "Press Enter to apply" hint inside text input */
    div[data-testid="InputInstructions"],
    div[data-testid="stTextInput"] small {
        display: none !important;
        visibility: hidden !important;
    }

    /* Full Pill-Shaped Rounded Curves on the Search Input Box */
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

    /* Clean Borderless Mic Icon */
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

    /* Gemini-style Circular Send Arrow Button */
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
if "cleared_photo_sessions" not in st.session_state:
    st.session_state.cleared_photo_sessions = set()

sid_now = st.session_state.current_session_id
current_session = st.session_state.sessions[sid_now]


@st.dialog("🔐 Login to QueryMind AI")
def show_login_dialog(current_profile: dict):
    with st.form("querymind_login_form", clear_on_submit=False):
        name_val = st.text_input(
            "Your Name",
            value=current_profile.get("name", ""),
            placeholder="Enter your name (e.g., Karthik)",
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
        "⬇️ Download Edited Photo (PNG)",
        data=img_bytes,
        file_name="querymind_edited_bg.png",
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
    <div class="hero-sub">Upload media & files (+) • Photo bg & video trim/mute/audio • Disease prediction • Text or 🎙️ voice</div>
</div>
""", unsafe_allow_html=True)

st.divider()


def render_product_cards(data, msg_idx: int):
    if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
        if "image_url" in data[0]:
            cols = st.columns(3)
            for idx, item in enumerate(data):
                with cols[idx % 3]:
                    with st.container(border=True):
                        img_url = item.get("image_url")
                        if img_url:
                            img_bytes = fetch_image_bytes(img_url)
                            if img_bytes:
                                st.image(img_bytes, width=180)
                                st.download_button(
                                    "⬇️ Download",
                                    data=img_bytes,
                                    file_name=f"{item.get('product_name', 'product')}.jpg",
                                    mime="image/jpeg",
                                    key=f"dl_prod_{msg_idx}_{idx}",
                                    use_container_width=True,
                                )
                            else:
                                try:
                                    st.image(img_url, width=180)
                                except Exception:
                                    pass
                        st.markdown(f"**{item.get('product_name', 'Product')}**")
                        if item.get("price") is not None:
                            try:
                                price_val = float(item["price"])
                                st.markdown(f"💰 **₹{price_val:,.2f}**")
                            except ValueError:
                                st.markdown(f"💰 **{item['price']}**")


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
                            st.download_button(
                                "⬇️ Download",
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
                try:
                    r = requests.post(
                        f"{BACKEND_URL}/regenerate-images",
                        json={"query": clean_q, "exclude_urls": images},
                        timeout=20,
                    )
                    if r.status_code == 200:
                        current_session["messages"][msg_idx]["web_images"] = r.json().get("images", images)
                        save_sessions(st.session_state.sessions)
                        st.rerun()
                except Exception as e:
                    st.error(f"Could not regenerate images: {e}")


for m_idx, msg in enumerate(current_session["messages"]):
    avatar = "🧠" if msg["role"] == "assistant" else "👤"
    with st.chat_message(msg["role"], avatar=avatar):
        if msg.get("uploaded_image_b64"):
            try:
                st.image(base64.b64decode(msg["uploaded_image_b64"]), width=180)
            except Exception:
                pass

        st.markdown(msg["content"])

        if msg.get("data"):
            render_product_cards(msg["data"], m_idx)

        if msg.get("web_images"):
            prev_q = current_session["messages"][m_idx - 1]["content"] if m_idx > 0 else "images"
            render_web_images(msg["web_images"], m_idx, prev_q)

        if msg.get("edited_image_b64"):
            try:
                edited_bytes = base64.b64decode(msg["edited_image_b64"])
                st.image(edited_bytes, width=260)

                st.markdown('<div class="compact-edit-actions">', unsafe_allow_html=True)
                c_dl, c_vw, _ = st.columns([0.26, 0.22, 0.52])
                with c_dl:
                    st.download_button(
                        "⬇️ Download",
                        data=edited_bytes,
                        file_name="querymind_edited_bg.png",
                        mime="image/png",
                        key=f"dl_edit_{m_idx}",
                        use_container_width=True,
                    )
                with c_vw:
                    if st.button("🔍 Full View", key=f"view_edit_{m_idx}", use_container_width=True):
                        show_full_image_dialog(edited_bytes)
                st.markdown('</div>', unsafe_allow_html=True)
            except Exception:
                pass

        if msg.get("edited_video_b64"):
            try:
                vid_bytes = base64.b64decode(msg["edited_video_b64"])
                st.video(vid_bytes)
                st.download_button(
                    "⬇️ Download Video (MP4)",
                    data=vid_bytes,
                    file_name="querymind_edited_video.mp4",
                    mime="video/mp4",
                    key=f"dl_vid_{m_idx}",
                )
            except Exception:
                pass

        if msg.get("edited_audio_b64"):
            try:
                aud_bytes = base64.b64decode(msg["edited_audio_b64"])
                st.audio(aud_bytes, format="audio/mp3")
                st.download_button(
                    "⬇️ Download Audio (MP3)",
                    data=aud_bytes,
                    file_name="querymind_extracted_audio.mp3",
                    mime="audio/mpeg",
                    key=f"dl_aud_{m_idx}",
                )
            except Exception:
                pass

        if msg["role"] == "assistant" and m_idx > 0:
            if st.button("🔊 Listen", key=f"tts_{m_idx}"):
                if not HAS_GTTS:
                    st.warning("Run `pip install gTTS` in terminal to enable voice playback.")
                else:
                    try:
                        audio_mp3 = text_to_speech_bytes(msg["content"])
                        if audio_mp3:
                            st.session_state[f"audio_player_{m_idx}"] = audio_mp3
                    except Exception as e:
                        st.error(f"Voice error: {e}")
            if f"audio_player_{m_idx}" in st.session_state:
                st.audio(st.session_state[f"audio_player_{m_idx}"], format="audio/mp3", autoplay=True)

        if msg.get("sql"):
            with st.expander("🔍 View Generated SQL & Raw Data"):
                st.code(msg["sql"], language="sql")
                if msg.get("data"):
                    st.dataframe(msg["data"], use_container_width=True)

active_session_photo = None if sid_now in st.session_state.cleared_photo_sessions else get_latest_session_image(current_session)

if active_session_photo is not None:
    p_col1, p_col2 = st.columns([0.78, 0.22], vertical_alignment="center")
    with p_col1:
        st.info(f"🖼️ Active Photo: **{active_session_photo[0]}** — Type a name (e.g., *Rahul*) or *regenerate* to continue editing!")
    with p_col2:
        if st.button("❌ Clear Photo", key=f"clear_photo_{sid_now}", use_container_width=True):
            st.session_state.cleared_photo_sessions.add(sid_now)
            st.rerun()

uploaded_file = None
if st.session_state.show_plus_menu:
    with st.container(border=True):
        m_col1, m_col2 = st.columns([0.55, 0.45])
        with m_col1:
            st.markdown("**📎 Upload Image, Video, or File**")
            uploaded_file = st.file_uploader(
                "PNG, JPG, WEBP, MP4, MOV, MKV, PDF, CSV, or TXT",
                type=["png", "jpg", "jpeg", "webp", "mp4", "mov", "avi", "mkv", "webm", "pdf", "csv", "txt"],
                key=f"uploader_{st.session_state.input_counter}",
            )
            st.caption("Video tips: `trim 0 to 10`, `mute audio`, or `extract audio`")
        with m_col2:
            st.markdown("**🛠️ Choose QueryMind AI Tool**")
            modes = [
                "✨ Auto (Smart AI)",
                "🩺 Disease Prediction",
                "🌐 Deep Web & Image Search",
                "🗄️ PostgreSQL Database Query",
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
    if st.button("＋", key="plus_toggle_btn", help="Upload Image/Video/PDF/CSV or choose QueryMind AI Tools"):
        st.session_state.show_plus_menu = not st.session_state.show_plus_menu
        st.rerun()

with in_col:
    if uploaded_file is not None:
        placeholder_txt = f"📎 {uploaded_file.name} attached — e.g. 'trim 0 to 8', 'mute audio', 'extract audio', or name..."
    elif active_session_photo is not None:
        placeholder_txt = f"🖼️ Editing {active_session_photo[0]} — type a name (e.g. Priya), 'regenerate', or ask anything..."
    elif selected_mode == "🩺 Disease Prediction":
        placeholder_txt = "🩺 Enter symptoms (e.g. fever, cough, headache)..."
    elif selected_mode == "🌐 Deep Web & Image Search":
        placeholder_txt = "🌐 Search live web & news..."
    elif selected_mode == "🗄️ PostgreSQL Database Query":
        placeholder_txt = "🗄️ Query store database..."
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
    audio_hash = hash(audio_bytes)
    if audio_hash != st.session_state.last_audio_hash:
        st.session_state.last_audio_hash = audio_hash
        with st.spinner("🎙️ Listening..."):
            try:
                files = {"file": ("voice.wav", audio_bytes, "audio/wav")}
                tr_res = requests.post(f"{BACKEND_URL}/transcribe", files=files, timeout=25)
                if tr_res.status_code == 200:
                    voice_prompt = tr_res.json().get("text", "").strip()
            except Exception as e:
                st.error(f"Mic error: {e}")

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
        if sid_now in st.session_state.cleared_photo_sessions:
            st.session_state.cleared_photo_sessions.remove(sid_now)
        if mime_t.startswith("image/") or uploaded_file.name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            uploaded_img_b64 = base64.b64encode(raw_bytes).decode("utf-8")
    elif active_session_photo is not None and is_image_edit_intent(prompt):
        file_to_send = active_session_photo

    clean_display = prompt.replace("[Disease Prediction]", "").strip() if prompt.startswith("[Disease Prediction]") else prompt
    display_prompt = f"📎 **{file_to_send[0]}**\n\n{clean_display}" if is_new_upload else clean_display

    if current_session["title"] == "New Chat":
        current_session["title"] = (file_to_send[0] if is_new_upload else clean_display).strip()[:32]

    user_msg_obj = {"role": "user", "content": display_prompt}
    if uploaded_img_b64:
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
            try:
                if file_to_send is not None:
                    res = requests.post(
                        f"{BACKEND_URL}/analyze-file",
                        files={"file": file_to_send},
                        data={"question": clean_display},
                        timeout=180
                    )
                else:
                    history_payload = [
                        {"role": m["role"], "content": m["content"]}
                        for m in current_session["messages"][:-1]
                    ]
                    mode_prefix = ""
                    if prompt.startswith("[Disease Prediction]") or selected_mode == "🩺 Disease Prediction":
                        mode_prefix = "[Disease Prediction] "
                    elif selected_mode == "🌐 Deep Web & Image Search":
                        mode_prefix = "[Search the web] "
                    elif selected_mode == "🗄️ PostgreSQL Database Query":
                        mode_prefix = "[Query our PostgreSQL database] "
                    elif selected_mode == "🎨 Find & Show Images":
                        mode_prefix = "[Search the web with images] "
                    elif selected_mode == "💻 Code & Reasoning Helper":
                        mode_prefix = "[Answer as a coding assistant] "

                    res = requests.post(
                        f"{BACKEND_URL}/chat",
                        json={"question": mode_prefix + clean_display, "history": history_payload},
                        timeout=30
                    )

                if res.status_code == 200:
                    result = res.json()
                    answer = result["answer"]
                    sql_used = result.get("sql_used")
                    raw_data = result.get("raw_data")
                    web_images = result.get("web_images", [])
                    edited_image_b64 = result.get("edited_image_b64")
                    edited_video_b64 = result.get("edited_video_b64")
                    edited_audio_b64 = result.get("edited_audio_b64")

                    current_session["messages"].append({
                        "role": "assistant",
                        "content": answer,
                        "sql": sql_used,
                        "data": raw_data,
                        "web_images": web_images,
                        "edited_image_b64": edited_image_b64,
                        "edited_video_b64": edited_video_b64,
                        "edited_audio_b64": edited_audio_b64,
                    })
                    save_sessions(st.session_state.sessions)
                    st.session_state.input_counter += 1
                    st.session_state.show_plus_menu = False
                    st.rerun()
                else:
                    err = res.json().get("detail", "Something went wrong")
                    st.error(f"Error: {err}")
            except requests.exceptions.RequestException as e:
                st.error(f"Backend connection failed: {e}")