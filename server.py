import base64
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, jsonify, redirect, render_template_string, request, session
import requests

try:
    from ddgs import DDGS
except ImportError:
    DDGS = None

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
_MODEL_CACHE = {"value": None, "expires_at": 0.0}
_VISION_MODEL_CACHE = {"value": None, "expires_at": 0.0}
_CACHE_TTL_SECONDS = 900.0

BLOCKED_IMG_WORDS = [
    "waheguru", "onkar", "punjabi", "gurpurab", "sikh", "golden-temple",
    "guardian", "season", "poster", "angel", "clipart", "vector",
    "pngtree", "vecteezy", "dreamstime", "istockphoto", "shutterstock",
    "depositphotos", "alamy", "123rf", "freepik", "logo", "lottery", "sunglasses"
]


def get_ist_now() -> datetime:
    return datetime.now(IST)


def get_current_ist_str() -> str:
    return get_ist_now().strftime("%A, %B %d, %Y at %I:%M %p IST")


def get_active_model() -> str:
    now = time.monotonic()
    if _MODEL_CACHE["value"] and now < _MODEL_CACHE["expires_at"]:
        return _MODEL_CACHE["value"]

    if not GROQ_API_KEY:
        return "llama-3.3-70b-versatile"

    try:
        r = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=5,
        )
        if r.status_code == 200:
            available = [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]
            preferred = [
                "llama-3.3-70b-versatile",
                "openai/gpt-oss-20b",
                "qwen/qwen3-32b",
                "openai/gpt-oss-120b",
                "llama-3.1-8b-instant",
            ]
            for model in preferred:
                if model in available:
                    _MODEL_CACHE["value"] = model
                    _MODEL_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS
                    return model
            for m in available:
                ml = m.lower()
                if any(fam in ml for fam in ["gpt-oss", "llama", "qwen", "gemma"]) and not any(
                    bad in ml for bad in ["guard", "whisper", "tts", "orpheus", "vision", "canopylabs", "safeguard"]
                ):
                    _MODEL_CACHE["value"] = m
                    _MODEL_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS
                    return m
    except Exception:
        pass

    selected = "llama-3.3-70b-versatile"
    _MODEL_CACHE["value"] = selected
    _MODEL_CACHE["expires_at"] = now + 120.0
    return selected


def call_groq_safe(
    prompt: str,
    json_mode: bool = False,
    temperature: float = 0.2,
    preferred_models: list[str] | None = None,
    max_tokens: int | None = None,
) -> tuple[str, str]:
    """Call Groq safely with JSON fallback and automatic model fallback"""
    if not GROQ_API_KEY:
        return "GROQ_API_KEY is not set in environment variables.", ""

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    models_to_try = preferred_models or [
        get_active_model(),
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
    ]
    last_err = ""

    for model in dict.fromkeys(models_to_try):
        try:
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
            }
            if max_tokens is not None:
                payload["max_tokens"] = max_tokens
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            if "qwen" in model.lower():
                payload["reasoning_effort"] = "none"

            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=18,
            )
            if resp.status_code == 200:
                data = resp.json()
                content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
                if json_mode and not content:
                    continue
                return content, model
            last_err = f"({model} -> {resp.status_code}): {resp.text[:160]}"
            if resp.status_code not in (400, 404, 429):
                return f"Groq API Error {last_err}", ""
        except Exception as e:
            last_err = f"({model}): {e}"

    return f"Groq Request Failed {last_err}", ""


def _is_valid_image_url(url: str, title: str = "", blocked_words: list[str] | None = None) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    u_low = url.lower()
    t_low = (title or "").lower()

    if blocked_words and any(bw in u_low or bw in t_low for bw in blocked_words):
        return False

    bad_exts = (".svg", ".gif", ".php", ".asp", ".aspx", ".html", ".htm")
    path_only = u_low.split("?", 1)[0]
    if path_only.endswith(bad_exts):
        return False

    return True


