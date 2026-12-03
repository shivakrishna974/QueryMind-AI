import os
import io
import html
import base64
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from typing import Any

import requests
from pypdf import PdfReader
from docx import Document as DocxDocument
from pptx import Presentation
from flask import Flask, request, jsonify, render_template_string, session, redirect, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "querymind-server-secret-2026")
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024  # 15 MB upload limit

IST = timezone(timedelta(hours=5, minutes=30))
ALLOWED_EXTS = {".pdf", ".docx", ".pptx", ".txt", ".png", ".jpg", ".jpeg", ".webp"}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def get_groq_api_key() -> str:
    """Read GROQ_API_KEY from environment variable or local .streamlit/secrets.toml."""
    env_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        secrets_path = os.path.join(".streamlit", "secrets.toml")
        if os.path.exists(secrets_path):
            with open(secrets_path, "r", encoding="utf-8") as f:
                for line in f:
                    m = re.match(r'^\s*GROQ_API_KEY\s*=\s*["\']?([^"\'\r\n]+)["\']?\s*$', line)
                    if m and m.group(1).strip():
                        return m.group(1).strip()
    except Exception:
        pass
    return ""


def get_current_ist_str() -> str:
    now_ist = datetime.now(IST)
    return now_ist.strftime("%A, %B %d, %Y at %I:%M %p IST")


def extract_document_text(file_storage: Any, ext: str, max_chars: int = 18000) -> tuple[str, str]:
    raw: bytes = file_storage.read()
    if ext == ".txt":
        txt = raw.decode("utf-8", errors="replace").strip()
        return txt[:max_chars], "TXT File"

    if ext == ".pdf":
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
        doc = DocxDocument(io.BytesIO(raw))
        parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        for tbl in doc.tables:
            for row in tbl.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)[:max_chars], "DOCX Document"

    if ext == ".pptx":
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


class _DDGParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_title: list[str] = []
        self._cur_href = ""
        self._cur_snippet: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = str(attr_map.get("class") or "")
        if tag == "a" and ("result__a" in cls or "result-link" in cls):
            self._in_title = True
            self._cur_title = []
            self._cur_href = str(attr_map.get("href") or "")
        elif tag in ("a", "div", "span") and ("result__snippet" in cls or "result-snippet" in cls):
            self._in_snippet = True
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_title and tag == "a":
            self._in_title = False
            title_txt = "".join(self._cur_title).strip()
            href = self._cur_href.strip()
            if "uddg=" in href:
                q_part = href.split("uddg=", 1)[1].split("&", 1)[0]
                href = urllib.parse.unquote(q_part)
            if title_txt and href.startswith("http"):
                self.results.append({"title": title_txt[:80], "url": href, "snippet": ""})
        elif self._in_snippet and tag in ("a", "div", "span"):
            self._in_snippet = False
            snip_txt = " ".join("".join(self._cur_snippet).split()).strip()
            if snip_txt and self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snip_txt[:220]

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)


def search_web(query: str, max_results: int = 4) -> list[dict[str, str]]:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    results: list[dict[str, str]] = []

    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query, "kl": "in-en"},
            headers=headers,
            timeout=6,
        )
        if resp.status_code == 200 and "anomaly-modal" not in resp.text.lower():
            parser = _DDGParser()
            parser.feed(resp.text)
            for item in parser.results:
                if "duckduckgo.com" in item["url"]:
                    continue
                results.append(item)
                if len(results) >= max_results:
                    return results
    except requests.RequestException:
        pass

    if not results:
        try:
            ddg_json = requests.get(
                "https://api.duckduckgo.com/",
                params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
                headers={"User-Agent": BROWSER_UA},
                timeout=5,
            )
            if ddg_json.status_code == 200:
                payload = ddg_json.json()
                if payload.get("AbstractText"):
                    results.append({
                        "title": str(payload.get("Heading") or query)[:80],
                        "url": str(payload.get("AbstractURL") or "https://duckduckgo.com"),
                        "snippet": str(payload.get("AbstractText"))[:220],
                    })
                for topic in (payload.get("RelatedTopics") or [])[:max_results]:
                    if isinstance(topic, dict) and topic.get("Text"):
                        results.append({
                            "title": str(topic.get("Text"))[:65],
                            "url": str(topic.get("FirstURL") or "https://duckduckgo.com"),
                            "snippet": str(topic.get("Text"))[:200],
                        })
        except requests.RequestException:
            pass

    return results[:max_results]


