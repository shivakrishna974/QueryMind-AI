import base64
import io
import os
import random
import re
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
import requests
from flask import Flask, request, render_template_string, session, redirect, url_for, Response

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

IST = timezone(timedelta(hours=5, minutes=30))
ALLOWED_EXTS = {".pdf", ".docx", ".pptx", ".txt", ".png", ".jpg", ".jpeg"}
_MODEL_CACHE = {"models": [], "ts": 0.0}

UNUSUAL_KEYWORDS = {
    "sunglasses", "glasses", "eyewear", "spectacles", "lottery", "casino", "betting",
    "logo", "brand", "emblem", "badge", "icon", "vector", "clipart", "illustration",
    "cartoon", "anime", "meme", "funny", "screenshot", "diagram", "chart", "graph",
    "map", "poster", "flyer", "banner", "template", "mockup", "product", "shop",
    "store", "amazon", "flipkart", "ebay", "walmart", "car", "cars", "bike", "motorcycle",
    "opel", "skoda", "jaguar", "honda", "toyota", "bmw", "audi", "mercedes", "ford",
    "trademark", "symbol", "font", "typography", "qr", "barcode", "passport", "invoice"
}

ALLOWED_PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".webp")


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


def _build_overlay_label(query: str, title: str) -> str:
    q_low = query.lower()
    if "good evening" in q_low or "evening" in q_low:
        return "Good Evening"
    if "good morning" in q_low or "morning" in q_low:
        return "Good Morning"
    if "good night" in q_low or "night" in q_low:
        return "Good Night"
    if "birthday" in q_low:
        return "Happy Birthday"
    clean_q = re.sub(
        r"\b(image|images|photo|photos|picture|pictures|wallpaper|draw|pic|pics|show|me|please|with)\b",
        "",
        q_low,
    ).strip()
    if clean_q:
        return clean_q.title()[:32]
    return (title or "Photo")[:32]


def _extract_subject_words(query: str) -> list[str]:
    cleaned = re.sub(
        r"\b(image|images|photo|photos|picture|pictures|wallpaper|wallpapers|draw|pic|pics|show|me|please|with|and|a|an|the|for|of|in|good)\b",
        " ",
        query.lower(),
    )
    tokens = re.findall(r"[a-z]{3,}", cleaned)
    return list(dict.fromkeys(tokens))


def _is_unusual_image(img_url: str, title: str, query: str) -> bool:
    if not img_url.startswith(("http://", "https://")):
        return True
    parsed = urllib.parse.urlparse(img_url)
    path_low = parsed.path.lower()

    if not any(path_low.endswith(ext) for ext in ALLOWED_PHOTO_EXTS):
        return True

    combined = re.sub(r"[_\-/]+", " ", f"{path_low} {title.lower()}")
    words = set(re.findall(r"[a-z0-9]+", combined))
    q_low = query.lower()

    for bad in UNUSUAL_KEYWORDS:
        if bad in words and bad not in q_low:
            return True

    subj_words = _extract_subject_words(query)
    if subj_words:
        relevant_pool = set(subj_words)
        if "evening" in subj_words:
            relevant_pool.update({"sunset", "dusk", "twilight", "sky", "lake", "clouds", "horizon", "warm"})
        if "flowers" in subj_words or "flower" in subj_words:
            relevant_pool.update({"flower", "flowers", "blossom", "petal", "rose", "lotus", "garden"})
        if "coffee" in subj_words:
            relevant_pool.update({"coffee", "cup", "mug", "espresso", "latte", "cafe"})
        if not any(rw in words for rw in relevant_pool):
            return True

    return False


