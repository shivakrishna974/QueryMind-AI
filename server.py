import base64
import io
import os
import random
import time
from datetime import datetime, timezone, timedelta
import requests
from flask import Flask, request, render_template_string, session, redirect, url_for, Response, jsonify

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    from docx import Document as DocxDocument
except ImportError:
    DocxDocument = None

try:
    from pptx import Presentation
except ImportError:
    Presentation = None

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "querymind-secret-key-2026")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB upload limit

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))
ALLOWED_EXTS = {".pdf", ".docx", ".pptx", ".txt", ".png", ".jpg", ".jpeg"}
_MODEL_CACHE = {"models": [], "ts": 0.0}


def get_current_ist_str() -> str:
    now_ist = datetime.now(IST)
    return now_ist.strftime("%A, %B %d, %Y at %I:%M %p IST")


def extract_document_text(file_storage, ext: str, max_chars: int = 12000) -> tuple[str, str]:
    raw = file_storage.read()
    if ext == ".txt":
        txt = raw.decode("utf-8", errors="replace").strip()
        return txt[:max_chars], "TXT File"

    if ext == ".pdf":
        if PdfReader is None:
            return "", "pypdf not installed"
        reader = PdfReader(io.BytesIO(raw))
        parts = []
        for idx, page in enumerate(reader.pages):
            t = (page.extract_text() or "").strip()
            if t:
                parts.append(f"[Page {idx + 1}]\n{t}")
            if sum(len(p) for p in parts) >= max_chars:
                break
        return "\n\n".join(parts)[:max_chars], f"{len(reader.pages)} page(s)"

    if ext == ".docx":
        if DocxDocument is None:
            return "", "python-docx not installed"
        doc = DocxDocument(io.BytesIO(raw))
        parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        for tbl in doc.tables:
            for row in tbl.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)[:max_chars], "DOCX Document"

    if ext == ".pptx":
        if Presentation is None:
            return "", "python-pptx not installed"
        prs = Presentation(io.BytesIO(raw))
        parts = []
        for s_idx, slide in enumerate(prs.slides, start=1):
            s_lines = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        s_lines.append(t)
            if s_lines:
                parts.append(f"[Slide {s_idx}]\n" + "\n".join(s_lines))
            if sum(len(p) for p in parts) >= max_chars:
                break
        return "\n\n".join(parts)[:max_chars], f"{len(prs.slides)} slide(s)"

    return "", "Unsupported"


def fetch_image_with_fallback(prompt: str, seed: int) -> tuple[str | None, str]:
    clean_prompt = f"{prompt}, centered subject, crisp focus, seed {seed}"
    if not HF_TOKEN:
        return None, "Add HF_TOKEN in Render Environment variables to enable direct AI image generation."

    headers = {
        "Authorization": f"Bearer {HF_TOKEN}",
        "Content-Type": "application/json",
    }
    models = [
        "black-forest-labs/FLUX.1-schnell",
        "stabilityai/stable-diffusion-3.5-large-turbo",
    ]
    last_reason = "Hugging Face image service busy right now."

    for model_id in models:
        try:
            hf_resp = requests.post(
                f"https://router.huggingface.co/hf-inference/models/{model_id}",
                headers=headers,
                json={"inputs": clean_prompt},
                timeout=25,
            )
            ctype = hf_resp.headers.get("Content-Type", "").lower()
            if hf_resp.status_code == 200 and ctype.startswith("image/") and len(hf_resp.content) > 500:
                b64 = base64.b64encode(hf_resp.content).decode("utf-8")
                return f"data:{ctype};base64,{b64}", f"Hugging Face ({model_id.split('/')[-1]})"
            if hf_resp.status_code == 410:
                last_reason = f"{model_id.split('/')[-1]} endpoint returned 410 (retired)."
                continue
            last_reason = f"{model_id.split('/')[-1]} returned status {hf_resp.status_code}."
        except Exception as e:
            last_reason = f"Request error: {e}"

    return None, f"{last_reason} Tap Retry AI Image."