def _extract_core_subject(query: str) -> str:
    q_low = (query or "").strip().lower()
    cleaned = re.sub(
        r"\b(images?|photos?|wallpapers?|pictures?|pics?|with|name|on|photo|please|show|me|find|get)\b",
        " ",
        q_low,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or (query or "").strip()


def _build_image_queries(query: str) -> list[str]:
    base_q = (query or "").strip()
    core = _extract_core_subject(base_q)
    queries = []
    if core:
        queries.append(f"{core} nature landscape")
        queries.append(f"{core} photograph")
    if base_q and base_q.lower() not in [q.lower() for q in queries]:
        queries.append(base_q)
    return list(dict.fromkeys([q for q in queries if q]))


def _get_wiki_topics_for_query(query: str) -> list[str]:
    base_q = (query or "").strip()
    core = _extract_core_subject(base_q)
    topics = [core, base_q]
    return list(dict.fromkeys([t for t in topics if t]))


def fetch_wikipedia_images(topics: list[str], limit: int = 4) -> list[str]:
    """Fetch official images directly from Wikipedia REST/Action APIs"""
    found = []
    for topic in topics:
        if not topic or not topic.strip():
            continue
        try:
            search_q = urllib.parse.quote(topic.strip())
            search_url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={search_q}&limit=4&namespace=0&format=json"
            req = urllib.request.Request(search_url, headers={"User-Agent": "QueryMindAI/1.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                search_data = json.loads(resp.read().decode())
                titles = search_data[1] if len(search_data) > 1 and search_data[1] else [topic.strip()]

            for title in titles:
                encoded = urllib.parse.quote(title.replace(" ", "_"))
                url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}"
                req2 = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
                with urllib.request.urlopen(req2, timeout=2.5) as resp2:
                    data = json.loads(resp2.read().decode())
                    img = (data.get("originalimage") or {}).get("source") or (data.get("thumbnail") or {}).get("source")
                    if img and _is_valid_image_url(img, title, BLOCKED_IMG_WORDS) and img not in found:
                        found.append(img)
                if len(found) >= limit:
                    return found[:limit]
        except Exception:
            continue
    return found[:limit]


def fetch_wikipedia_summary(topic: str) -> tuple[str, list]:
    """Fetch both text summary and official image from Wikipedia API"""
    if not topic:
        return "", []
    try:
        search_q = urllib.parse.quote(topic.strip())
        search_url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={search_q}&limit=1&namespace=0&format=json"
        req = urllib.request.Request(search_url, headers={"User-Agent": "QueryMindAI/1.0"})
        with urllib.request.urlopen(req, timeout=2.2) as resp:
            search_data = json.loads(resp.read().decode())
            best_title = search_data[1][0] if search_data[1] else topic.strip()

        encoded = urllib.parse.quote(best_title.replace(" ", "_"))
        url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}"
        req2 = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
        with urllib.request.urlopen(req2, timeout=2.2) as resp2:
            data = json.loads(resp2.read().decode())
            extract = data.get("extract", "")
            img = (data.get("originalimage") or {}).get("source") or (data.get("thumbnail") or {}).get("source")
            imgs = [img] if (img and _is_valid_image_url(img, best_title, BLOCKED_IMG_WORDS)) else []
            return extract, imgs
    except Exception:
        return "", []


def _overlay_greeting_on_image(url: str, banner_text: str) -> str:
    """Download an image and render a clean banner automatically using Pillow when requested"""
    if not banner_text or not url or url.startswith("data:"):
        return url
    try:
        from PIL import Image, ImageDraw, ImageFont

        req = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()

        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        if max(img.size) > 720:
            img.thumbnail((720, 720), Image.Resampling.LANCZOS)

        w, h = img.size
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        font_size = max(18, min(w // 12, 42))
        font = None
        for fname in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "arial.ttf"):
            try:
                font = ImageFont.truetype(fname, font_size)
                break
            except Exception:
                continue
        if font is None:
            font = ImageFont.load_default()

        bbox = draw.textbbox((0, 0), banner_text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad_x, pad_y = max(14, w // 36), max(8, h // 55)
        box_w = min(w - 16, tw + pad_x * 2)
        box_h = th + pad_y * 2
        box_x = max(8, (w - box_w) // 2)
        box_y = max(10, h - box_h - max(12, h // 22))

        draw.rounded_rectangle(
            [box_x, box_y, box_x + box_w, box_y + box_h],
            radius=14,
            fill=(15, 23, 42, 195),
            outline=(255, 223, 0, 235),
            width=2,
        )
        tx = box_x + (box_w - tw) // 2 - bbox[0]
        ty = box_y + (box_h - th) // 2 - bbox[1]
        draw.text((tx + 2, ty + 2), banner_text, fill=(0, 0, 0, 220), font=font)
        draw.text((tx, ty), banner_text, fill=(255, 235, 130, 255), font=font)

        composed = Image.alpha_composite(img, overlay).convert("RGB")
        buf = io.BytesIO()
        composed.save(buf, format="JPEG", quality=85)
        b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:image/jpeg;base64,{b64_str}"
    except Exception:
        return url


def _apply_auto_image_banners(query: str, urls: list[str]) -> list[str]:
    q_low = (query or "").strip().lower()
    if "with " in q_low and " on photo" in q_low:
        m = re.search(r"\bwith\s+(.+?)\s+on\s+photo", q_low)
        if m:
            label = m.group(1).strip().title()
            if label and urls:
                return [_overlay_greeting_on_image(u, label) for u in urls]
    return urls


def search_internet(query: str, wiki_topic: str = "", limit: int = 6) -> dict:
    """Fetch live web snippets, sports scores/news, and images directly from DDGS & Wikipedia"""
    web_results = []
    image_urls = []
    q_low = (query or "").lower()
    is_pure_image_req = any(
        k in q_low
        for k in ["image", "images", "photo", "photos", "wallpaper", "wallpapers", "picture", "pictures", "pic"]
    )
    is_sports_req = any(
        k in q_low
        for k in ["cricket", "score", "scores", "match", "ipl", "t20", "odi", "test", "world cup", "vs", "football"]
    )

    if DDGS is not None:
        try:
            with DDGS() as ddgs:
                if not is_pure_image_req:
                    search_q = f"{query} live score result" if is_sports_req and "score" not in q_low else query
                    limit_txt = 5 if is_sports_req else 3
                    for r in ddgs.text(search_q, region="in-en", max_results=limit_txt):
                        web_results.append(f"{r.get('title', '')}: {r.get('body', '')}")

                    if is_sports_req:
                        try:
                            for n in ddgs.news(query, region="in-en", max_results=3):
                                web_results.append(f"[News] {n.get('title', '')}: {n.get('body', '')}")
                        except Exception:
                            pass

                if is_pure_image_req or "image" in q_low or "photo" in q_low:
                    for sq in _build_image_queries(query):
                        for img in ddgs.images(sq, region="in-en", safesearch="on", max_results=16):
                            url = (img.get("image") or "").strip()
                            title = img.get("title") or ""
                            if _is_valid_image_url(url, title, BLOCKED_IMG_WORDS) and url not in image_urls:
                                image_urls.append(url)
                            if len(image_urls) >= limit:
                                break
                        if len(image_urls) >= limit:
                            break
        except Exception as e:
            print(f"DDGS warning: {e}")

    if (is_pure_image_req or "image" in q_low or "photo" in q_low) and len(image_urls) < limit:
        wiki_topics = ([wiki_topic] if wiki_topic else []) + _get_wiki_topics_for_query(query)
        wiki_imgs = fetch_wikipedia_images(wiki_topics, limit=limit)
        for w_img in wiki_imgs:
            if w_img not in image_urls:
                image_urls.append(w_img)
            if len(image_urls) >= limit:
                break

    if not is_pure_image_req and not is_sports_req and not web_results:
        wiki_text, wiki_imgs = fetch_wikipedia_summary(wiki_topic or query)
        if wiki_text:
            web_results.append(f"Wikipedia Summary: {wiki_text}")
        if wiki_imgs:
            image_urls = wiki_imgs

    final_images = _apply_auto_image_banners(query, image_urls[:limit])
    return {"snippets": "\n".join(web_results), "images": final_images}


def generate_web_answer(question: str, snippets: str) -> tuple[str, str]:
    today_str = get_ist_now().strftime("%A, %B %d, %Y at %I:%M %p IST")
    q_low = (question or "").lower()
    is_image_query = any(w in q_low for w in ["image", "images", "photo", "photos", "picture", "pictures", "wallpaper", "wallpapers", "pic"])
    is_sports_query = any(w in q_low for w in ["cricket", "score", "scores", "match", "ipl", "t20", "odi", "test", "world cup", "vs", "football"])

    if is_image_query:
        prompt = f"""
        You are QueryMind AI. The user asked for images/photos for: "{question}".
        Do NOT suggest websites, apps, or platforms like Pinterest, Unsplash, Pexels, Tenor, GIPHY, or Instagram, and do NOT write tables or search tips.
        Reply in ONE complete, direct sentence stating that the requested images are shown below for preview and download.
        Reply in English by default.
        """
        return call_groq_safe(prompt, json_mode=False, temperature=0.15, max_tokens=160)

    if is_sports_query:
        prompt = f"""
        You are QueryMind AI. Current exact local date and time is: {today_str}.
        The user is asking for cricket/sports match scores: "{question}".
        Directly extract and display the actual match names, team scores, overs, status, or recent match results found in the Search Results below using clean bullet points or a concise match summary.
        Search Results:
        {snippets if snippets.strip() else "No live score snippets returned at this moment."}
        """
        return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=550)

    prompt = f"""
    You are QueryMind AI. Current exact local date, day, and time is: {today_str}.
    Answer the user's question clearly and helpfully using the search results below.
    Do NOT suggest external websites or apps; answer the question directly.
    User Question: {question}
    Search Results:
    {snippets if snippets.strip() else "No live snippets returned; provide the best factual overview directly."}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=450)


def extract_document_text(file_storage, ext: str, max_chars: int = 12000) -> tuple[str, str]:
    raw = file_storage.read()
    if ext == ".txt":
        return raw.decode("utf-8", errors="replace").strip()[:max_chars], "TXT File"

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


def analyze_uploaded_image_with_groq(img_bytes: bytes, ext: str, user_prompt: str) -> tuple[str, str]:
    if not GROQ_API_KEY:
        return "GROQ_API_KEY is not set.", ""

    now = time.monotonic()
    vision_model = _VISION_MODEL_CACHE["value"] if now < _VISION_MODEL_CACHE["expires_at"] else None
    if vision_model is None:
        try:
            r = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                timeout=5,
            )
            if r.status_code == 200:
                avail = [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]
                for vm in [
                    "meta-llama/llama-4-scout-17b-16e-instruct",
                    "meta-llama/llama-4-maverick-17b-128e-instruct",
                    "llama-3.2-90b-vision-preview",
                    "llama-3.2-11b-vision-preview",
                ]:
                    if vm in avail:
                        vision_model = vm
                        break
        except Exception:
            pass
        _VISION_MODEL_CACHE["value"] = vision_model
        _VISION_MODEL_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS

    if vision_model:
        mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
        data_url = f"data:{mime};base64,{base64.b64encode(img_bytes).decode('utf-8')}"
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": vision_model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                {"type": "image_url", "image_url": {"url": data_url}},
                            ],
                        }
                    ],
                    "temperature": 0.3,
                    "max_tokens": 700,
                },
                timeout=20,
            )
            if resp.status_code == 200:
                content = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
                if content:
                    return content, vision_model
        except Exception:
            pass

    return call_groq_safe(
        f"You are QueryMind AI. User uploaded an image ({ext}) with instruction: {user_prompt}. Respond clearly in bullet points.",
        json_mode=False,
        temperature=0.3,
        max_tokens=500,
    )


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
            <div class="img-gallery">
              {% for g in m.gallery %}
              <div class="img-tile" onclick="openLightbox('{{ g.img_url }}', '{{ g.overlay_text }}')">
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
        <button type="button" class="plus-item" onclick="selectTool('good evening images')">🖼️ Search Images</button>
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


@app.route("/api/image", methods=["POST"])
def api_image():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("prompt") or "").strip()
    if not q:
        return jsonify({"ok": False, "images": []}), 400
    res = search_internet(q, limit=6)
    return jsonify({"ok": True, "images": res.get("images") or []})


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
                        messages.append({"role": "assistant", "text": f"Could not extract text from **{fname}**."})
                    else:
                        prompt = (
                            f"You are QueryMind AI. Summarize and answer based on '{fname}' ({meta_info}).\n"
                            f"Instruction: {user_prompt}\n\nContent:\n{doc_text}"
                        )
                        ans, model_used = call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=700)
                        tag = f"\n\n*[Summary • {meta_info} • Model: {model_used}]*" if model_used else ""
                        messages.append({"role": "assistant", "text": f"{ans}{tag}"})
                except Exception as e:
                    messages.append({"role": "assistant", "text": f"Error reading **{fname}**: {e}"})

            session["messages"] = messages[-6:]
            session["recent_titles"] = recent_titles

        elif q:
            messages.append({"role": "user", "text": q})
            if len(messages) == 1:
                recent_titles = ([q[:28]] + recent_titles)[:5]

            q_lower = q.lower()
            is_time_q = any(
                w in q_lower for w in ["current time", "current date", "what time", "what date", "today's date", "time now", "date now"]
            )
            is_disease_q = any(
                w in q_lower for w in ["disease prediction", "predict disease", "symptoms", "fever", "cough", "pain", "infection", "diagnosis", "health check"]
            )
            is_img = any(
                w in q_lower
                for w in ["image", "images", "photo", "photos", "picture", "pictures", "wallpaper", "wallpapers", "draw", "pic", "pics", "greeting", "scenery", "art"]
            )

            if is_time_q and not is_img:
                messages.append({"role": "assistant", "text": f"Current Date & Time (IST): **{get_current_ist_str()}**"})
            elif is_disease_q and not is_img:
                prompt = (
                    "You are QueryMind AI Health Assistant. Analyze the symptoms clearly in bullet points: "
                    "possible conditions, self-care precautions, when to see a doctor, and a brief note that this is informational only.\n\n"
                    f"User Input: {q}"
                )
                ans, model_used = call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=700)
                tag = f"\n\n*[Health Assistant • Model: {model_used}]*" if model_used else ""
                messages.append({"role": "assistant", "text": f"{ans}{tag}"})
            elif is_img:
                web_res = search_internet(q, wiki_topic=_extract_core_subject(q), limit=6)
                ans, _ = generate_web_answer(q, web_res.get("snippets") or "")
                overlay_label = _extract_core_subject(q).title()[:30] or "Photo"
                gallery = [{"img_url": u, "overlay_text": overlay_label} for u in (web_res.get("images") or [])]
                messages.append({
                    "role": "assistant",
                    "text": ans,
                    "gallery": gallery,
                })
            else:
                today_str = get_current_ist_str()
                prompt = (
                    f"You are QueryMind AI, a helpful, direct AI assistant. Current exact local date and time is: {today_str}.\n"
                    "Answer clearly and directly in English unless another language is requested.\n\n"
                    f"User Question: {q}"
                )
                ans, model_used = call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=600)
                tag = f"\n\n*[Model: {model_used}]*" if model_used else ""
                messages.append({"role": "assistant", "text": f"{ans}{tag}"})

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