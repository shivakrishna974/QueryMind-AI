import os
import io
import csv
import uuid
import html
import random
import base64
import calendar
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from typing import Any

import requests
from pypdf import PdfReader
from docx import Document as DocxDocument
from pptx import Presentation
from flask import Flask, request, jsonify, render_template_string, session, redirect, url_for

try:
    from asgiref.wsgi import WsgiToAsgi
except ImportError:
    WsgiToAsgi = None

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "querymind-server-secret-2026")
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024  # 15 MB upload limit

IST = timezone(timedelta(hours=5, minutes=30))
ALLOWED_EXTS = {".pdf", ".docx", ".pptx", ".csv", ".txt", ".png", ".jpg", ".jpeg", ".webp"}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SERVER_IMG_CACHE: dict[str, bytes] = {}
_YEAR_FESTIVAL_CACHE: dict[int, list[dict[str, str]]] = {}

_CITY_COUNTRY_NOISE = {
    "singapore", "london", "paris", "tokyo", "dubai", "york", "america",
    "usa", "uk", "india", "china", "japan", "germany", "france", "italy",
    "spain", "canada", "australia", "russia", "brazil", "chateau", "street",
    "bus", "city", "country", "town", "urban", "downtown", "building"
}


def _read_env_value(key_name: str) -> str:
    """Read a key from os.environ or local .env file (handles UTF-8 BOM & quotes)."""
    env_val = (os.environ.get(key_name) or "").strip()
    if env_val:
        return env_val

    base_dir = os.path.dirname(os.path.abspath(__file__))
    env_path = os.path.join(base_dir, ".env")
    try:
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == key_name:
                        clean_val = v.strip().strip('"').strip("'")
                        if clean_val:
                            os.environ[key_name] = clean_val
                            return clean_val
    except Exception:
        pass
    return ""


def get_groq_api_key() -> str:
    return _read_env_value("GROQ_API_KEY")


def get_unsplash_access_key() -> str:
    return _read_env_value("UNSPLASH_ACCESS_KEY")


def get_current_ist_str() -> str:
    now_ist = datetime.now(IST)
    return now_ist.strftime("%A, %B %d, %Y at %I:%M %p IST")


def get_current_year() -> int:
    return datetime.now(IST).year


def extract_target_year(text: str) -> int:
    """Extract requested 4-digit year (e.g. 2026, 2027, 2028) or fall back to current IST year."""
    m = re.search(r"\b(20\d{2})\b", text or "")
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return get_current_year()


def detect_language_mode(text: str) -> str:
    """Detect Telugu script, Telugu in Latin script (Tenglish), or English."""
    raw = (text or "").strip()
    if not raw:
        return "en"
    if any("\u0c00" <= ch <= "\u0c7f" for ch in raw):
        return "te"

    low = raw.lower()
    tenglish_markers = {
        "enti", "ela", "eppudu", "ekkada", "enduku", "cheppu", "cheyyi", "cheyali",
        "undhi", "undi", "unnayi", "ravatledu", "vasthundi", "vasthunnayi", "pettu",
        "pettali", "naku", "meeru", "maku", "ivala", "ivaala", "rep", "repu",
        "jathakam", "rashi", "rashulu", "nakshatram", "grhalu", "panchangam",
        "telugu", "namaskaram", "chaala", "chala", "baagundi", "bagundi", "ivvu"
    }
    tokens = set(re.findall(r"[a-z]+", low))
    if len(tokens & tenglish_markers) >= 1:
        return "te-latn"
    return "en"


def build_language_instruction(text: str) -> str:
    lang = detect_language_mode(text)
    if lang == "te":
        return "Respond naturally in Telugu script (keep programming code and technical terms clear)."
    if lang == "te-latn":
        return "Respond naturally in Telugu written in Latin script (Tenglish), matching the user's style (keep code clean and runnable)."
    return "Respond clearly in English."


def is_code_request(text: str, selected_tool: str = "") -> bool:
    if selected_tool == "Code & Reasoning Helper":
        return True
    low = (text or "").lower()
    code_words = [
        "code", "program", "script", "function", "class", "algorithm",
        "api", "endpoint", "route", "html", "css", "javascript", "js",
        "typescript", "ts", "react", "python", "flask", "fastapi", "django",
        "java", "c++", "cpp", "sql", "query", "regex", "json", "yaml",
        "docker", "bash", "powershell", "bug", "fix error", "debug"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in code_words)


def is_calendar_festival_query(text: str, selected_tool: str = "") -> bool:
    if selected_tool == "Calendar & Festivals":
        return True
    low = (text or "").lower()
    cal_words = [
        "calendar", "calender", "festival", "festivals", "panduga", "pandugalu",
        "holiday", "holidays", "panchangam", "sankranti", "ugadi", "dasara",
        "dussehra", "diwali", "deepavali", "shivaratri", "vinayaka", "chavithi",
        "ram navami", "holi", "christmas", "eid"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in cal_words)


def is_fresh_topic_query(text: str, selected_tool: str = "") -> bool:
    """Detect news, articles, sports, scores, rankings, or current year updates."""
    if selected_tool == "Deep Web & Image Search":
        return True
    low = (text or "").lower()
    fresh_words = [
        "news", "article", "articles", "artics", "latest", "update", "updates",
        "headline", "headlines", "current affairs", "breaking", "today",
        "sport", "sports", "cricket", "football", "soccer", "tennis",
        "badminton", "hockey", "ipl", "world cup", "match", "score", "scores",
        "standings", "ranking", "rankings", "tournament", "championship",
        "delimitation", "election", "budget", "bill", "parliament", "policy"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in fresh_words)


def build_year_scoped_search_query(text: str, year: int | None = None) -> str:
    yr = year or extract_target_year(text)
    clean = re.sub(r"\bartics\b", "articles", (text or "").strip(), flags=re.IGNORECASE)
    if str(yr) not in clean:
        return f"{clean} {yr}".strip()
    return clean


def is_astrology_query(text: str, selected_tool: str = "") -> bool:
    if selected_tool == "Astrology":
        return True
    low = (text or "").lower()
    astro_words = [
        "astrology", "horoscope", "zodiac", "rashi", "rashulu", "jathakam",
        "kundli", "kundali", "nakshatra", "nakshatram", "panchangam", "planet",
        "planets", "saturn", "jupiter", "rahu", "ketu", "mesha", "vrishabha",
        "mithuna", "karkataka", "simha", "kanya", "tula", "vrischika",
        "dhanu", "makara", "kumbha", "meena", "aries", "taurus", "gemini",
        "cancer", "leo", "virgo", "libra", "scorpio", "sagittarius", "capricorn",
        "aquarius", "pisces"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in astro_words)