TPL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>QueryMind AI</title>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Google Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: #ffffff;
    color: #1f1f1f;
    display: flex;
    min-height: 100vh;
    overflow-x: hidden;
  }

  /* Gemini-style Left Sidebar */
  .sidebar {
    width: 270px;
    background: #f0f4f9;
    padding: 18px 14px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    flex-shrink: 0;
    transition: transform 0.25s ease;
    z-index: 100;
  }
  .brand-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 4px 8px 16px;
  }
  .brand-title {
    font-size: 19px;
    font-weight: 600;
    background: linear-gradient(90deg, #1a73e8, #9b72cb, #d96570);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .close-sidebar {
    display: none;
    background: none;
    border: none;
    font-size: 20px;
    cursor: pointer;
    color: #444746;
  }
  .new-chat-btn {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    padding: 11px 16px;
    background: #dde3ea;
    border-radius: 999px;
    color: #1f1f1f;
    font-size: 14px;
    font-weight: 500;
    text-decoration: none;
    margin-bottom: 22px;
    width: fit-content;
    transition: background 0.15s ease;
  }
  .new-chat-btn:hover { background: #d0d7de; }
  .section-lbl {
    font-size: 12px;
    font-weight: 600;
    color: #444746;
    margin-bottom: 10px;
    padding-left: 10px;
  }
  .recent-item {
    display: block;
    padding: 9px 14px;
    border-radius: 999px;
    font-size: 13.5px;
    color: #1f1f1f;
    text-decoration: none;
    margin-bottom: 4px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .recent-item.active {
    background: #d3e3fd;
    color: #041e49;
    font-weight: 600;
  }
  .recent-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    padding: 7px 14px;
    border-radius: 999px;
    font-size: 13.5px;
    color: #1f1f1f;
    margin-bottom: 4px;
  }
  .recent-row:hover { background: #e3e8ef; }
  .recent-title {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    flex: 1;
  }
  .del-btn {
    background: none;
    border: none;
    color: #5f6368;
    font-size: 13px;
    cursor: pointer;
    padding: 2px 6px;
    border-radius: 999px;
    line-height: 1;
  }
  .del-btn:hover {
    background: #fce8e6;
    color: #c5221f;
  }
  .sidebar-bottom {
    border-top: 1px solid #dde3ea;
    padding-top: 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .export-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    width: 100%;
    padding: 9px 12px;
    background: #ffffff;
    border: 1px solid #dadce0;
    border-radius: 999px;
    color: #1f1f1f;
    font-size: 13px;
    font-weight: 500;
    text-decoration: none;
  }
  .export-btn:hover { background: #f8fafd; }
  .profile-box {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 10px;
    background: #ffffff;
    border-radius: 16px;
  }
  .avatar {
    width: 34px;
    height: 34px;
    border-radius: 50%;
    background: linear-gradient(135deg, #1a73e8, #9b72cb);
    color: #fff;
    font-size: 12px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .profile-info { overflow: hidden; }
  .profile-name { font-size: 13px; font-weight: 600; color: #1f1f1f; }
  .profile-email { font-size: 11px; color: #5f6368; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  /* Main Area */
  .main {
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 16px 24px 22px;
    width: 100%;
    background: #ffffff;
  }
  .top-header {
    width: 100%;
    max-width: 820px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 4px 0 12px;
  }
  .top-brand {
    font-size: 18px;
    font-weight: 600;
    color: #444746;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .gemini-spark {
    background: linear-gradient(135deg, #4285f4, #9b72cb, #d96570);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    font-size: 20px;
  }
  .menu-btn {
    display: none;
    background: #f0f4f9;
    border: none;
    border-radius: 50%;
    width: 38px;
    height: 38px;
    font-size: 17px;
    cursor: pointer;
    color: #1f1f1f;
  }
  .container {
    width: 100%;
    max-width: 780px;
    display: flex;
    flex-direction: column;
    flex: 1;
  }

  /* Gemini Greeting & Suggestion Chips */
  .welcome-block {
    padding: 28px 4px 18px;
  }
  .welcome-title {
    font-size: 36px;
    font-weight: 500;
    line-height: 1.2;
    letter-spacing: -0.5px;
    background: linear-gradient(90deg, #4285f4 0%, #9b72cb 45%, #d96570 85%);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    margin-bottom: 8px;
  }
  .welcome-sub {
    font-size: 15px;
    color: #5f6368;
    margin-bottom: 22px;
  }
  .chip-row {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
  }
  .chip-btn {
    background: #f0f4f9;
    border: none;
    border-radius: 16px;
    padding: 11px 15px;
    font-size: 13.5px;
    color: #1f1f1f;
    cursor: pointer;
    text-align: left;
    transition: background 0.15s ease;
  }
  .chip-btn:hover { background: #e3e8ef; }

  /* Chat Messages */
  .chat-feed {
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 20px;
    margin-bottom: 18px;
    overflow-y: auto;
  }
  .msg-row {
    display: flex;
    align-items: flex-start;
    gap: 14px;
  }
  .msg-row.user { justify-content: flex-end; }
  .bot-icon {
    width: 32px;
    height: 32px;
    border-radius: 50%;
    background: #f0f4f9;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 16px;
    flex-shrink: 0;
    margin-top: 2px;
  }
  .bubble {
    font-size: 15px;
    line-height: 1.65;
    color: #1f1f1f;
    max-width: 88%;
    word-wrap: break-word;
  }
  .msg-row.user .bubble {
    background: #f0f4f9;
    padding: 11px 18px;
    border-radius: 20px 20px 6px 20px;
    color: #1f1f1f;
    white-space: pre-wrap;
  }
  .md-body p { margin-bottom: 10px; }
  .md-body p:last-child { margin-bottom: 0; }
  .md-body ul, .md-body ol { padding-left: 22px; margin-bottom: 10px; }
  .md-body li { margin-bottom: 5px; }
  .md-body pre {
    background: #f0f4f9;
    color: #1f1f1f;
    border: 1px solid #e0e6ed;
    padding: 14px 16px;
    border-radius: 14px;
    overflow-x: auto;
    margin: 12px 0;
    font-size: 13.5px;
    line-height: 1.55;
  }
  .md-body code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    background: #f0f4f9;
    padding: 2px 6px;
    border-radius: 6px;
    font-size: 13px;
  }
  .md-body pre code {
    background: transparent;
    padding: 0;
  }
  .gen-img-box {
    margin-top: 12px;
    background: #f0f4f9;
    border-radius: 18px;
    padding: 12px;
    max-width: 480px;
  }
  .gen-img-box img {
    width: 100%;
    border-radius: 12px;
    display: block;
  }
  .img-status {
    font-size: 12.5px;
    color: #444746;
    margin-top: 8px;
  }
  .retry-btn {
    margin-top: 8px;
    padding: 7px 14px;
    border-radius: 999px;
    border: none;
    background: #d3e3fd;
    color: #041e49;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .retry-btn:hover { background: #c2d7fb; }

  /* Gemini Floating Pill Input Container */
  .input-wrap {
    position: relative;
    margin-top: auto;
    padding-top: 6px;
  }
  .file-chip {
    display: none;
    align-items: center;
    gap: 8px;
    background: #e8f0fe;
    color: #1967d2;
    font-size: 12.5px;
    font-weight: 500;
    padding: 6px 14px;
    border-radius: 999px;
    margin-bottom: 8px;
    width: fit-content;
  }
  .file-chip.show { display: inline-flex; }
  .file-chip button {
    background: none;
    border: none;
    color: #1967d2;
    font-weight: 700;
    cursor: pointer;
    font-size: 13px;
  }
  .plus-menu {
    display: none;
    position: absolute;
    bottom: 66px;
    left: 6px;
    background: #ffffff;
    border-radius: 20px;
    box-shadow: 0 8px 28px rgba(31, 31, 31, 0.14);
    padding: 8px;
    width: 275px;
    z-index: 80;
  }
  .plus-menu.open { display: flex; flex-direction: column; gap: 2px; }
  .plus-item {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    padding: 10px 14px;
    border: none;
    background: transparent;
    border-radius: 12px;
    font-size: 13.5px;
    color: #1f1f1f;
    text-align: left;
    cursor: pointer;
  }
  .plus-item:hover { background: #f0f4f9; }
  .gemini-bar {
    display: flex;
    align-items: center;
    gap: 8px;
    background: #f0f4f9;
    border-radius: 28px;
    padding: 8px 12px 8px 10px;
    transition: background 0.15s ease, box-shadow 0.15s ease;
  }
  .gemini-bar:focus-within {
    background: #e9eef6;
    box-shadow: 0 2px 10px rgba(31, 31, 31, 0.08);
  }
  .circle-btn {
    width: 36px;
    height: 36px;
    border-radius: 50%;
    border: none;
    background: transparent;
    color: #444746;
    font-size: 22px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
  }
  .circle-btn:hover { background: #dde3ea; color: #1f1f1f; }
  .pill-input {
    flex: 1;
    padding: 8px 6px;
    border: none;
    background: transparent;
    font-size: 15px;
    color: #1f1f1f;
    outline: none;
    min-width: 0;
  }
  .inside-mic-btn {
    width: 36px;
    height: 36px;
    border-radius: 50%;
    border: none;
    background: transparent;
    color: #444746;
    font-size: 17px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
  }
  .inside-mic-btn:hover { background: #dde3ea; color: #1a73e8; }
  .inside-mic-btn.listening {
    background: #fce8e6;
    color: #c5221f;
  }
  .send-circle {
    width: 38px;
    height: 38px;
    border-radius: 50%;
    border: none;
    background: #1a73e8;
    color: #ffffff;
    font-size: 15px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
  }
  .send-circle:hover { background: #1557b0; }
  .overlay {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.3);
    z-index: 90;
  }

  @media (max-width: 768px) {
    .sidebar {
      position: fixed;
      top: 0;
      left: 0;
      bottom: 0;
      transform: translateX(-100%);
    }
    .sidebar.open { transform: translateX(0); }
    .overlay.open { display: block; }
    .close-sidebar { display: block; }
    .menu-btn { display: flex; align-items: center; justify-content: center; }
    .main { padding: 12px 14px 16px; }
    .welcome-title { font-size: 28px; }
  }
</style>
</head>
<body>

<div id="overlay" class="overlay" onclick="toggleSidebar()"></div>

<aside id="sidebar" class="sidebar">
  <div>
    <div class="brand-row">
      <div class="brand-title"><span class="gemini-spark">✦</span> QueryMind</div>
      <button type="button" class="close-sidebar" onclick="toggleSidebar()">✕</button>
    </div>
    <a href="/new" class="new-chat-btn">＋ New chat</a>

    <div class="section-lbl">Recent</div>
    <a href="/new" class="recent-item active">New Chat</a>
    {% for item in recent_titles %}
    <div class="recent-row">
      <span class="recent-title">{{ item }}</span>
      <form method="POST" action="/delete/{{ loop.index0 }}" style="display:inline;">
        <button type="submit" class="del-btn" title="Delete chat">✕</button>
      </form>
    </div>
    {% endfor %}
  </div>

  <div class="sidebar-bottom">
    <a href="/export" class="export-btn">⬇ Export Chat (.md)</a>
    <div class="profile-box">
      <div class="avatar">SK</div>
      <div class="profile-info">
        <div class="profile-name">siva krishna</div>
        <div class="profile-email">sivakrishna1500@gmail.com</div>
      </div>
    </div>
  </div>
</aside>

<main class="main">
  <div class="top-header">
    <div style="display:flex;align-items:center;gap:10px;">
      <button type="button" class="menu-btn" onclick="toggleSidebar()">☰</button>
      <div class="top-brand"><span class="gemini-spark">✦</span> QueryMind AI</div>
    </div>
    <a href="/new" style="text-decoration:none;font-size:13.5px;color:#1a73e8;font-weight:500;">+ New chat</a>
  </div>

  <div class="container">
    <div class="chat-feed" id="chatFeed">
      {% if not messages %}
      <div class="welcome-block">
        <div class="welcome-title">Hello, Siva</div>
        <div class="welcome-sub">How can I help you today?</div>
        <div class="chip-row">
          <button type="button" class="chip-btn" onclick="selectTool('Write Python code for a simple Flask route')">💻 Write Python Flask route</button>
          <button type="button" class="chip-btn" onclick="selectTool('Disease prediction check: I have fever, cough, and body ache for 2 days. Possible conditions and precautions?')">🩺 Disease prediction check</button>
          <button type="button" class="chip-btn" onclick="selectTool('Good evening image with glowing sunset sky over calm water')">🎨 Generate an image</button>
          <button type="button" class="chip-btn" onclick="selectTool('current time and date')">🕒 Current IST time &amp; date</button>
        </div>
      </div>
      {% endif %}

      {% for m in messages %}
        {% if m.role == 'user' %}
        <div class="msg-row user">
          <div class="bubble">{{ m.text }}</div>
        </div>
        {% else %}
        <div class="msg-row">
          <div class="bot-icon"><span class="gemini-spark">✦</span></div>
          <div class="bubble">
            <div class="md-body raw-md">{{ m.text }}</div>

            {% if m.img_prompt %}
            <div class="gen-img-box" data-prompt="{{ m.img_prompt }}" data-seed="{{ m.img_seed }}">
              <div class="img-status">Generating AI image...</div>
            </div>
            {% endif %}
          </div>
        </div>
        {% endif %}
      {% endfor %}
    </div>

    <div class="input-wrap">
      <div id="fileChip" class="file-chip">
        <span id="fileNameSpan">📄 file</span>
        <button type="button" onclick="clearUploadFile()" title="Remove file">✕</button>
      </div>

      <div id="plusMenu" class="plus-menu">
        <button type="button" class="plus-item" onclick="triggerFileUpload()">📎 Upload File (PDF/DOCX/PPTX/PNG/JPG/TXT)</button>
        <button type="button" class="plus-item" onclick="selectTool('Disease prediction check: I have fever, cough, and body ache for 2 days. Possible conditions and precautions?')">🩺 Disease Prediction</button>
        <button type="button" class="plus-item" onclick="selectTool('Good evening image with glowing sunset sky over calm water')">🎨 Generate Image</button>
        <button type="button" class="plus-item" onclick="selectTool('Write Python code for a simple Flask route')">💻 Write Code</button>
        <button type="button" class="plus-item" onclick="selectTool('current time and date')">🕒 Current Time &amp; Date</button>
      </div>

      <form class="gemini-bar" method="POST" action="/" enctype="multipart/form-data">
        <input id="fileInput" type="file" name="upload_file" accept=".pdf,.docx,.pptx,.txt,.png,.jpg,.jpeg,application/pdf,image/*" style="display:none;" onchange="onFileSelected()">
        <button type="button" class="circle-btn" onclick="togglePlusMenu(event)" title="Add files &amp; tools">＋</button>
        <input id="promptInput" class="pill-input" type="text" name="prompt" placeholder="Ask QueryMind" autofocus>
        <button type="button" id="micBtn" class="inside-mic-btn" onclick="toggleVoiceInput()" title="Use microphone">🎙️</button>
        <button type="submit" class="send-circle" title="Send">➤</button>
      </form>
    </div>
  </div>
</main>

<script>
  let recognition = null;
  let isListening = false;

  function toggleVoiceInput() {
    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    const btn = document.getElementById('micBtn');
    const inp = document.getElementById('promptInput');
    if (!SpeechRec) {
      alert('Voice recognition is not supported in this browser. Please use Chrome or Edge.');
      return;
    }
    if (isListening && recognition) {
      recognition.stop();
      return;
    }
    recognition = new SpeechRec();
    recognition.lang = 'en-IN';
    recognition.interimResults = false;
    recognition.maxAlternatives = 1;

    recognition.onstart = () => {
      isListening = true;
      btn.classList.add('listening');
      inp.placeholder = 'Listening... speak now';
    };
    recognition.onresult = (event) => {
      const transcript = event.results[0][0].transcript || '';
      inp.value = (inp.value ? inp.value + ' ' : '') + transcript;
      inp.focus();
    };
    recognition.onerror = () => {
      isListening = false;
      btn.classList.remove('listening');
      inp.placeholder = 'Ask QueryMind';
    };
    recognition.onend = () => {
      isListening = false;
      btn.classList.remove('listening');
      inp.placeholder = 'Ask QueryMind';
    };
    recognition.start();
  }

  function toggleSidebar() {
    document.getElementById('sidebar').classList.toggle('open');
    document.getElementById('overlay').classList.toggle('open');
  }
  function togglePlusMenu(e) {
    e.stopPropagation();
    document.getElementById('plusMenu').classList.toggle('open');
  }
  function selectTool(text) {
    const inp = document.getElementById('promptInput');
    inp.value = text;
    document.getElementById('plusMenu').classList.remove('open');
    inp.focus();
  }
  function triggerFileUpload() {
    document.getElementById('plusMenu').classList.remove('open');
    document.getElementById('fileInput').click();
  }
  function onFileSelected() {
    const fileInp = document.getElementById('fileInput');
    const chip = document.getElementById('fileChip');
    const nameSpan = document.getElementById('fileNameSpan');
    const promptInp = document.getElementById('promptInput');
    if (fileInp.files && fileInp.files[0]) {
      nameSpan.textContent = '📎 ' + fileInp.files[0].name;
      chip.classList.add('show');
      if (!promptInp.value.trim()) {
        promptInp.value = 'Summarize this file in clear bullet points';
      }
      promptInp.focus();
    }
  }
  function clearUploadFile() {
    const fileInp = document.getElementById('fileInput');
    fileInp.value = '';
    document.getElementById('fileChip').classList.remove('show');
  }
  document.addEventListener('click', (e) => {
    const menu = document.getElementById('plusMenu');
    if (menu && !menu.contains(e.target)) {
      menu.classList.remove('open');
    }
  });
  async function loadGeneratedBox(box) {
    const prompt = box.getAttribute('data-prompt');
    const seed = box.getAttribute('data-seed') || String(Math.floor(Math.random() * 999999));
    box.innerHTML = '<div class="img-status">✦ Generating AI image...</div>';
    try {
      const res = await fetch('/api/image', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, seed })
      });
      const data = await res.json();
      if (data.ok && data.image_data_url) {
        box.innerHTML = `
          <img src="${data.image_data_url}" alt="Generated Visual">
          <div class="img-status">Generated via ${data.provider}</div>
        `;
      } else {
        box.innerHTML = `
          <div class="img-status">ℹ️ ${data.reason || 'AI image generation unavailable.'}</div>
          <button type="button" class="retry-btn" onclick="loadGeneratedBox(this.parentElement)">🔄 Retry AI Image</button>
        `;
      }
    } catch (err) {
      box.innerHTML = `
        <div class="img-status">⚠️ Network error while loading image.</div>
        <button type="button" class="retry-btn" onclick="loadGeneratedBox(this.parentElement)">🔄 Retry AI Image</button>
      `;
    }
  }
  document.addEventListener('DOMContentLoaded', () => {
    if (window.marked) {
      document.querySelectorAll('.raw-md').forEach(el => {
        el.innerHTML = marked.parse(el.textContent);
      });
    }
    document.querySelectorAll('.gen-img-box').forEach(box => loadGeneratedBox(box));
    const feed = document.getElementById('chatFeed');
    if (feed) feed.scrollTop = feed.scrollHeight;
  });
</script>
</body>
</html>"""


def get_available_models(headers: dict) -> list:
    now = time.time()
    if _MODEL_CACHE["models"] and (now - _MODEL_CACHE["ts"]) < 3600:
        return _MODEL_CACHE["models"]
    try:
        r = requests.get("https://api.groq.com/openai/v1/models", headers=headers, timeout=5)
        if r.status_code == 200:
            items = r.json().get("data", [])
            ids = [
                m.get("id")
                for m in items
                if m.get("id")
                and not any(skip in m.get("id").lower() for skip in ["whisper", "guard", "tts", "playai", "embed", "allam"])
            ]
            if ids:
                _MODEL_CACHE["models"] = ids
                _MODEL_CACHE["ts"] = now
                return ids
    except Exception:
        pass
    return []


def call_groq(system_msg: str, user_msg: str) -> tuple[str, str]:
    if not GROQ_API_KEY or not GROQ_API_KEY.startswith("gsk_"):
        return "GROQ_API_KEY set cheyyaledu.", ""

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    candidates = [
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    for m in get_available_models(headers):
        if m not in candidates:
            candidates.append(m)

    last_err = ""
    for model_name in candidates[:4]:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_msg},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.4,
                },
                timeout=18,
            )
            if r.status_code == 200:
                data = r.json()
                reply = data["choices"][0]["message"]["content"].strip()
                return reply, model_name
            last_err = f"({model_name} -> {r.status_code}): {r.text[:160]}"
            if r.status_code not in (400, 404):
                return f"Groq API Error {last_err}", ""
        except Exception as e:
            last_err = f"({model_name}): {e}"

    return f"Groq Request Failed {last_err}", ""


def analyze_uploaded_image_with_groq(img_bytes: bytes, ext: str, user_prompt: str) -> tuple[str, str]:
    if not GROQ_API_KEY or not GROQ_API_KEY.startswith("gsk_"):
        return "GROQ_API_KEY set cheyyaledu.", ""

    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    data_url = f"data:{mime};base64,{b64_img}"

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    vision_models = [
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
    ]
    for m in vision_models:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json={
                    "model": m,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are QueryMind AI. Analyze the uploaded image clearly and provide concise bullet points covering key details, text (if any), and insights.",
                        },
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                {"type": "image_url", "image_url": {"url": data_url}},
                            ],
                        },
                    ],
                    "temperature": 0.4,
                },
                timeout=20,
            )
            if r.status_code == 200:
                reply = r.json()["choices"][0]["message"]["content"].strip()
                return reply, m
        except Exception:
            pass

    return call_groq(
        "You are QueryMind AI. The user uploaded an image file; respond helpfully in bullet points explaining what details they can share or ask about.",
        f"Uploaded image ({ext}) with instruction: {user_prompt}",
    )


@app.route("/api/image", methods=["POST"])
def api_image():
    payload = request.get_json(silent=True) or {}
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"ok": False, "reason": "Missing image prompt."}), 400
    try:
        seed = int(payload.get("seed") or random.randint(1, 999999))
    except Exception:
        seed = random.randint(1, 999999)

    data_url, info = fetch_image_with_fallback(prompt, seed)
    if data_url:
        return jsonify({"ok": True, "image_data_url": data_url, "provider": info})
    return jsonify({"ok": False, "reason": info})


@app.route("/", methods=["GET", "POST"])
def home():
    try:
        messages = session.get("messages", [])
        if not isinstance(messages, list):
            messages = []
        recent_titles = session.get("recent_titles", [])
        if not isinstance(recent_titles, list):
            recent_titles = []
    except Exception:
        session.clear()
        messages = []
        recent_titles = []

    if request.method == "POST":
        q = (request.form.get("prompt") or "").strip()
        up_file = request.files.get("upload_file")
        fname = (up_file.filename or "").strip() if up_file else ""
        ext = os.path.splitext(fname.lower())[1] if fname else ""
        has_file = bool(up_file and fname and ext in ALLOWED_EXTS)

        if has_file:
            user_prompt = q or "Summarize this file in clear bullet points"
            messages.append({"role": "user", "text": f"📎 **{fname}**\n{user_prompt}"})
            if len(messages) == 1:
                recent_titles = ([f"File: {fname[:22]}"] + recent_titles)[:5]

            if ext in (".png", ".jpg", ".jpeg"):
                img_bytes = up_file.read()
                ans, model_used = analyze_uploaded_image_with_groq(img_bytes, ext, user_prompt)
                tag = f"\n\n*[Image Analysis • Model: {model_used}]*" if model_used else ""
                messages.append({"role": "assistant", "text": f"{ans}{tag}"})
            else:
                try:
                    doc_text, meta_info = extract_document_text(up_file, ext)
                    if not doc_text.strip():
                        messages.append({
                            "role": "assistant",
                            "text": f"Could not extract text from **{fname}**.",
                        })
                    else:
                        sys_prompt = (
                            "You are QueryMind AI, an expert document analyst. "
                            "Provide a clear, well-structured bullet-point summary of the uploaded file content. "
                            "Use concise bold lead-ins for each bullet point and highlight key takeaways."
                        )
                        combined = (
                            f"File Name: {fname} ({meta_info})\n"
                            f"User Instruction: {user_prompt}\n\n"
                            f"Extracted Content:\n{doc_text}"
                        )
                        ans, model_used = call_groq(sys_prompt, combined)
                        tag = f"\n\n*[Bullet Summary • {meta_info} • Model: {model_used}]*" if model_used else ""
                        messages.append({"role": "assistant", "text": f"{ans}{tag}"})
                except Exception as e:
                    messages.append({
                        "role": "assistant",
                        "text": f"Error reading **{fname}**: {e}",
                    })

            session["messages"] = messages[-6:]
            session["recent_titles"] = recent_titles

        elif q:
            messages.append({"role": "user", "text": q})
            if len(messages) == 1:
                recent_titles = ([q[:28]] + recent_titles)[:5]

            q_lower = q.lower()
            is_time_q = any(w in q_lower for w in ["current time", "current date", "what time", "what date", "today's date", "time now", "date now"])
            is_disease_q = any(w in q_lower for w in ["disease prediction", "predict disease", "symptoms", "fever", "cough", "pain", "infection", "diagnosis", "health check"])
            is_img = any(
                w in q_lower
                for w in ["image", "images", "photo", "picture", "wallpaper", "draw", "pic", "greeting", "scenery", "art", "generate image", "create image"]
            )

            if is_time_q and not is_img:
                ist_now = get_current_ist_str()
                messages.append({
                    "role": "assistant",
                    "text": f"Current Date & Time (IST): **{ist_now}**",
                })
            elif is_disease_q and not is_img:
                sys_prompt = (
                    "You are QueryMind AI Health Assistant. Based on the user's symptoms or health query, "
                    "list possible conditions/causes in clear bullet points, suggested self-care/precautions, "
                    "and red-flag symptoms requiring urgent medical care. Always include a brief note that this "
                    "is informational and not a medical diagnosis—consult a qualified doctor."
                )
                ans, model_used = call_groq(sys_prompt, q)
                tag = f"\n\n*[Disease Prediction & Triage • Model: {model_used}]*" if model_used else ""
                messages.append({"role": "assistant", "text": f"{ans}{tag}"})
            elif is_img:
                sys_prompt = (
                    "Convert the user's request into a single, vivid, concise English image generation prompt "
                    "(20-30 words). Focus on clean composition, rich lighting, and clear details. "
                    "Do not add text overlays unless explicitly asked. Output ONLY the prompt text."
                )
                enhanced_prompt, model_used = call_groq(sys_prompt, q)
                if not model_used:
                    enhanced_prompt = q
                seed = random.randint(1, 999999)
                messages.append({
                    "role": "assistant",
                    "text": f"**Visual Prompt:** {enhanced_prompt}",
                    "img_prompt": enhanced_prompt,
                    "img_seed": seed,
                })
            else:
                ist_now = get_current_ist_str()
                sys_prompt = (
                    f"You are QueryMind AI, a helpful, direct AI assistant. "
                    f"Current date and time in India (IST) is {ist_now}. "
                    "Answer the user's question directly, accurately, and clearly without extra web search suggestions or filler. "
                    "Respond in English unless the user explicitly asks in another language. "
                    "Use clean Markdown formatting and fenced code blocks (```language) whenever providing code."
                )
                ans, model_used = call_groq(sys_prompt, q)
                tag = f"\n\n*[Model: {model_used}]*" if model_used else ""
                messages.append({
                    "role": "assistant",
                    "text": f"{ans}{tag}",
                })

            session["messages"] = messages[-6:]
            session["recent_titles"] = recent_titles

    return render_template_string(TPL, messages=messages, recent_titles=recent_titles)


@app.route("/new")
def new_chat():
    session["messages"] = []
    return redirect(url_for("home"))


@app.route("/delete/<int:idx>", methods=["POST"])
def delete_chat(idx: int):
    recent_titles = session.get("recent_titles", [])
    if 0 <= idx < len(recent_titles):
        recent_titles.pop(idx)
        session["recent_titles"] = recent_titles
        if not recent_titles:
            session["messages"] = []
    return redirect(url_for("home"))


@app.route("/export")
def export_chat():
    messages = session.get("messages", [])
    lines = ["# QueryMind AI Chat Export\n"]
    for m in messages:
        who = "You" if m["role"] == "user" else "QueryMind AI"
        lines.append(f"**{who}:** {m['text']}\n")
    return Response(
        "\n".join(lines),
        mimetype="text/markdown",
        headers={"Content-Disposition": "attachment;filename=querymind_chat.md"},
    )


@app.errorhandler(500)
def handle_500(err):
    session.clear()
    return redirect(url_for("home"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    app.run(host="0.0.0.0", port=port)