def _normalize_image_query(raw_query: str) -> str:
    stripped = re.sub(
        r"\b(image|images|eimages|photo|photos|picture|pictures|wallpaper|wallpapers|pic|pics|show|me|please|find|search|for)\b",
        " ",
        raw_query,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s+", " ", stripped).strip()
    return compact or raw_query.strip() or "nature sunrise"


def _is_valid_image_url(url: str) -> bool:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://www.bing.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "image" not in ctype and "octet-stream" not in ctype:
                return False
            chunk = resp.read(1024)
            return len(chunk) > 200
    except Exception:
        return False


def _search_bing_browser_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        resp = requests.get(
            "https://www.bing.com/images/search",
            params={"q": clean_q, "form": "HDRSC2", "first": "1", "adlt": "moderate"},
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IN,en;q=0.9",
            },
            timeout=8,
        )
        if resp.status_code == 200:
            raw_html = html.unescape(resp.text)
            murls = re.findall(r'"murl":"(https?://[^"]+)"', raw_html)
            turls = re.findall(r'"turl":"(https?://[^"]+)"', raw_html)
            seen: set[str] = set()
            for idx, m_url in enumerate(murls):
                chosen = ""
                if m_url not in seen and _is_valid_image_url(m_url):
                    chosen = m_url
                elif idx < len(turls) and turls[idx] not in seen and _is_valid_image_url(turls[idx]):
                    chosen = turls[idx]
                if chosen:
                    seen.add(chosen)
                    items.append({
                        "source": "Bing Web",
                        "title": f"{clean_q.title()} #{len(items) + 1}"[:70],
                        "img_url": chosen,
                        "page_url": chosen,
                    })
                    if len(items) >= limit:
                        return items[:limit]
    except Exception:
        pass
    return items


def _search_ddg_browser_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": BROWSER_UA, "Referer": "https://duckduckgo.com/"})
        tok_res = sess.post("https://duckduckgo.com/", data={"q": clean_q}, timeout=7)
        m = re.search(r'vqd=["\']([^"\']+)["\']', tok_res.text)
        if not m:
            return items
        vqd = m.group(1)
        img_res = sess.get(
            "https://duckduckgo.com/i.js",
            params={"l": "in-en", "o": "json", "q": clean_q, "vqd": vqd, "f": ",,,", "p": "1"},
            timeout=7,
        )
        if img_res.status_code == 200:
            results = (img_res.json() or {}).get("results") or []
            seen: set[str] = set()
            for r_item in results:
                if not isinstance(r_item, dict):
                    continue
                candidate = str(r_item.get("image") or r_item.get("thumbnail") or "").strip()
                if candidate and candidate not in seen and _is_valid_image_url(candidate):
                    seen.add(candidate)
                    items.append({
                        "source": "DuckDuckGo Web",
                        "title": str(r_item.get("title") or f"{clean_q.title()} #{len(items) + 1}")[:70],
                        "img_url": candidate,
                        "page_url": str(r_item.get("url") or candidate),
                    })
                    if len(items) >= limit:
                        break
    except Exception:
        pass
    return items


def search_sources_images(query: str, limit: int = 3) -> list[dict[str, str]]:
    cap = min(max(1, limit), 3)
    term = _normalize_image_query(query)
    items: list[dict[str, str]] = []
    existing_urls: set[str] = set()

    for b_item in _search_bing_browser_images(term, limit=cap):
        if b_item["img_url"] not in existing_urls:
            existing_urls.add(b_item["img_url"])
            items.append(b_item)
            if len(items) >= cap:
                return items[:cap]

    if len(items) < cap:
        for d_item in _search_ddg_browser_images(term, limit=cap - len(items)):
            if d_item["img_url"] not in existing_urls:
                existing_urls.add(d_item["img_url"])
                items.append(d_item)
                if len(items) >= cap:
                    return items[:cap]

    if len(items) < cap:
        try:
            ov = requests.get(
                "https://api.openverse.org/v1/images/",
                params={"q": term, "page_size": "8"},
                headers={"User-Agent": "QueryMindAI/1.0"},
                timeout=7,
            )
            if ov.status_code == 200:
                for o_item in (ov.json() or {}).get("results") or []:
                    if not isinstance(o_item, dict):
                        continue
                    img_u = str(o_item.get("url") or o_item.get("thumbnail") or "").strip()
                    if img_u and img_u not in existing_urls and _is_valid_image_url(img_u):
                        existing_urls.add(img_u)
                        items.append({
                            "source": "Openverse Web",
                            "title": str(o_item.get("title") or f"{term.title()} #{len(items) + 1}")[:70],
                            "img_url": img_u,
                            "page_url": str(o_item.get("foreign_landing_url") or img_u),
                        })
                        if len(items) >= cap:
                            break
        except Exception:
            pass

    return items[:cap]


def call_groq(system_msg: str, user_msg: str) -> tuple[str, str]:
    groq_key = get_groq_api_key()
    if not groq_key:
        return "GROQ_API_KEY set cheyyaledu.", ""

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }

    candidates = [
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
    ]
    last_err = ""
    for model_name in candidates:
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
                timeout=20,
            )
            if r.status_code == 200:
                data = r.json()
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    reply = str(msg.get("content") or "").strip()
                    if reply:
                        return reply, model_name
            last_err = f"({model_name} -> {r.status_code}): {r.text[:160]}"
            if r.status_code not in (400, 404):
                return f"Groq API Error {last_err}", ""
        except requests.RequestException as e:
            last_err = f"({model_name}): {e}"

    return f"Groq Request Failed {last_err}", ""