def format_response_html(text: str) -> str:
    """Format code blocks, inline **bold**, and <br> tags cleanly into HTML."""
    raw = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    parts = re.split(r"(```[a-zA-Z0-9_-]*\n[\s\S]*?```)", raw)
    out: list[str] = []

    for part in parts:
        if not part:
            continue
        m = re.match(r"^```([a-zA-Z0-9_-]*)\n([\s\S]*?)```$", part)
        if m:
            lang = m.group(1) or "code"
            code_body = m.group(2)
            escaped_code = (
                code_body.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            out.append(
                f'<div class="code-wrap"><div class="code-lang">{lang}</div>'
                f'<pre class="code-block"><code>{escaped_code}</code></pre></div>'
            )
        else:
            escaped = (
                part.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
            escaped = re.sub(r"`([^`\n]+)`", r'<code class="inline-code">\1</code>', escaped)
            escaped = escaped.replace("\n", "<br>")
            out.append(f"<span>{escaped}</span>")

    return "".join(out)


def extract_document_text(file_storage: Any, ext: str, max_chars: int = 18000) -> tuple[str, str]:
    raw: bytes = file_storage.read()
    if ext == ".txt":
        txt = raw.decode("utf-8", errors="replace").strip()
        return txt[:max_chars], "TXT File"

    if ext == ".csv":
        decoded = raw.decode("utf-8", errors="replace")
        rows = list(csv.reader(io.StringIO(decoded)))
        preview = "\n".join([", ".join(r) for r in rows[:120]])
        return preview[:max_chars], f"CSV ({len(rows)} rows)"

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
                self.results.append({"title": title_txt[:95], "url": href, "snippet": ""})
        elif self._in_snippet and tag in ("a", "div", "span"):
            self._in_snippet = False
            snip_txt = " ".join("".join(self._cur_snippet).split()).strip()
            if snip_txt and self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snip_txt[:240]

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)


def _search_google_news_rss(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Fetch fresh news/sports/article/festival headlines via Google News RSS."""
    items: list[dict[str, str]] = []
    try:
        rss_url = (
            "https://news.google.com/rss/search?"
            + urllib.parse.urlencode({"q": query, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})
        )
        r = requests.get(rss_url, headers={"User-Agent": BROWSER_UA}, timeout=6)
        if r.status_code == 200 and r.text:
            root = ET.fromstring(r.text)
            for item_el in root.findall(".//item")[:max_results]:
                title = (item_el.findtext("title") or "").strip()
                link = (item_el.findtext("link") or "").strip()
                pub_date = (item_el.findtext("pubDate") or "").strip()
                source_el = item_el.find("source")
                source_name = (source_el.text or "").strip() if source_el is not None else ""
                if title and link:
                    snippet_parts = [p for p in [source_name, pub_date] if p]
                    items.append({
                        "title": title[:110],
                        "url": link,
                        "snippet": " • ".join(snippet_parts) or "Latest update",
                    })
    except Exception:
        pass
    return items[:max_results]


def search_web(query: str, max_results: int = 5) -> list[dict[str, str]]:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    results: list[dict[str, str]] = []

    for rss_hit in _search_google_news_rss(query, max_results=max_results):
        results.append(rss_hit)
        if len(results) >= max_results:
            return results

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
                        "title": str(payload.get("Heading") or query)[:95],
                        "url": str(payload.get("AbstractURL") or "https://duckduckgo.com"),
                        "snippet": str(payload.get("AbstractText"))[:240],
                    })
                for topic in (payload.get("RelatedTopics") or [])[:max_results]:
                    if isinstance(topic, dict) and topic.get("Text"):
                        results.append({
                            "title": str(topic.get("Text"))[:75],
                            "url": str(topic.get("FirstURL") or "https://duckduckgo.com"),
                            "snippet": str(topic.get("Text"))[:220],
                        })
        except requests.RequestException:
            pass

    return results[:max_results]


def fetch_year_festivals_live(year: int) -> list[dict[str, str]]:
    """Dynamically fetch Indian & Telugu festivals and calendar holidays for any year."""
    if year in _YEAR_FESTIVAL_CACHE:
        return _YEAR_FESTIVAL_CACHE[year]

    hits = search_web(f"Indian Telugu festivals holidays calendar {year}", max_results=6)
    cleaned: list[dict[str, str]] = []
    for h in hits:
        title = (h.get("title") or "").strip()
        snippet = (h.get("snippet") or "").strip()
        url = (h.get("url") or "").strip()
        if title:
            cleaned.append({
                "title": title[:110],
                "snippet": snippet[:200],
                "url": url,
            })

    if len(_YEAR_FESTIVAL_CACHE) > 30:
        _YEAR_FESTIVAL_CACHE.clear()
    _YEAR_FESTIVAL_CACHE[year] = cleaned
    return cleaned


def _normalize_image_query(raw_query: str) -> str:
    fixed = re.sub(r"\bartics\b", "articles", raw_query, flags=re.IGNORECASE)
    fixed = re.sub(r"\bimaages\b", "images", fixed, flags=re.IGNORECASE)
    fixed = re.sub(r"\bsun\s+raise\b", "sunrise", fixed, flags=re.IGNORECASE)

    stripped = re.sub(
        r"\b(image|images|eimages|photo|photos|picture|pictures|wallpaper|wallpapers|pic|pics|show|me|please|find|search|for|more|another|next|different|new|some|with|in|of|kavali|ivvu|cheyyi|pettu)\b",
        " ",
        fixed,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s+", " ", stripped).strip()
    if not compact:
        return "nature scenery aesthetic"
    if compact.lower() == "good evening":
        return "good evening sunset sky"
    if compact.lower() == "afternoon":
        return "warm afternoon sunlight nature sky"
    return f"{compact} nature scenery"


def _is_usable_image_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    low = url.lower()
    if any(bad in low for bad in ["placeholder", "blank.gif", "1x1", "pixel", "sprite", "data:image", ".tif", ".tiff"]):
        return False
    return True


def fetch_image_bytes_server(url: str) -> bytes | None:
    """Verify image URL downloads actual image bytes (no Streamlit dependency)."""
    if not _is_usable_image_url(url):
        return None
    if url in _SERVER_IMG_CACHE:
        return _SERVER_IMG_CACHE[url]
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://www.bing.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=7) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "image" not in ctype and "octet-stream" not in ctype:
                return None
            data = resp.read()
            if data and len(data) > 500:
                if len(_SERVER_IMG_CACHE) > 200:
                    _SERVER_IMG_CACHE.clear()
                _SERVER_IMG_CACHE[url] = data
                return data
    except Exception:
        pass
    return None


def _score_and_pick_images(candidates: list[dict[str, str]], clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    """Prefer subject-matching images and penalize city/country street/landmark photos."""
    q_words = [
        w.lower() for w in re.findall(r"[a-z0-9]+", clean_q.lower())
        if len(w) > 1 and w.lower() not in {"nature", "scenery", "aesthetic", "warm", "sunlight"}
    ]
    scored: list[tuple[int, float, dict[str, str]]] = []
    seen_urls: set[str] = set()

    for item in candidates:
        u = (item.get("img_url") or "").strip()
        if not u or u in seen_urls or not _is_usable_image_url(u):
            continue
        seen_urls.add(u)
        title_clean = str(item.get("title") or "").strip()
        hay = f"{title_clean} {u}".lower()
        tokens = set(re.findall(r"[a-z0-9]+", hay))

        word_hits = sum(1 for w in q_words if w in hay)
        place_penalty = -3 if (tokens & _CITY_COUNTRY_NOISE) else 0
        final_score = word_hits + place_penalty

        cleaned_item = dict(item)
        if tokens & _CITY_COUNTRY_NOISE:
            subject_label = " ".join(q_words) if q_words else clean_q
            cleaned_item["title"] = f"{subject_label.title()} #{len(scored) + 1}"[:70]

        scored.append((final_score, random.random(), cleaned_item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

    picked: list[dict[str, str]] = []
    for _, _, item in scored:
        if fetch_image_bytes_server(item["img_url"]) is not None:
            picked.append(item)
            if len(picked) >= limit:
                break
    return picked


def _search_bing_server_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    raw_candidates: list[dict[str, str]] = []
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
            for idx, m_url in enumerate(murls[:12]):
                chosen = m_url if _is_usable_image_url(m_url) else (
                    turls[idx] if idx < len(turls) and _is_usable_image_url(turls[idx]) else ""
                )
                if chosen:
                    raw_candidates.append({
                        "source": "Bing Web",
                        "title": f"{clean_q.title()} #{len(raw_candidates) + 1}"[:70],
                        "img_url": chosen,
                        "page_url": chosen,
                    })
    except Exception:
        pass
    return _score_and_pick_images(raw_candidates, clean_q, limit=limit)


def _search_ddg_browser_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    raw_candidates: list[dict[str, str]] = []
    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": BROWSER_UA, "Referer": "https://duckduckgo.com/"})
        tok_res = sess.post("https://duckduckgo.com/", data={"q": clean_q}, timeout=7)
        m = re.search(r'vqd=["\']([^"\']+)["\']', tok_res.text)
        if not m:
            return []
        vqd = m.group(1)
        img_res = sess.get(
            "https://duckduckgo.com/i.js",
            params={"l": "in-en", "o": "json", "q": clean_q, "vqd": vqd, "f": ",,,", "p": "1"},
            timeout=7,
        )
        if img_res.status_code == 200:
            results = (img_res.json() or {}).get("results") or []
            for r_item in results[:12]:
                if not isinstance(r_item, dict):
                    continue
                candidate = str(r_item.get("image") or r_item.get("thumbnail") or "").strip()
                if _is_usable_image_url(candidate):
                    raw_candidates.append({
                        "source": "DuckDuckGo Web",
                        "title": str(r_item.get("title") or f"{clean_q.title()} #{len(raw_candidates) + 1}")[:70],
                        "img_url": candidate,
                        "page_url": str(r_item.get("url") or candidate),
                    })
    except Exception:
        pass
    return _score_and_pick_images(raw_candidates, clean_q, limit=limit)


def _search_openverse_browser_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    raw_candidates: list[dict[str, str]] = []
    page_num = random.randint(1, 3)
    try:
        ov = requests.get(
            "https://api.openverse.org/v1/images/",
            params={
                "q": clean_q,
                "page": str(page_num),
                "page_size": "15",
                "mature": "false",
            },
            headers={"User-Agent": "QueryMindAI/1.0"},
            timeout=7,
        )
        if ov.status_code == 200:
            results = (ov.json() or {}).get("results") or []
            for o_item in results:
                if not isinstance(o_item, dict):
                    continue
                img_u = str(o_item.get("url") or o_item.get("thumbnail") or "").strip()
                title_s = str(o_item.get("title") or "").strip()
                if _is_usable_image_url(img_u):
                    raw_candidates.append({
                        "source": "Openverse Web",
                        "title": (title_s or f"{clean_q.title()} #{len(raw_candidates) + 1}")[:70],
                        "img_url": img_u,
                        "page_url": str(o_item.get("foreign_landing_url") or img_u),
                    })
    except Exception:
        pass
    return _score_and_pick_images(raw_candidates, clean_q, limit=limit)


def _search_unsplash_images(clean_q: str, limit: int = 3) -> list[dict[str, str]]:
    access_key = get_unsplash_access_key()
    if not access_key:
        return []
    items: list[dict[str, str]] = []
    page_num = random.randint(1, 2)
    try:
        resp = requests.get(
            "https://api.unsplash.com/search/photos",
            params={
                "query": clean_q,
                "page": str(page_num),
                "per_page": str(max(limit, 6)),
                "content_filter": "high",
            },
            headers={
                "Authorization": f"Client-ID {access_key}",
                "Accept-Version": "v1",
                "User-Agent": "QueryMindAI/1.0",
            },
            timeout=7,
        )
        if resp.status_code == 200:
            photos = (resp.json() or {}).get("results") or []
            for idx, p in enumerate(photos):
                if not isinstance(p, dict):
                    continue
                urls = p.get("urls") or {}
                img_u = str(urls.get("regular") or urls.get("small") or urls.get("full") or "").strip()
                if _is_usable_image_url(img_u):
                    title_s = str(p.get("alt_description") or p.get("description") or f"{clean_q.title()} #{idx + 1}").strip()
                    links = p.get("links") or {}
                    items.append({
                        "source": "Unsplash Web",
                        "title": title_s[:70],
                        "img_url": img_u,
                        "page_url": str(links.get("html") or img_u),
                    })
                    if len(items) >= limit:
                        break
    except Exception:
        pass
    return items[:limit]


def search_sources_images(query: str, limit: int = 3) -> list[dict[str, str]]:
    cap = min(max(1, limit), 3)
    term = _normalize_image_query(query)
    items: list[dict[str, str]] = []
    existing_urls: set[str] = set()

    for fetcher in (_search_ddg_browser_images, _search_openverse_browser_images, _search_bing_server_images, _search_unsplash_images):
        if len(items) >= cap:
            break
        for it in fetcher(term, limit=cap - len(items)):
            u = it.get("img_url", "")
            if u and u not in existing_urls:
                existing_urls.add(u)
                items.append(it)
                if len(items) >= cap:
                    break

    return items[:cap]


def should_auto_detect_image(question: str, selected_tool: str = "") -> bool:
    if selected_tool == "Find & Show Images":
        return True
    if selected_tool in ("Disease Prediction", "Code & Reasoning Helper", "Astrology", "Calendar & Festivals"):
        return False
    if (
        is_code_request(question, selected_tool)
        or is_astrology_query(question, selected_tool)
        or is_calendar_festival_query(question, selected_tool)
        or is_fresh_topic_query(question, selected_tool)
    ):
        return False

    raw = (question or "").strip()
    if not raw:
        return False
    low = raw.lower()
    explicit_img_words = [
        "image", "images", "eimages", "imaages", "photo", "photos", "picture",
        "pictures", "wallpaper", "wallpapers", "pic", "pics", "show pic"
    ]
    if any(re.search(rf"\b{re.escape(w)}\b", low) for w in explicit_img_words):
        return True
    non_img_hints = [
        "?", "what", "why", "how", "when", "where", "who", "explain", "define",
        "fever", "cough", "pain", "symptom", "disease", "headache", "infection",
        "translate", "summarize", "summary", "write", "create", "build",
        "date", "time", "today", "tomorrow", "now"
    ]
    if any(h in low for h in non_img_hints):
        return False
    words = [w for w in re.split(r"\s+", raw) if w]
    return 1 <= len(words) <= 4 and all(re.match(r"^[A-Za-z0-9._-]+$", w) for w in words)


def call_groq(system_msg: str, user_msg: str) -> tuple[str, str]:
    groq_key = get_groq_api_key()
    if not groq_key:
        return "⚠️ `GROQ_API_KEY` set చేయలేదు. మీ local `.env` file లో `GROQ_API_KEY=gsk_...` add చేయండి.", ""

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }

    candidates = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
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
            if r.status_code not in (400, 404, 422):
                return f"Groq API Error {last_err}", ""
        except requests.RequestException as e:
            last_err = f"({model_name}): {e}"

    return f"Groq Request Failed {last_err}", ""


def analyze_uploaded_image_with_groq(img_bytes: bytes, ext: str, user_prompt: str) -> tuple[str, str]:
    groq_key = get_groq_api_key()
    if not groq_key:
        return "⚠️ `GROQ_API_KEY` set చేయలేదు.", ""

    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    data_url = f"data:{mime};base64,{b64_img}"

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }
    vision_models = [
        "qwen/qwen3.8-27b",
        "openai/gpt-oss-120b",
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
                            "content": f"You are QueryMind AI. Analyze the uploaded image clearly. {build_language_instruction(user_prompt)}",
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
        f"You are QueryMind AI. {build_language_instruction(user_prompt)}",
        f"Uploaded image ({ext}) with instruction: {user_prompt}",
    )


@app.route("/api/images", methods=["GET"])
def api_images():
    q = (request.args.get("q") or "").strip()
    limit = int(request.args.get("limit") or 3)
    if not q:
        return jsonify({"error": "Missing query parameter 'q'"}), 400
    imgs = search_sources_images(q, limit=limit)
    urls = [x["img_url"] for x in imgs if x.get("img_url")]
    return jsonify({"query": _normalize_image_query(q), "images": imgs, "urls": urls})


@app.route("/api/image", methods=["POST"])
def api_image_post():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("query") or payload.get("prompt") or "").strip()
    limit = int(payload.get("limit") or 3)
    if not q:
        return jsonify({"error": "Missing 'query'"}), 400
    imgs = search_sources_images(q, limit=limit)
    urls = [x["img_url"] for x in imgs if x.get("img_url")]
    return jsonify({"query": _normalize_image_query(q), "images": imgs, "urls": urls})


@app.route("/api/festivals", methods=["GET"])
def api_festivals():
    yr = extract_target_year(request.args.get("year") or "")
    festivals = fetch_year_festivals_live(yr)
    return jsonify({"year": yr, "festivals": festivals})


@app.route("/api/chat", methods=["POST"])
def api_chat():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("prompt") or "").strip()
    if not q:
        return jsonify({"error": "Missing 'prompt'"}), 400
    target_yr = extract_target_year(q)
    sys_msg = (
        f"You are QueryMind AI. Current IST date & time: {get_current_ist_str()} "
        f"(Current Year: {get_current_year()}, Target Year: {target_yr}). "
        f"{build_language_instruction(q)} Never ask the user to paste search results or URLs."
    )
    effective_q = q
    if is_calendar_festival_query(q):
        f_hits = fetch_year_festivals_live(target_yr)
        if f_hits:
            ctx = "\n".join([f"- {h['title']}: {h['snippet']} ({h['url']})" for h in f_hits])
            effective_q = f"{q}\n\n{target_yr} Calendar & Festivals search results:\n{ctx}"
        sys_msg += f" Provide clear {target_yr} festival and calendar details in bullet points."
    elif is_fresh_topic_query(q):
        hits = search_web(build_year_scoped_search_query(q, target_yr), max_results=5)
        if hits:
            ctx = "\n".join([f"- {h['title']}: {h['snippet']} ({h['url']})" for h in hits])
            effective_q = f"{q}\n\nLatest {target_yr} live search results:\n{ctx}"
        else:
            effective_q = f"{q} (Answer directly with the latest {target_yr} updates without asking for links.)"
        sys_msg += f" Summarize the {target_yr} updates directly in clean bullet points."
    ans, model_used = call_groq(sys_msg, effective_q)
    return jsonify({"answer": ans, "model": model_used})


UI_TPL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>QueryMind AI</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #ffffff;
    color: #0f172a;
    min-height: 100vh;
    display: flex;
    overflow-x: hidden;
  }

  .sidebar {
    width: 265px;
    min-width: 265px;
    background: #f8fafc;
    border-right: 1px solid #e2e8f0;
    padding: 18px 14px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    min-height: 100vh;
    transition: transform 0.28s ease, width 0.28s ease, min-width 0.28s ease, padding 0.28s ease;
    z-index: 1001;
  }
  .sidebar.collapsed {
    width: 0;
    min-width: 0;
    padding: 0;
    overflow: hidden;
    border-right: none;
  }
  .sidebar-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.45);
    z-index: 1000;
  }
  .sidebar-backdrop.open { display: block; }

  .brand-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 14px;
    padding-left: 6px;
  }
  .brand { font-size: 20px; font-weight: 700; color: #0f172a; }
  .close-sb-btn {
    border: none;
    background: transparent;
    color: #64748b;
    font-size: 18px;
    cursor: pointer;
    padding: 4px 8px;
    border-radius: 8px;
  }
  .close-sb-btn:hover { background: #e2e8f0; color: #0f172a; }

  .new-chat-btn {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 9px 12px;
    border-radius: 999px;
    color: #1e293b;
    font-weight: 600;
    font-size: 14px;
    text-decoration: none;
    margin-bottom: 14px;
  }
  .new-chat-btn:hover { background: #eef2f6; }
  .recent-label {
    font-size: 12px;
    font-weight: 600;
    color: #64748b;
    padding: 4px 10px 8px 10px;
  }
  .recent-row {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-bottom: 6px;
  }
  .recent-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 12px;
    border-radius: 999px;
    font-size: 13px;
    color: #1e293b;
    cursor: pointer;
    border: none;
    flex: 1;
    min-width: 0;
    text-align: left;
    background: transparent;
  }
  .recent-item span:first-child {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .recent-item.active { background: #e8eefc; font-weight: 600; }
  .recent-item:hover { background: #eef2f6; }
  .del-chat-btn {
    width: 26px;
    height: 26px;
    border: none;
    border-radius: 50%;
    background: transparent;
    color: #64748b;
    font-size: 15px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .del-chat-btn:hover { background: #fee2e2; color: #dc2626; }
  .export-btn {
    margin-top: 14px;
    width: 100%;
    padding: 9px 12px;
    border-radius: 10px;
    border: 1px solid #e2e8f0;
    background: #ffffff;
    color: #0f172a;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
  }
  .export-btn:hover { background: #f1f5f9; }
  .profile-card {
    margin-top: 14px;
    padding: 10px;
    border-radius: 14px;
    background: #ffffff;
    border: 1px solid #e2e8f0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .profile-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .avatar-circle {
    width: 34px;
    height: 34px;
    border-radius: 50%;
    background: linear-gradient(135deg, #2563eb, #4f46e5);
    color: #ffffff;
    font-size: 13px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .profile-name { font-size: 13px; font-weight: 600; color: #0f172a; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .profile-sub { font-size: 11px; color: #64748b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  .main {
    flex: 1;
    max-width: 920px;
    min-width: 0;
    margin: 0 auto;
    padding: 24px 28px 60px 28px;
  }
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
    flex-wrap: wrap;
  }
  .sb-toggle-btn {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 7px 13px;
    border-radius: 10px;
    border: 1px solid #cbd5e1;
    background: #f8fafc;
    color: #0f172a;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .sb-toggle-btn:hover { background: #e2e8f0; }

  .hero-box {
    background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
    padding: 24px 32px;
    border-radius: 24px;
    color: #ffffff;
    border: 1.5px solid #3b82f6;
    box-shadow: 0 8px 24px rgba(15, 23, 42, 0.22);
    margin-bottom: 24px;
  }
  .hero-title {
    font-size: 30px;
    font-weight: 700;
    background: linear-gradient(90deg, #38bdf8, #818cf8);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    margin-bottom: 6px;
  }
  .hero-sub { color: #94a3b8; font-size: 14px; }
  .divider { height: 1px; background: #e2e8f0; margin: 18px 0 24px 0; }

  .chat-thread {
    border: 1px solid #e2e8f0;
    border-radius: 16px;
    background: #f8fafc;
    padding: 16px;
    margin-bottom: 18px;
  }
  .user-bubble {
    background: #e8eefc;
    color: #0f172a;
    border-radius: 12px;
    padding: 10px 14px;
    font-size: 14px;
    font-weight: 600;
    margin-bottom: 12px;
  }
  .bot-bubble {
    display: flex;
    align-items: flex-start;
    gap: 12px;
    font-size: 14px;
    line-height: 1.6;
    color: #1e293b;
  }
  .bot-badge {
    width: 30px;
    height: 30px;
    border-radius: 10px;
    background: #fce7f3;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 16px;
    flex-shrink: 0;
  }
  .bot-content {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .inline-code {
    background: #e2e8f0;
    color: #0f172a;
    padding: 1px 5px;
    border-radius: 5px;
    font-family: Consolas, Monaco, monospace;
    font-size: 12.5px;
  }
  .code-wrap {
    margin: 10px 0;
    border-radius: 12px;
    overflow: hidden;
    border: 1px solid #334155;
    background: #0f172a;
  }
  .code-lang {
    background: #1e293b;
    color: #93c5fd;
    font-size: 11px;
    font-weight: 600;
    padding: 5px 12px;
    text-transform: uppercase;
  }
  .code-block {
    padding: 12px;
    overflow-x: auto;
    color: #e2e8f0;
    font-family: Consolas, Monaco, monospace;
    font-size: 12.5px;
    line-height: 1.5;
  }

  .plus-menu-card {
    display: none;
    border: 1px solid #cbd5e1;
    border-radius: 16px;
    background: #ffffff;
    padding: 16px 18px;
    margin-bottom: 14px;
    box-shadow: 0 4px 16px rgba(15, 23, 42, 0.06);
  }
  .plus-menu-card.open {
    display: grid;
    grid-template-columns: 1.15fr 0.85fr;
    gap: 20px;
  }
  .plus-sec-title {
    font-size: 13px;
    font-weight: 700;
    color: #0f172a;
    margin-bottom: 6px;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .plus-sec-sub { font-size: 12px; color: #64748b; margin-bottom: 10px; }
  .upload-drop {
    border: 1px dashed #cbd5e1;
    border-radius: 12px;
    background: #f8fafc;
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .upload-btn-label {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    width: fit-content;
    padding: 7px 14px;
    border-radius: 9px;
    border: 1px solid #cbd5e1;
    background: #ffffff;
    color: #0f172a;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .upload-btn-label:hover { background: #f1f5f9; }
  .tool-radio-list { display: flex; flex-direction: column; gap: 8px; }
  .tool-radio-item {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 13px;
    color: #1e293b;
    cursor: pointer;
  }
  .tool-radio-item input[type="radio"] {
    accent-color: #e11d48;
    width: 15px;
    height: 15px;
    cursor: pointer;
  }

  .img-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 14px;
    margin-top: 14px;
    width: 100%;
  }
  .img-card {
    border: 1px solid #e2e8f0;
    border-radius: 12px;
    padding: 8px;
    background: #ffffff;
    min-width: 0;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .img-card img {
    width: 100%;
    height: 155px;
    object-fit: cover;
    border-radius: 8px;
    display: block;
  }
  .img-cap {
    font-size: 11px;
    color: #475569;
    margin-top: 6px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .img-actions { display: flex; gap: 8px; margin-top: 8px; }
  .img-btn {
    flex: 1;
    padding: 6px 8px;
    border-radius: 8px;
    border: 1px solid #cbd5e1;
    background: #f8fafc;
    color: #0f172a;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    text-decoration: none;
    text-align: center;
  }
  .img-btn:hover { background: #e2e8f0; }

  .modal-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.72);
    z-index: 1200;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }
  .modal-backdrop.open { display: flex; }
  .modal-box {
    background: #ffffff;
    border-radius: 16px;
    max-width: 720px;
    width: 100%;
    padding: 16px;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
  }
  .modal-box img {
    width: 100%;
    max-height: 70vh;
    object-fit: contain;
    border-radius: 10px;
    background: #0f172a;
  }
  .modal-footer {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-top: 12px;
    gap: 10px;
  }

  /* Dynamic Calendar & Festivals Panel */
  .cal-panel {
    display: none;
    border: 1px solid #cbd5e1;
    border-radius: 16px;
    background: #ffffff;
    padding: 16px 18px;
    margin-bottom: 16px;
    box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08);
  }
  .cal-panel.open { display: block; }
  .cal-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
    flex-wrap: wrap;
  }
  .cal-controls { display: flex; align-items: center; gap: 8px; }
  .cal-select {
    padding: 6px 10px;
    border-radius: 8px;
    border: 1px solid #cbd5e1;
    background: #f8fafc;
    font-size: 13px;
    font-weight: 600;
    color: #0f172a;
  }
  .cal-grid {
    display: grid;
    grid-template-columns: repeat(7, minmax(0, 1fr));
    gap: 6px;
    text-align: center;
  }
  .cal-dow {
    font-size: 11px;
    font-weight: 700;
    color: #64748b;
    padding: 4px 0;
  }
  .cal-day {
    padding: 8px 4px;
    border-radius: 10px;
    border: 1px solid #e2e8f0;
    background: #f8fafc;
    font-size: 12px;
    font-weight: 600;
    color: #1e293b;
    cursor: pointer;
  }
  .cal-day:hover { background: #e8eefc; border-color: #3b82f6; }
  .cal-day.today { background: #2563eb; color: #ffffff; border-color: #1d4ed8; }
  .cal-day.empty { border: none; background: transparent; cursor: default; }
  .fest-live-box {
    margin-top: 12px;
    padding-top: 12px;
    border-top: 1px solid #e2e8f0;
    font-size: 12px;
    color: #334155;
  }
  .fest-chip-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
  .fest-chip {
    padding: 6px 11px;
    border-radius: 999px;
    border: 1px solid #bfdbfe;
    background: #eff6ff;
    color: #1d4ed8;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .fest-chip:hover { background: #dbeafe; }

  .composer-form {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-top: 12px;
  }
  .plus-btn {
    width: 40px;
    height: 40px;
    border-radius: 50%;
    border: 1px solid #cbd5e1;
    background: #f8fafc;
    color: #1e293b;
    font-size: 20px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .plus-btn:hover { background: #e2e8f0; }
  .pill-input {
    flex: 1;
    min-width: 0;
    height: 44px;
    padding: 0 18px;
    border-radius: 30px;
    border: 1px solid #cbd5e1;
    background: #f8fafc;
    font-size: 14px;
    color: #0f172a;
    outline: none;
  }
  .pill-input:focus { background: #ffffff; border-color: #3b82f6; }
  .mic-btn {
    width: 38px;
    height: 38px;
    border: none;
    outline: none;
    box-shadow: none;
    background: transparent;
    color: #475569;
    font-size: 18px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .mic-btn:hover { color: #1a73e8; }
  .send-btn {
    width: 40px;
    height: 40px;
    border-radius: 50%;
    border: none;
    background: linear-gradient(135deg, #1a73e8, #4285f4);
    color: #ffffff;
    font-size: 15px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  @media (max-width: 768px) {
    .sidebar {
      position: fixed;
      top: 0;
      left: 0;
      width: 270px;
      min-width: 270px;
      height: 100vh;
      min-height: 100vh;
      transform: translateX(-100%);
      box-shadow: 8px 0 28px rgba(15, 23, 42, 0.22);
    }
    .sidebar.open { transform: translateX(0); }
    .main {
      width: 100%;
      max-width: 100%;
      padding: 16px 12px 36px 12px;
    }
    .hero-box {
      padding: 16px 18px;
      border-radius: 18px;
      margin-bottom: 14px;
    }
    .hero-title { font-size: 22px; }
    .hero-sub { font-size: 12px; line-height: 1.4; }
    .plus-menu-card.open { grid-template-columns: 1fr; gap: 14px; }
    .img-grid { grid-template-columns: 1fr; }
    .pill-input { padding: 0 12px; font-size: 13px; }
  }
</style>
</head>
<body>
  <div id="sidebarBackdrop" class="sidebar-backdrop" onclick="toggleSidebar(false)"></div>

  <aside id="leftSidebar" class="sidebar">
    <div>
      <div class="brand-row">
        <div class="brand">✦ QueryMind AI</div>
        <button type="button" class="close-sb-btn" onclick="toggleSidebar(false)" title="Close sidebar">✕</button>
      </div>
      <a class="new-chat-btn" href="/new">📝 New chat</a>
      <div class="recent-label">Recent</div>
      {% for chat in session.get("recent_chats", []) %}
      <div class="recent-row">
        <button type="button" class="recent-item {% if loop.first %}active{% endif %}" onclick="fillPrompt('{{ chat.prompt or chat.title }}')">
          <span>{{ chat.title }}</span><span>&gt;</span>
        </button>
        <form method="POST" action="/delete_chat/{{ chat.id }}" style="margin:0;">
          <button type="submit" class="del-chat-btn" title="Delete chat">×</button>
        </form>
      </div>
      {% endfor %}
      <button type="button" class="export-btn" onclick="exportChat()">⬇️ Export Chat (.md)</button>
    </div>

    <div class="profile-card">
      <div class="profile-left">
        <div class="avatar-circle">SK</div>
        <div style="min-width:0;">
          <div class="profile-name">siva krishna</div>
          <div class="profile-sub">sivakrishna1500@gmail.c...</div>
        </div>
      </div>
      <span style="color:#64748b;font-size:15px;">⚙️</span>
    </div>
  </aside>

  <main class="main">
    <div class="topbar">
      <button type="button" class="sb-toggle-btn" onclick="toggleSidebar()" title="Open/Close Sidebar">☰ Sidebar</button>
      <button type="button" class="sb-toggle-btn" onclick="toggleCalendarPanel()" title="Any-Year Calendar & Live Festivals">📅 Calendar &amp; Festivals</button>
    </div>

    <div id="calendarPanel" class="cal-panel">
      <div class="cal-header">
        <strong id="calHeading" style="font-size:14px;color:#0f172a;">Dynamic Calendar &amp; Festivals</strong>
        <div class="cal-controls">
          <select id="calMonth" class="cal-select" onchange="renderDynamicCalendar()">
            <option value="0">January</option><option value="1">February</option>
            <option value="2">March</option><option value="3">April</option>
            <option value="4">May</option><option value="5">June</option>
            <option value="6">July</option><option value="7">August</option>
            <option value="8">September</option><option value="9">October</option>
            <option value="10">November</option><option value="11">December</option>
          </select>
          <input id="calYear" class="cal-select" type="number" min="2020" max="2099" value="{{ active_year }}" style="width:86px;" onchange="renderDynamicCalendar(); loadYearFestivalsLive();">
          <button type="button" class="sb-toggle-btn" onclick="loadYearFestivalsLive()">🔄 Fetch Year</button>
        </div>
      </div>

      <div class="cal-grid" id="calGrid"></div>

      <div class="fest-live-box">
        <div id="festLiveSummary">Select any date or ask for festivals of any year.</div>
        <div class="fest-chip-row">
          <button type="button" class="fest-chip" onclick="askYearFestivals('festivals')">🎉 Current Year Festivals</button>
          <button type="button" class="fest-chip" onclick="askNextYearFestivals()">📆 Next Year Festivals</button>
          <button type="button" class="fest-chip" onclick="askFestivalPrompt('Ugadi festival')">🌸 Ugadi</button>
          <button type="button" class="fest-chip" onclick="askFestivalPrompt('Makar Sankranti festival')">🌾 Sankranti</button>
          <button type="button" class="fest-chip" onclick="askFestivalPrompt('Diwali festival')">🪔 Diwali</button>
        </div>
      </div>
    </div>

    <div class="hero-box">
      <div class="hero-title">🧠 QueryMind AI</div>
      <div class="hero-sub">Code generator • Live year news, articles &amp; sports • Any-year calendar &amp; festivals • Subject images</div>
    </div>

    <div class="divider"></div>

    <div class="chat-thread" id="chatThread">
      {% if user_prompt %}
      <div class="user-bubble">👤 {{ user_prompt }}</div>
      {% endif %}
      <div class="bot-bubble">
        <div class="bot-badge">🧠</div>
        <div class="bot-content" id="answerBox">{{ (answer_html or "Hi! This is <b>QueryMind AI</b>. Ask for code, latest news/articles/sports, any-year festivals/calendar, or any question.") | safe }}</div>
      </div>

      {% if web_images %}
      <div class="img-grid">
        {% for item in web_images %}
        <div class="img-card">
          <img src="{{ item.img_url }}" alt="{{ item.title }}" onerror="this.closest('.img-card').style.display='none'">
          <div class="img-cap">{{ item.source }} • {{ item.title }}</div>
          <div class="img-actions">
            <button type="button" class="img-btn" onclick="openPreview('{{ item.img_url }}', '{{ item.title }}')">🔍 Preview</button>
            <a class="img-btn" href="{{ item.img_url }}" download="querymind_image_{{ loop.index }}.jpg" target="_blank" rel="noopener">⬇️ Save</a>
          </div>
        </div>
        {% endfor %}
      </div>
      {% endif %}
    </div>

    <form method="POST" action="/" enctype="multipart/form-data">
      <div id="plusMenuCard" class="plus-menu-card">
        <div>
          <div class="plus-sec-title">📎 Upload Image or File</div>
          <div class="plus-sec-sub">PNG, JPG, WEBP, PDF, CSV, or TXT</div>
          <div class="upload-drop">
            <label for="docFileInput" class="upload-btn-label">⬆️ Upload</label>
            <span id="fileNameLabel" style="font-size:11px;color:#64748b;">15MB per file • PNG, JPG, WEBP, PDF, CSV, TXT</span>
            <input id="docFileInput" type="file" name="doc_file" accept=".pdf,.docx,.pptx,.csv,.txt,.png,.jpg,.jpeg,.webp" style="display:none;" onchange="updateFileLabel(this)">
          </div>
        </div>
        <div>
          <div class="plus-sec-title">🛠️ Choose QueryMind AI Tool</div>
          <div class="tool-radio-list">
            {% set tools = ["Auto (Smart AI)", "Calendar & Festivals", "Astrology", "Disease Prediction", "Deep Web & Image Search", "Find & Show Images", "Code & Reasoning Helper"] %}
            {% for t in tools %}
            <label class="tool-radio-item">
              <input type="radio" name="selected_tool" value="{{ t }}" {% if selected_tool == t %}checked{% endif %}>
              <span>{{ t }}</span>
            </label>
            {% endfor %}
          </div>
        </div>
      </div>

      <div class="composer-form">
        <button type="button" class="plus-btn" onclick="togglePlusMenu()" title="Upload Image/PDF/CSV or choose QueryMind AI Tools">+</button>
        <input
          id="promptInput"
          class="pill-input"
          type="text"
          name="prompt"
          placeholder="Ask for code, news/articles/sports, any-year festivals/calendar, or any question..."
          autocomplete="off"
        >
        <button type="button" class="mic-btn" onclick="startVoiceInput()" title="Voice input">🎙️</button>
        <button type="submit" class="send-btn" title="Send">➤</button>
      </div>
    </form>
  </main>

  <div id="previewModal" class="modal-backdrop" onclick="closePreview(event)">
    <div class="modal-box" onclick="event.stopPropagation()">
      <img id="modalImg" src="" alt="Preview">
      <div class="modal-footer">
        <span id="modalTitle" style="font-size:13px;font-weight:600;color:#0f172a;"></span>
        <div style="display:flex;gap:8px;">
          <a id="modalSave" class="img-btn" href="" download="querymind_preview.jpg" target="_blank" rel="noopener">⬇️ Save</a>
          <button type="button" class="img-btn" onclick="document.getElementById('previewModal').classList.remove('open')">✕ Close</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    const MONTH_NAMES = ["January","February","March","April","May","June","July","August","September","October","November","December"];

    function isMobileView() { return window.innerWidth <= 768; }
    function toggleSidebar(forceState) {
      const sb = document.getElementById("leftSidebar");
      const bd = document.getElementById("sidebarBackdrop");
      if (!sb) return;
      if (isMobileView()) {
        const shouldOpen = typeof forceState === "boolean" ? forceState : !sb.classList.contains("open");
        sb.classList.toggle("open", shouldOpen);
        if (bd) bd.classList.toggle("open", shouldOpen);
      } else {
        const shouldCollapse = typeof forceState === "boolean" ? !forceState : !sb.classList.contains("collapsed");
        sb.classList.toggle("collapsed", shouldCollapse);
      }
    }
    function toggleCalendarPanel() {
      const panel = document.getElementById("calendarPanel");
      if (!panel) return;
      panel.classList.toggle("open");
      if (panel.classList.contains("open")) {
        const now = new Date();
        const mSel = document.getElementById("calMonth");
        const yInp = document.getElementById("calYear");
        if (mSel && !mSel.dataset.init) { mSel.value = String(now.getMonth()); mSel.dataset.init = "1"; }
        if (yInp && !yInp.dataset.init) { yInp.value = String(now.getFullYear()); yInp.dataset.init = "1"; }
        renderDynamicCalendar();
        loadYearFestivalsLive();
      }
    }
    function renderDynamicCalendar() {
      const mSel = document.getElementById("calMonth");
      const yInp = document.getElementById("calYear");
      const grid = document.getElementById("calGrid");
      const heading = document.getElementById("calHeading");
      if (!mSel || !yInp || !grid) return;

      const mIdx = parseInt(mSel.value || "0", 10);
      const yr = parseInt(yInp.value || String(new Date().getFullYear()), 10);
      if (heading) heading.innerText = `${MONTH_NAMES[mIdx]} ${yr} — Calendar & Festivals`;

      const firstDay = new Date(yr, mIdx, 1).getDay();
      const totalDays = new Date(yr, mIdx + 1, 0).getDate();
      const today = new Date();

      let htmlCells = ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"].map(d => `<div class="cal-dow">${d}</div>`).join("");
      for (let i = 0; i < firstDay; i++) {
        htmlCells += `<div class="cal-day empty"></div>`;
      }
      for (let day = 1; day <= totalDays; day++) {
        const isToday = day === today.getDate() && mIdx === today.getMonth() && yr === today.getFullYear();
        const dateLabel = `${MONTH_NAMES[mIdx]} ${day}, ${yr}`;
        htmlCells += `<button type="button" class="cal-day ${isToday ? "today" : ""}" onclick="fillPrompt('Festivals and holidays on ${dateLabel}')">${day}</button>`;
      }
      grid.innerHTML = htmlCells;
    }
    async function loadYearFestivalsLive() {
      const yInp = document.getElementById("calYear");
      const box = document.getElementById("festLiveSummary");
      if (!yInp || !box) return;
      const yr = parseInt(yInp.value || String(new Date().getFullYear()), 10);
      box.innerText = `Fetching ${yr} festivals & calendar updates...`;
      try {
        const res = await fetch(`/api/festivals?year=${yr}`);
        const data = await res.json();
        const items = data.festivals || [];
        if (!items.length) {
          box.innerText = `Tap any festival button below to get ${yr} festival dates & details.`;
          return;
        }
        box.innerHTML = `<strong>${yr} Highlights:</strong> ` + items.slice(0, 3).map(it => it.title).join(" • ");
      } catch (e) {
        box.innerText = `Tap any button below to fetch ${yr} festival details.`;
      }
    }
    function askYearFestivals(base) {
      const yInp = document.getElementById("calYear");
      const yr = yInp ? yInp.value : String(new Date().getFullYear());
      fillPrompt(`${base} ${yr}`);
    }
    function askNextYearFestivals() {
      const yInp = document.getElementById("calYear");
      const baseYr = yInp ? parseInt(yInp.value, 10) : new Date().getFullYear();
      fillPrompt(`festivals calendar ${baseYr + 1}`);
    }
    function askFestivalPrompt(festName) {
      const yInp = document.getElementById("calYear");
      const yr = yInp ? yInp.value : String(new Date().getFullYear());
      fillPrompt(`${festName} ${yr} date and significance`);
    }
    function fillPrompt(txt) {
      const el = document.getElementById("promptInput");
      if (el) { el.value = txt; el.focus(); }
      if (isMobileView()) toggleSidebar(false);
    }
    function togglePlusMenu() {
      const p = document.getElementById("plusMenuCard");
      if (p) p.classList.toggle("open");
    }
    function updateFileLabel(input) {
      const lbl = document.getElementById("fileNameLabel");
      if (lbl && input.files && input.files.length > 0) {
        lbl.innerText = "Attached: " + input.files[0].name;
      }
    }
    function openPreview(url, title) {
      const modal = document.getElementById("previewModal");
      const img = document.getElementById("modalImg");
      const cap = document.getElementById("modalTitle");
      const save = document.getElementById("modalSave");
      if (img) img.src = url;
      if (cap) cap.innerText = title || "Image Preview";
      if (save) save.href = url;
      if (modal) modal.classList.add("open");
    }
    function closePreview(e) {
      if (e.target.id === "previewModal") {
        e.currentTarget.classList.remove("open");
      }
    }
    function startVoiceInput() {
      const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SR) { alert("Speech recognition is not supported in this browser."); return; }
      const rec = new SR();
      rec.lang = "te-IN";
      rec.onresult = (e) => {
        const transcript = e.results[0][0].transcript || "";
        fillPrompt(transcript);
      };
      rec.start();
    }
    function exportChat() {
      const box = document.getElementById("answerBox");
      const content = "# QueryMind AI Chat\\n\\n" + (box ? box.innerText : "");
      const blob = new Blob([content], { type: "text/markdown" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "querymind_chat.md";
      a.click();
    }
  </script>
</body>
</html>"""


@app.route("/", methods=["GET", "POST"])
def home():
    user_prompt = ""
    answer = ""
    web_images: list[dict[str, str]] = []
    selected_tool = session.get("selected_tool") or "Auto (Smart AI)"
    active_year = get_current_year()

    if "recent_chats" not in session or not isinstance(session["recent_chats"], list):
        session["recent_chats"] = [
            {"id": "default", "title": "New Chat", "prompt": ""}
        ]

    if request.method == "POST":
        q = (request.form.get("prompt") or "").strip()
        chosen_tool = (request.form.get("selected_tool") or "").strip()
        if chosen_tool:
            selected_tool = chosen_tool
            session["selected_tool"] = selected_tool
            session.modified = True

        uploaded = request.files.get("doc_file")
        user_prompt = q or (uploaded.filename if uploaded and uploaded.filename else "")

        if q and not any(c.get("title") == q[:28] for c in session["recent_chats"]):
            session["recent_chats"].insert(0, {
                "id": str(uuid.uuid4())[:8],
                "title": q[:28],
                "prompt": q,
            })
            session["recent_chats"] = session["recent_chats"][:8]
            session.modified = True

        if uploaded and uploaded.filename:
            ext = os.path.splitext(uploaded.filename)[1].lower()
            raw_bytes = uploaded.read()
            if ext in {".png", ".jpg", ".jpeg", ".webp"}:
                ans, model_used = analyze_uploaded_image_with_groq(
                    raw_bytes, ext, q or "Describe this image in detail."
                )
                answer = f"{ans}\n\n[Model: {model_used}]" if model_used else ans
            else:
                uploaded.seek(0)
                doc_text, meta = extract_document_text(uploaded, ext)
                if doc_text:
                    sys_doc = (
                        f"You are QueryMind AI. Summarize and answer questions based on the document. "
                        f"{build_language_instruction(q or doc_text)}"
                    )
                    ans, model_used = call_groq(
                        sys_doc,
                        f"File ({uploaded.filename}, {meta}):\n{doc_text}\n\nQuestion: {q or 'Summarize this document.'}",
                    )
                    answer = f"{ans}\n\n[Model: {model_used}]" if model_used else ans
                else:
                    answer = "Could not extract text from the uploaded file."
        elif q:
            if should_auto_detect_image(q, selected_tool=selected_tool):
                web_images = search_sources_images(q, limit=3)
                clean_q = _normalize_image_query(q)
                answer = (
                    f"Browser image results for **{clean_q}**:"
                    if web_images
                    else f"No matching images found for **{clean_q}**."
                )
            else:
                target_yr = extract_target_year(q)
                sys_prompt = (
                    f"You are QueryMind AI. Current IST date & time: {get_current_ist_str()} "
                    f"(Current Year: {active_year}, Target Year: {target_yr}). "
                    f"{build_language_instruction(q)} Always answer directly; never ask the user to paste search results or URLs."
                )
                effective_q = q
                if is_code_request(q, selected_tool):
                    sys_prompt += (
                        " You are an expert software engineer. Generate clean, complete, runnable project code "
                        "inside fenced markdown code blocks (```language ... ```) with brief, clear setup notes."
                    )
                elif is_calendar_festival_query(q, selected_tool):
                    f_hits = fetch_year_festivals_live(target_yr)
                    if f_hits:
                        ctx = "\n".join([f"- {h['title']}: {h['snippet']} ({h['url']})" for h in f_hits])
                        effective_q = f"{q}\n\n{target_yr} Calendar & Festivals live search results:\n{ctx}"
                    else:
                        effective_q = (
                            f"{q}\n\nProvide {target_yr} calendar and festival information directly in concise bullet points "
                            "without asking the user to supply links or search results."
                        )
                    sys_prompt += (
                        f" Provide {target_yr} festival dates, Telugu/Indian festival highlights, and calendar details "
                        "directly in clean bullet points."
                    )
                elif is_astrology_query(q, selected_tool):
                    sys_prompt += (
                        f" Act as QueryMind AI Astrology Guide for {target_yr}. Provide insights on rashulu/zodiac, "
                        "nakshatras, planetary influences, and traditional guidance clearly while noting that "
                        "astrology is for general reflection."
                    )
                elif selected_tool == "Disease Prediction":
                    sys_prompt += (
                        " Act as QueryMind AI Health Assistant. List possible conditions in bullet points, "
                        "general self-care precautions, and urgent red-flag symptoms. Note that this is informational only."
                    )
                elif is_fresh_topic_query(q, selected_tool):
                    web_hits = search_web(build_year_scoped_search_query(q, target_yr), max_results=5)
                    if web_hits:
                        ctx = "\n".join([f"- {h['title']}: {h['snippet']} ({h['url']})" for h in web_hits])
                        effective_q = f"{q}\n\nLatest {target_yr} live search results:\n{ctx}"
                    else:
                        effective_q = (
                            f"{q}\n\nProvide a direct, well-structured {target_yr} summary in concise bullet points "
                            "without asking the user to supply links or search results."
                        )
                    sys_prompt += (
                        f" Provide up-to-date {target_yr} information for news, articles, or sports directly in clean bullet points."
                    )

                ans, model_used = call_groq(sys_prompt, effective_q)
                answer = f"{ans}\n\n[Model: {model_used}]" if model_used else ans

    return render_template_string(
        UI_TPL,
        user_prompt=user_prompt,
        answer_html=format_response_html(answer),
        web_images=web_images,
        selected_tool=selected_tool,
        active_year=active_year,
    )


@app.route("/delete_chat/<chat_id>", methods=["POST"])
def delete_chat(chat_id: str):
    chats = session.get("recent_chats") or []
    session["recent_chats"] = [c for c in chats if c.get("id") != chat_id]
    if not session["recent_chats"]:
        session["recent_chats"] = [{"id": "default", "title": "New Chat", "prompt": ""}]
    session.modified = True
    return redirect(url_for("home"))


@app.route("/new")
def new_chat():
    session.clear()
    return redirect(url_for("home"))


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "year": get_current_year(),
        "groq_configured": bool(get_groq_api_key()),
    })


asgi_app = WsgiToAsgi(app) if WsgiToAsgi is not None else app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)