def _extract_clean_queries(query: str) -> list[str]:
    q_low = query.lower().strip()
    cleaned = re.sub(
        r"\b(image|images|photo|photos|picture|pictures|wallpaper|wallpapers|draw|pic|pics|show|me|please|with|and|a|an|the|for|of|in)\b",
        " ",
        q_low,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    queries: list[str] = []

    if "evening" in q_low:
        for term in ["sunset coffee evening", "evening flowers sunset", "golden sunset lake", "evening sky clouds"]:
            if term not in queries:
                queries.append(term)
    if cleaned and cleaned not in queries:
        queries.insert(0, cleaned)
    for w in _extract_subject_words(query):
        if w not in queries:
            queries.append(w)
    if not queries:
        queries.append("sunset")
    return queries[:4]


def _search_openverse(term: str, overlay: str, query: str, seen_urls: set[str], limit: int = 4) -> list[dict]:
    out: list[dict] = []
    try:
        resp = requests.get(
            "https://api.openverse.org/v1/images/",
            params={
                "q": term,
                "page_size": "24",
                "page": str(random.randint(1, 3)),
            },
            headers={"User-Agent": "QueryMindAI/1.0"},
            timeout=7,
        )
        if resp.status_code == 200:
            results = resp.json().get("results") or []
            for item in results:
                img_url = (item.get("url") or item.get("thumbnail") or "").strip()
                title = (item.get("title") or term).strip()
                if not img_url or img_url in seen_urls:
                    continue
                if _is_unusual_image(img_url, title, query):
                    continue
                seen_urls.add(img_url)
                out.append({
                    "title": title[:60],
                    "overlay_text": overlay,
                    "img_url": img_url,
                })
                if len(out) >= limit:
                    break
    except Exception:
        pass
    return out


def _search_commons(term: str, overlay: str, query: str, seen_urls: set[str], limit: int = 4) -> list[dict]:
    out: list[dict] = []
    headers = {"User-Agent": "QueryMindAI/1.0 (https://querymind-ai-h8i1.onrender.com)"}
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": term,
                "gsrnamespace": "6",
                "gsrlimit": "20",
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": "640",
                "format": "json",
            },
            headers=headers,
            timeout=7,
        )
        if resp.status_code == 200:
            pages = (resp.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                raw_title = (page.get("title") or "").replace("File:", "")
                clean_title = os.path.splitext(raw_title)[0].replace("_", " ").strip()
                ii_list = page.get("imageinfo") or []
                if not ii_list:
                    continue
                info = ii_list[0]
                img_url = (info.get("thumburl") or info.get("url") or "").strip()
                if not img_url or img_url in seen_urls:
                    continue
                if _is_unusual_image(img_url, clean_title, query):
                    continue
                seen_urls.add(img_url)
                out.append({
                    "title": clean_title[:60] or term,
                    "overlay_text": overlay,
                    "img_url": img_url,
                })
                if len(out) >= limit:
                    break
    except Exception:
        pass
    return out


def search_real_images(query: str, limit: int = 12) -> list[dict]:
    search_queries = _extract_clean_queries(query)
    overlay = _build_overlay_label(query, query)
    images_out: list[dict] = []
    seen_urls: set[str] = set()

    for term in search_queries:
        if len(images_out) >= limit:
            break
        images_out.extend(_search_openverse(term, overlay, query, seen_urls, limit=3))
        if len(images_out) < limit:
            images_out.extend(_search_commons(term, overlay, query, seen_urls, limit=3))

    random.shuffle(images_out)
    return images_out[:limit]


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
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: #ffffff;
    color: #1f2937;
    display: flex;
    min-height: 100vh;
    overflow-x: hidden;
  }

  /* Sidebar */
  .sidebar {
    width: 265px;
    background: #f8fafc;
    border-right: 1px solid #e5e7eb;
    padding: 20px 16px;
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
    margin-bottom: 18px;
  }
  .brand-title {
    font-size: 18px;
    font-weight: 700;
    color: #111827;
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
    color: #6b7280;
  }
  .new-chat-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    width: 100%;
    padding: 10px 14px;
    background: #ffffff;
    border: 1px solid #e5e7eb;
    border-radius: 10px;
    color: #374151;
    font-size: 14px;
    font-weight: 500;
    text-decoration: none;
    margin-bottom: 22px;
  }
  .new-chat-btn:hover { background: #f1f5f9; }
  .section-lbl {
    font-size: 12px;
    font-weight: 600;
    color: #6b7280;
    margin-bottom: 10px;
    padding-left: 4px;
  }
  .recent-item {
    display: block;
    padding: 9px 14px;
    border-radius: 999px;
    font-size: 13.5px;
    color: #374151;
    text-decoration: none;
    margin-bottom: 6px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .recent-item.active {
    background: #eef2ff;
    color: #1e293b;
    font-weight: 600;
  }
  .recent-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    padding: 7px 12px;
    border-radius: 999px;
    font-size: 13.5px;
    color: #374151;
    margin-bottom: 6px;
  }
  .recent-row:hover { background: #f1f5f9; }
  .recent-title {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    flex: 1;
  }
  .del-btn {
    background: none;
    border: none;
    color: #9ca3af;
    font-size: 13px;
    cursor: pointer;
    padding: 2px 6px;
    border-radius: 999px;
    line-height: 1;
  }
  .del-btn:hover {
    background: #fee2e2;
    color: #dc2626;
  }
  .sidebar-bottom {
    border-top: 1px solid #e5e7eb;
    padding-top: 14px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .export-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    width: 100%;
    padding: 9px 12px;
    background: #ffffff;
    border: 1px solid #e5e7eb;
    border-radius: 8px;
    color: #374151;
    font-size: 13px;
    font-weight: 500;
    text-decoration: none;
  }
  .profile-box {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 10px;
    background: #ffffff;
    border: 1px solid #e5e7eb;
    border-radius: 12px;
  }
  .avatar {
    width: 34px;
    height: 34px;
    border-radius: 50%;
    background: #2563eb;
    color: #fff;
    font-size: 12px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .profile-info { overflow: hidden; }
  .profile-name { font-size: 13px; font-weight: 700; color: #111827; }
  .profile-email { font-size: 11px; color: #6b7280; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  /* Main Area */
  .main {
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 16px 20px 24px;
    width: 100%;
  }
  .mobile-bar {
    display: none;
    width: 100%;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 12px;
  }
  .menu-btn {
    background: #f8fafc;
    border: 1px solid #e5e7eb;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 16px;
    cursor: pointer;
    color: #111827;
  }
  .container {
    width: 100%;
    max-width: 780px;
    display: flex;
    flex-direction: column;
    flex: 1;
  }

  /* Navy Hero Banner */
  .hero-banner {
    background: linear-gradient(135deg, #0b132b 0%, #111d3a 100%);
    border-radius: 18px;
    padding: 26px 28px;
    color: #ffffff;
    box-shadow: 0 12px 28px rgba(15, 23, 42, 0.14);
    margin-bottom: 22px;
  }
  .hero-title {
    font-size: 26px;
    font-weight: 700;
    color: #38bdf8;
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 8px;
  }
  .hero-sub {
    font-size: 13.5px;
    color: #cbd5e1;
    line-height: 1.5;
  }
  .divider {
    height: 1px;
    background: #f1f5f9;
    margin-bottom: 20px;
  }

  /* Chat Messages */
  .chat-feed {
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 16px;
    margin-bottom: 20px;
    overflow-y: auto;
  }
  .msg-row {
    display: flex;
    align-items: flex-start;
    gap: 12px;
  }
  .msg-row.user { justify-content: flex-end; }
  .bot-icon {
    width: 30px;
    height: 30px;
    border-radius: 8px;
    background: #fce7f3;
    color: #db2777;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 15px;
    flex-shrink: 0;
    margin-top: 2px;
  }
  .bubble {
    font-size: 14.5px;
    line-height: 1.6;
    color: #1f2937;
    max-width: 94%;
    word-wrap: break-word;
  }
  .msg-row.user .bubble {
    background: #f1f5f9;
    padding: 10px 16px;
    border-radius: 16px;
    color: #111827;
    white-space: pre-wrap;
  }
  .md-body p { margin-bottom: 8px; }
  .md-body p:last-child { margin-bottom: 0; }
  .md-body ul, .md-body ol { padding-left: 20px; margin-bottom: 8px; }
  .md-body li { margin-bottom: 4px; }
  .md-body pre {
    background: #0f172a;
    color: #e2e8f0;
    padding: 12px 14px;
    border-radius: 10px;
    overflow-x: auto;
    margin: 10px 0;
    font-size: 13px;
    line-height: 1.5;
  }
  .md-body code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    background: #f1f5f9;
    padding: 2px 5px;
    border-radius: 5px;
    font-size: 13px;
  }
  .md-body pre code {
    background: transparent;
    padding: 0;
    color: inherit;
  }

  /* Quick Filter Chips */
  .tag-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 7px;
    margin-top: 8px;
    margin-bottom: 10px;
  }
  .tag-pill {
    background: #f1f5f9;
    border: 1px solid #e2e8f0;
    color: #1e293b;
    border-radius: 999px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
  }
  .tag-pill:hover { background: #e2e8f0; }

  /* Image Grid + Overlay Text */
  .img-gallery {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
    gap: 10px;
    margin-top: 8px;
    width: 100%;
  }
  .img-tile {
    position: relative;
    background: #0f172a;
    border: 1px solid #e5e7eb;
    border-radius: 12px;
    overflow: hidden;
    cursor: pointer;
    height: 165px;
  }
  .img-tile img {
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }
  .img-overlay {
    position: absolute;
    inset: auto 0 0 0;
    padding: 26px 10px 9px;
    background: linear-gradient(to top, rgba(15, 23, 42, 0.9), rgba(15, 23, 42, 0));
    color: #ffffff;
    font-family: Georgia, 'Times New Roman', serif;
    font-style: italic;
    font-size: 15px;
    font-weight: 700;
    text-shadow: 0 2px 6px rgba(0, 0, 0, 0.75);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Lightbox Modal */
  .lightbox {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.82);
    z-index: 200;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }
  .lightbox.open { display: flex; }
  .lightbox-card {
    background: #ffffff;
    border-radius: 14px;
    padding: 12px;
    max-width: 720px;
    width: 100%;
    box-shadow: 0 20px 45px rgba(0, 0, 0, 0.35);
  }
  .lightbox-card img {
    width: 100%;
    max-height: 70vh;
    object-fit: contain;
    border-radius: 10px;
    display: block;
    background: #0f172a;
  }
  .lightbox-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-top: 10px;
    font-size: 13px;
    color: #1f2937;
    font-weight: 600;
  }
  .lightbox-close {
    border: 1px solid #d1d5db;
    background: #f8fafc;
    color: #111827;
    border-radius: 8px;
    padding: 5px 12px;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }

  /* Pill Input Bar + Inside Mic + Plus Popover + File Chip */
  .input-wrap {
    position: relative;
    margin-top: auto;
    padding-top: 8px;
  }
  .file-chip {
    display: none;
    align-items: center;
    gap: 8px;
    background: #eff6ff;
    border: 1px solid #bfdbfe;
    color: #1d4ed8;
    font-size: 12.5px;
    font-weight: 500;
    padding: 6px 12px;
    border-radius: 999px;
    margin-bottom: 8px;
    width: fit-content;
  }
  .file-chip.show { display: inline-flex; }
  .file-chip button {
    background: none;
    border: none;
    color: #1d4ed8;
    font-weight: 700;
    cursor: pointer;
    font-size: 13px;
  }
  .plus-menu {
    display: none;
    position: absolute;
    bottom: 54px;
    left: 0;
    background: #ffffff;
    border: 1px solid #e5e7eb;
    border-radius: 14px;
    box-shadow: 0 12px 28px rgba(15, 23, 42, 0.14);
    padding: 6px;
    width: 265px;
    z-index: 80;
  }
  .plus-menu.open { display: flex; flex-direction: column; gap: 2px; }
  .plus-item {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    padding: 9px 12px;
    border: none;
    background: transparent;
    border-radius: 10px;
    font-size: 13.5px;
    color: #1f2937;
    text-align: left;
    cursor: pointer;
  }
  .plus-item:hover { background: #f1f5f9; }
  .input-bar {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .circle-btn {
    width: 38px;
    height: 38px;
    border-radius: 50%;
    border: 1px solid #e5e7eb;
    background: #ffffff;
    color: #4b5563;
    font-size: 20px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
  }
  .circle-btn:hover { background: #f8fafc; }
  .pill-box {
    flex: 1;
    display: flex;
    align-items: center;
    border-radius: 999px;
    border: 1px solid #e5e7eb;
    background: #f8fafc;
    padding: 2px 10px 2px 16px;
  }
  .pill-box:focus-within {
    background: #ffffff;
    border-color: #93c5fd;
  }
  .pill-input {
    flex: 1;
    padding: 9px 6px;
    border: none;
    background: transparent;
    font-size: 14.5px;
    color: #111827;
    outline: none;
    min-width: 0;
  }
  .inside-mic-btn {
    width: 32px;
    height: 32px;
    border-radius: 50%;
    border: none;
    background: transparent;
    color: #4b5563;
    font-size: 16px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
  }
  .inside-mic-btn:hover { background: #eef2ff; color: #1d4ed8; }
  .inside-mic-btn.listening {
    background: #fee2e2;
    color: #dc2626;
  }
  .send-circle {
    width: 40px;
    height: 40px;
    border-radius: 50%;
    border: none;
    background: #2563eb;
    color: #ffffff;
    font-size: 16px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
    box-shadow: 0 4px 10px rgba(37, 99, 235, 0.25);
  }
  .overlay {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.35);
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
    .mobile-bar { display: flex; }
    .main { padding: 12px 14px 18px; }
    .hero-banner { padding: 20px 18px; border-radius: 16px; }
    .hero-title { font-size: 21px; }
    .hero-sub { font-size: 12.5px; }
    .img-gallery { grid-template-columns: repeat(2, 1fr); }
  }
</style>
</head>
<body>

<div id="overlay" class="overlay" onclick="toggleSidebar()"></div>

<div id="lightbox" class="lightbox" onclick="closeLightbox()">
  <div class="lightbox-card" onclick="event.stopPropagation()">
    <img id="lightboxImg" src="" alt="">
    <div class="lightbox-footer">
      <span id="lightboxCaption"></span>
      <button type="button" class="lightbox-close" onclick="closeLightbox()">✕ Close</button>
    </div>
  </div>
</div>

<aside id="sidebar" class="sidebar">
  <div>
    <div class="brand-row">
      <div class="brand-title">✦ QueryMind AI</div>
      <button type="button" class="close-sidebar" onclick="toggleSidebar()">✕</button>
    </div>
    <a href="/new" class="new-chat-btn">📝 New chat</a>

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
    <a href="/export" class="export-btn">📥 Export Chat (.md)</a>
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
  <div class="mobile-bar">
    <button type="button" class="menu-btn" onclick="toggleSidebar()">☰</button>
    <span style="font-weight:700;font-size:15px;color:#111827;">✦ QueryMind AI</span>
    <a href="/new" style="text-decoration:none;font-size:13px;color:#2563eb;font-weight:600;">+ New</a>
  </div>

  <div class="container">
    <div class="hero-banner">
      <div class="hero-title">🧠 QueryMind AI</div>
      <div class="hero-sub">Groq LLM • Direct Answers • Docs (PDF/DOCX/PPTX/IMG/TXT) • Disease Check • Images</div>
    </div>

    <div class="divider"></div>

    <div class="chat-feed" id="chatFeed">
      {% if not messages %}
      <div class="msg-row">
        <div class="bot-icon">🧠</div>
        <div class="bubble md-body">Hi! This is <strong>QueryMind AI</strong>. Ask me anything.</div>
      </div>
      {% endif %}

      {% for m in messages %}
        {% if m.role == 'user' %}
        <div class="msg-row user">
          <div class="bubble">{{ m.text }}</div>
        </div>
        {% else %}
        <div class="msg-row">
          <div class="bot-icon">🧠</div>
          <div class="bubble">
            {% if m.text %}
            <div class="md-body raw-md">{{ m.text }}</div>
            {% endif %}

            {% if m.gallery %}
            <div class="tag-pills">
              <button type="button" class="tag-pill" onclick="submitQuickQuery('good evening images with flowers')">Flowers</button>
              <button type="button" class="tag-pill" onclick="submitQuickQuery('good evening images with coffee')">Coffee</button>
              <button type="button" class="tag-pill" onclick="submitQuickQuery('good evening sunset images')">Sunset</button>
              <button type="button" class="tag-pill" onclick="submitQuickQuery('good evening sky images')">Sky</button>
              <button type="button" class="tag-pill" onclick="submitQuickQuery('good evening greeting images')">Greetings</button>
            </div>
            <div class="img-gallery">
              {% for g in m.gallery %}
              <div class="img-tile" onclick="openLightbox('{{ g.img_url }}', '{{ g.overlay_text }} — {{ g.title }}')">
                <img
                  src="{{ g.img_url }}"
                  alt="{{ g.overlay_text }}"
                  loading="lazy"
                  onerror="this.parentElement.remove();"
                >
                <div class="img-overlay">{{ g.overlay_text }}</div>
              </div>
              {% endfor %}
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
        <button type="button" class="plus-item" onclick="selectTool('good evening images')">🖼️ Good Evening Images</button>
        <button type="button" class="plus-item" onclick="selectTool('Write Python code for a simple Flask route')">💻 Write Code</button>
        <button type="button" class="plus-item" onclick="selectTool('current time and date')">🕒 Current Time &amp; Date</button>
      </div>

      <form id="mainForm" class="input-bar" method="POST" action="/" enctype="multipart/form-data">
        <input id="fileInput" type="file" name="upload_file" accept=".pdf,.docx,.pptx,.txt,.png,.jpg,.jpeg,application/pdf,image/*" style="display:none;" onchange="onFileSelected()">
        <button type="button" class="circle-btn" onclick="togglePlusMenu(event)" title="Tools & Upload">+</button>
        <div class="pill-box">
          <input id="promptInput" class="pill-input" type="text" name="prompt" placeholder="Ask QueryMind AI..." autofocus>
          <button type="button" id="micBtn" class="inside-mic-btn" onclick="toggleVoiceInput()" title="Voice Input">🎙️</button>
        </div>
        <button type="submit" class="send-circle" title="Send">➤</button>
      </form>
    </div>
  </div>
</main>

<script>
  let recognition = null;
  let isListening = false;

  function submitQuickQuery(qText) {
    const inp = document.getElementById('promptInput');
    inp.value = qText;
    document.getElementById('mainForm').submit();
  }
  function openLightbox(url, caption) {
    document.getElementById('lightboxImg').src = url;
    document.getElementById('lightboxCaption').textContent = caption;
    document.getElementById('lightbox').classList.add('open');
  }
  function closeLightbox() {
    document.getElementById('lightbox').classList.remove('open');
  }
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
      inp.placeholder = 'Ask QueryMind AI...';
    };
    recognition.onend = () => {
      isListening = false;
      btn.classList.remove('listening');
      inp.placeholder = 'Ask QueryMind AI...';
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
  document.addEventListener('DOMContentLoaded', () => {
    if (window.marked) {
      document.querySelectorAll('.raw-md').forEach(el => {
        el.innerHTML = marked.parse(el.textContent);
      });
    }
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
                for w in ["image", "images", "photo", "photos", "picture", "pictures", "wallpaper", "draw", "pic", "pics", "greeting", "scenery", "art", "generate image", "create image"]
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
                gallery = search_real_images(q, limit=12)
                if gallery:
                    messages.append({
                        "role": "assistant",
                        "text": f"Images for **{q}**:",
                        "gallery": gallery,
                    })
                else:
                    messages.append({
                        "role": "assistant",
                        "text": f"No clean matching images found right now for **{q}**.",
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