def analyze_uploaded_image_with_groq(img_bytes: bytes, ext: str, user_prompt: str) -> tuple[str, str]:
    groq_key = get_groq_api_key()
    if not groq_key:
        return "GROQ_API_KEY set cheyyaledu.", ""

    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    data_url = f"data:{mime};base64,{b64_img}"

    headers = {
        "Authorization": f"Bearer {groq_key}",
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
                            "content": "You are QueryMind AI. Analyze the uploaded image clearly and provide concise bullet points.",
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
                choices = r.json().get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    reply = str(msg.get("content") or "").strip()
                    if reply:
                        return reply, m
        except requests.RequestException:
            pass

    return call_groq(
        "You are QueryMind AI. Explain what details the user can ask about their uploaded image.",
        f"Uploaded image ({ext}) with instruction: {user_prompt}",
    )


@app.route("/api/images", methods=["GET"])
def api_images():
    q = (request.args.get("q") or "").strip()
    limit = int(request.args.get("limit") or 3)
    if not q:
        return jsonify({"error": "Missing query parameter 'q'"}), 400
    imgs = search_sources_images(q, limit=limit)
    return jsonify({"query": _normalize_image_query(q), "images": imgs})


@app.route("/api/image", methods=["POST"])
def api_image_post():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("query") or payload.get("prompt") or "").strip()
    limit = int(payload.get("limit") or 3)
    if not q:
        return jsonify({"error": "Missing 'query'"}), 400
    imgs = search_sources_images(q, limit=limit)
    return jsonify({"query": _normalize_image_query(q), "images": imgs})


@app.route("/api/chat", methods=["POST"])
def api_chat():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("prompt") or "").strip()
    if not q:
        return jsonify({"error": "Missing 'prompt'"}), 400
    ans, model_used = call_groq(
        "You are QueryMind AI, a clear and helpful AI assistant.",
        q,
    )
    return jsonify({"answer": ans, "model": model_used})


TPL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>QueryMind AI Server</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f8fafc; color: #0f172a; padding: 24px; }
  .box { max-width: 780px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 24px; }
  h1 { font-size: 22px; margin-bottom: 8px; }
  p { color: #475569; font-size: 14px; margin-bottom: 16px; }
  form { display: flex; gap: 10px; margin-bottom: 20px; }
  input { flex: 1; padding: 10px 14px; border: 1px solid #cbd5e1; border-radius: 10px; font-size: 14px; }
  button { padding: 10px 18px; border: none; border-radius: 10px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }
  .msg { background: #f1f5f9; padding: 14px; border-radius: 12px; margin-bottom: 16px; white-space: pre-wrap; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 12px; }
  .card { border: 1px solid #e2e8f0; border-radius: 12px; padding: 8px; background: #fff; }
  .card img { width: 100%; height: 140px; object-fit: cover; border-radius: 8px; }
  .badge { font-size: 11px; color: #1d4ed8; font-weight: 600; margin-top: 6px; display: block; }
</style>
</head>
<body>
<div class="box">
  <h1>🧠 QueryMind AI Server</h1>
  <p>Browser image search + Groq LLM backend. Try typing a name or topic (e.g., <b>Charminar</b> or <b>Good Evening</b>).</p>
  <form method="POST" action="/">
    <input type="text" name="prompt" placeholder="Ask or search images..." autofocus>
    <button type="submit">Send</button>
  </form>
  {% if answer %}
  <div class="msg">{{ answer }}</div>
  {% endif %}
  {% if web_images %}
  <div class="grid">
    {% for item in web_images %}
    <div class="card">
      <img src="{{ item.img_url }}" alt="{{ item.title }}" onerror="this.style.display='none'">
      <span class="badge">{{ item.source }} • {{ item.title }}</span>
    </div>
    {% endfor %}
  </div>
  {% endif %}
</div>
</body>
</html>"""


@app.route("/", methods=["GET", "POST"])
def home():
    answer = ""
    web_images: list[dict[str, str]] = []
    if request.method == "POST":
        q = (request.form.get("prompt") or "").strip()
        if q:
            q_low = q.lower()
            is_img = any(w in q_low for w in ["image", "images", "eimages", "photo", "photos", "picture", "wallpaper", "pic"]) or (
                len(q.split()) <= 3 and "?" not in q_low
            )
            if is_img:
                web_images = search_sources_images(q, limit=3)
                answer = f"Browser image results for: {q}" if web_images else f"No images found for: {q}"
            else:
                ans, model_used = call_groq(
                    f"You are QueryMind AI. Current IST time: {get_current_ist_str()}.",
                    q,
                )
                answer = f"{ans}\n\n[Model: {model_used}]" if model_used else ans
    return render_template_string(TPL, answer=answer, web_images=web_images)


@app.route("/new")
def new_chat():
    session.clear()
    return redirect(url_for("home"))


@app.route("/health")
def health():
    return jsonify({"status": "ok", "groq_configured": bool(get_groq_api_key())})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)