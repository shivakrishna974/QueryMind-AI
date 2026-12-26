import os
import io
import csv
import json
import uuid
import html
import base64
import hashlib
import calendar
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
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

IST = timezone(timedelta(hours=5, minutes=30))
_YEAR_FESTIVAL_CACHE: dict[tuple[int, str], tuple[float, list[dict[str, str]]]] = {}
FESTIVAL_CACHE_TTL_SEC = 6 * 3600  # 6 hours

FESTIVAL_NO_GUESS_RULE = (
    " Use ONLY dates explicitly present in the provided search results. "
    "If a festival's exact date or tithi is not confirmed in the results, mark it as "
    "'Verify official Panchang / AP & Telangana Gazette' instead of guessing."
)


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


def get_default_greeting() -> list[dict]:
    """Always generate greeting with the live IST year (auto-updates to 2027, 2028, etc.)."""
    yr = get_current_year()
    return [
        {
            "role": "assistant",
            "content": (
                f"Hi! This is **QueryMind AI**. Ask for code, latest **{yr} news/articles/sports**, "
                "any-year calendar/festivals, or any question in English, Telugu, Tenglish, or Hindi — "
                "I'll auto-detect your language and images."
            ),
        }
    ]


def detect_language_mode(text: str) -> str:
    """Auto-detect Telugu script, Tenglish, Hindi/Devanagari, Tamil, Kannada, or English."""
    raw = (text or "").strip()
    if not raw:
        return "en"
    if any("\u0c00" <= ch <= "\u0c7f" for ch in raw):
        return "te"
    if any("\u0900" <= ch <= "\u097f" for ch in raw):
        return "hi"
    if any("\u0b80" <= ch <= "\u0bff" for ch in raw):
        return "ta"
    if any("\u0c80" <= ch <= "\u0cff" for ch in raw):
        return "kn"

    low = raw.lower()
    tenglish_markers = {
        "enti", "ela", "eppudu", "ekkada", "enduku", "cheppu", "cheyyi", "cheyali",
        "undhi", "undi", "unnayi", "ravatledu", "vasthundi", "vasthunnayi", "pettu",
        "pettali", "naku", "meeru", "maku", "ivala", "ivaala", "rep", "repu",
        "jathakam", "rashi", "rashulu", "nakshatram", "grhalu", "panchangam",
        "telugu", "namaskaram", "chaala", "chala", "baagundi", "bagundi", "ivvu",
        "kavali", "avuthundaa", "avuthundi", "cheyi", "mama", "mawa", "panduga", "pandugalu"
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
    if lang == "hi":
        return "Respond naturally in Hindi (Devanagari script), keeping code and technical terms clear."
    if lang == "ta":
        return "Respond naturally in Tamil script, keeping code and technical terms clear."
    if lang == "kn":
        return "Respond naturally in Kannada script, keeping code and technical terms clear."
    return "Respond clearly in English."


def get_groq_api_key() -> str:
    try:
        if "GROQ_API_KEY" in st.secrets and st.secrets["GROQ_API_KEY"]:
            return str(st.secrets["GROQ_API_KEY"]).strip()
    except Exception:
        pass

    env_val = (os.getenv("GROQ_API_KEY") or "").strip()
    if env_val:
        return env_val

    base_dir = os.path.dirname(os.path.abspath(__file__))
    env_path = os.path.join(base_dir, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == "GROQ_API_KEY":
                        clean_val = v.strip().strip('"').strip("'")
                        if clean_val:
                            os.environ["GROQ_API_KEY"] = clean_val
                            return clean_val
        except Exception:
            pass
    return ""


SESSIONS_FILE = "chat_sessions.json"
PROFILE_FILE = "user_profile.json"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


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


def search_web_articles_and_news(query: str, max_results: int = 5, year: int | None = None) -> list[dict[str, str]]:
    yr = year or extract_target_year(query)
    clean_q = re.sub(r"\bartics\b", "articles", query, flags=re.IGNORECASE).strip()
    scoped_q = clean_q if str(yr) in clean_q else f"{clean_q} {yr}".strip()
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    results: list[dict[str, str]] = []

    for rss_hit in _search_google_news_rss(scoped_q, max_results=max_results):
        results.append(rss_hit)
        if len(results) >= max_results:
            return results

    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": scoped_q, "kl": "in-en"},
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
    except Exception:
        pass

    if not results:
        try:
            ddg_json = requests.get(
                "https://api.duckduckgo.com/",
                params={"q": scoped_q, "format": "json", "no_html": "1", "skip_disambig": "1"},
                headers={"User-Agent": BROWSER_UA},
                timeout=5,
            )
            if ddg_json.status_code == 200:
                payload = ddg_json.json()
                if payload.get("AbstractText"):
                    results.append({
                        "title": str(payload.get("Heading") or scoped_q)[:95],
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
        except Exception:
            pass

    return results[:max_results]


def fetch_year_festivals_live(year: int, region: str = "telugu") -> list[dict[str, str]]:
    """Fetch festival/holiday listings with TTL, noise filtering, and no caching of empty/bad results."""
    yr = int(year)
    cache_key = (yr, (region or "telugu").strip().lower())
    now_ts = datetime.now(timezone.utc).timestamp()

    cached = _YEAR_FESTIVAL_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < FESTIVAL_CACHE_TTL_SEC:
        return cached[1]

    queries = [
        f"Telugu festivals calendar {yr} dates",
        f"Andhra Pradesh Telangana government holidays {yr}",
        f"Hindu festivals {yr} drikpanchang",
    ]

    collected: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    for q in queries:
        hits = search_web_articles_and_news(q, max_results=4, year=yr)
        for h in hits:
            title = (h.get("title") or "").strip()
            snippet = (h.get("snippet") or "").strip()
            url = (h.get("url") or "").strip()
            norm_t = re.sub(r"\W+", "", title.lower())
            if not title or norm_t in seen_titles:
                continue

            hay = f"{title} {snippet}".lower()
            has_topic = any(
                k in hay
                for k in (
                    "festival", "holiday", "panchang", "ugadi", "sankranti",
                    "pongal", "dasara", "dussehra", "diwali", "deepavali",
                    "shivaratri", "vinayaka", "holi", "ram navami", "gazette",
                )
            )
            if str(yr) not in hay and not has_topic:
                continue

            seen_titles.add(norm_t)
            collected.append({
                "title": title[:110],
                "snippet": snippet[:220],
                "url": url,
            })
        if len(collected) >= 6:
            break

    if collected:
        if len(_YEAR_FESTIVAL_CACHE) > 40:
            _YEAR_FESTIVAL_CACHE.clear()
        _YEAR_FESTIVAL_CACHE[cache_key] = (now_ts, collected[:6])

    return collected[:6]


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
    return {first_id: {"title": "New Chat", "messages": get_default_greeting()}}


def save_sessions(sessions: dict):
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
        lines.append("")
    return "\n".join(lines).strip()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_image_bytes(url: str) -> bytes | None:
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
            return data if data and len(data) > 500 else None
    except Exception:
        return None


def text_to_speech_bytes(text: str) -> bytes | None:
    if not HAS_GTTS:
        return None
    clean_text = text.replace("**", "").replace("*", "").replace("#", "").replace("`", "")
    if any("\u0c00" <= ch <= "\u0c7f" for ch in clean_text):
        lang = "te"
    elif any("\u0900" <= ch <= "\u097f" for ch in clean_text):
        lang = "hi"
    elif any("\u0b80" <= ch <= "\u0bff" for ch in clean_text):
        lang = "ta"
    elif any("\u0c80" <= ch <= "\u0cff" for ch in clean_text):
        lang = "kn"
    else:
        lang = "en"
    tts = gTTS(text=clean_text[:800], lang=lang, slow=False)
    buf = io.BytesIO()
    tts.write_to_fp(buf)
    buf.seek(0)
    return buf.read()


def _strip_prefixes(q: str) -> str:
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
    return text

def _clean_image_query(q: str) -> str:
    text = _strip_prefixes(q)
    fixed = re.sub(r"\bartics\b", "articles", text, flags=re.IGNORECASE)
    fixed = re.sub(r"\bimaages\b", "images", fixed, flags=re.IGNORECASE)
    fixed = re.sub(r"\bsun\s+raise\b", "sunrise", fixed, flags=re.IGNORECASE)

    cleaned = re.sub(
        r"\b(image|images|eimages|imaages|photo|photos|picture|pictures|wallpaper|wallpapers|pic|pics|show|me|please|find|search|for|more|ivvu|kavali)\b",
        " ",
        fixed,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s+", " ", cleaned).strip().lower()

    if not compact:
        return "nature sunrise"
    if compact in ("greeting", "greetings", "good morning", "morning greeting"):
        return "good morning sunrise flowers nature"
    if compact in ("good evening", "evening greeting"):
        return "good evening sunset sky nature"
    return compact


def is_code_request(question: str, code_mode: bool = False) -> bool:
    if code_mode or (question or "").startswith("[Answer as a coding assistant]"):
        return True
    low = _strip_prefixes(question).lower()
    code_words = [
        "code", "program", "script", "function", "class", "algorithm",
        "api", "endpoint", "route", "html", "css", "javascript", "js",
        "typescript", "ts", "react", "python", "flask", "fastapi", "django",
        "java", "c++", "cpp", "sql", "query", "regex", "json", "debug", "fix error"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in code_words)


def is_calendar_festival_query(question: str) -> bool:
    low = _strip_prefixes(question).lower()
    cal_words = [
        "calendar", "calender", "festival", "festivals", "panduga", "pandugalu",
        "holiday", "holidays", "panchangam", "sankranti", "ugadi", "dasara",
        "dussehra", "diwali", "deepavali", "shivaratri", "vinayaka", "chavithi",
        "ram navami", "holi", "christmas", "eid"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in cal_words)


def is_datetime_query(question: str) -> bool:
    low = _strip_prefixes(question).lower()
    dt_words = ["date", "time", "today", "tomorrow", "yesterday", "now", "clock"]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in dt_words)


def is_fresh_topic_query(question: str, web_search_mode: bool = False) -> bool:
    if web_search_mode or (question or "").startswith("[Search the web]"):
        return True
    low = _strip_prefixes(question).lower()
    fresh_words = [
        "news", "article", "articles", "artics", "latest", "update", "updates",
        "headline", "headlines", "current affairs", "breaking",
        "sport", "sports", "cricket", "football", "soccer", "tennis",
        "badminton", "hockey", "ipl", "world cup", "match", "score", "scores",
        "standings", "ranking", "rankings", "tournament", "championship",
        "delimitation", "election", "budget", "bill", "parliament", "policy"
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in fresh_words)


def should_auto_detect_image(question: str, forced_image_mode: bool = False, code_mode: bool = False) -> bool:
    if (
        is_code_request(question, code_mode=code_mode)
        or is_datetime_query(question)
        or is_calendar_festival_query(question)
        or is_fresh_topic_query(question)
    ):
        return False
    if forced_image_mode or question.startswith("[Search the web with images]"):
        return True

    raw = _strip_prefixes(question).strip()
    if not raw:
        return False

    low = raw.lower()
    explicit_img_words = [
        "image", "images", "eimages", "photo", "photos", "picture",
        "pictures", "wallpaper", "wallpapers", "pic", "pics", "show pic"
    ]
    if any(re.search(rf"\b{re.escape(w)}\b", low) for w in explicit_img_words):
        return True

    non_img_hints = [
        "?", "what", "why", "how", "when", "where", "who", "explain", "define",
        "fever", "cough", "pain", "symptom", "disease", "headache", "infection",
        "translate", "summarize", "summary", "write", "create", "build", "project",
        "date", "time", "today", "tomorrow", "now", "clock", "calendar",
        "news", "article", "articles", "artics", "latest", "sport", "sports", "cricket", "football"
    ]
    if any(h in low for h in non_img_hints):
        return False

    words = [w for w in re.split(r"\s+", raw) if w]
    if 1 <= len(words) <= 4 and all(re.match(r"^[A-Za-z0-9._-]+$", w) for w in words):
        return True

    return False


def _search_bing_browser_images(clean_q: str, excluded: set[str], limit: int = 3) -> list[str]:
    found: list[str] = []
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
            for idx, m_url in enumerate(murls):
                if m_url in excluded or m_url in found:
                    continue
                if fetch_image_bytes(m_url) is not None:
                    found.append(m_url)
                elif idx < len(turls) and turls[idx] not in excluded and turls[idx] not in found:
                    if fetch_image_bytes(turls[idx]) is not None:
                        found.append(turls[idx])
                if len(found) >= limit:
                    return found[:limit]
    except Exception:
        pass
    return found


def _search_ddg_browser_images(clean_q: str, excluded: set[str], limit: int = 3) -> list[str]:
    found: list[str] = []
    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": BROWSER_UA, "Referer": "https://duckduckgo.com/"})
        tok_res = sess.post("https://duckduckgo.com/", data={"q": clean_q}, timeout=7)
        m = re.search(r'vqd=["\']([^"\']+)["\']', tok_res.text)
        if not m:
            return found
        vqd = m.group(1)
        img_res = sess.get(
            "https://duckduckgo.com/i.js",
            params={"l": "in-en", "o": "json", "q": clean_q, "vqd": vqd, "f": ",,,", "p": "1"},
            timeout=7,
        )
        if img_res.status_code == 200:
            items = (img_res.json() or {}).get("results") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                candidate = str(item.get("image") or item.get("thumbnail") or "").strip()
                if candidate and candidate not in excluded and candidate not in found:
                    if fetch_image_bytes(candidate) is not None:
                        found.append(candidate)
                        if len(found) >= limit:
                            break
    except Exception:
        pass
    return found


def search_web_images(query: str, exclude_urls: list[str] | None = None, limit: int = 3) -> list[str]:
    clean_q = _clean_image_query(query)
    excluded = set(exclude_urls or [])
    found: list[str] = []

    for u in _search_bing_browser_images(clean_q, excluded, limit=limit):
        if u not in found:
            found.append(u)
            if len(found) >= limit:
                return found[:limit]

    if len(found) < limit:
        for u in _search_ddg_browser_images(clean_q, excluded | set(found), limit=limit - len(found)):
            if u not in found:
                found.append(u)
                if len(found) >= limit:
                    return found[:limit]

    if len(found) < limit:
        try:
            ov = requests.get(
                "https://api.openverse.org/v1/images/",
                params={"q": clean_q, "page_size": "8"},
                headers={"User-Agent": "QueryMindAI/1.0"},
                timeout=7,
            )
            if ov.status_code == 200:
                results = (ov.json() or {}).get("results") or []
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    img_u = str(item.get("url") or item.get("thumbnail") or "").strip()
                    if img_u and img_u not in excluded and img_u not in found:
                        if fetch_image_bytes(img_u) is not None:
                            found.append(img_u)
                            if len(found) >= limit:
                                return found[:limit]
        except Exception:
            pass

    return found[:limit]


def call_groq_chat(messages_payload: list[dict], model: str = "openai/gpt-oss-120b", temperature: float = 0.4) -> str:
    api_key = get_groq_api_key()
    if not api_key:
        return "⚠️ `GROQ_API_KEY` set చేయలేదు. Local `.env` file లో లేదా Secrets లో `GROQ_API_KEY = \"gsk_...\"` add చేయండి."

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    models_to_try = [
        model,
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
        "llama-3.3-70b-versatile",
    ]
    seen: list[str] = []
    for m in models_to_try:
        if m and m not in seen:
            seen.append(m)

    last_err = ""
    for m in seen:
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
            "role": "system",
            "content": f"You are QueryMind AI. Analyze the uploaded image clearly. {build_language_instruction(question)}",
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    return call_groq_chat(payload, model="qwen/qwen3.8-27b", temperature=0.4)


def run_local_chat(
    question: str,
    history: list[dict],
    forced_image_mode: bool = False,
    web_search_mode: bool = False,
    code_mode: bool = False,
) -> dict:
    cur_yr = get_current_year()
    target_yr = extract_target_year(question)
    ist_now = get_current_ist_str()
    q_low = question.lower()
    lang_rule = build_language_instruction(question)

    is_code = is_code_request(question, code_mode=code_mode)
    is_cal = (not is_code) and is_calendar_festival_query(question)
    is_dt = (not is_code) and (not is_cal) and is_datetime_query(question) and (not is_fresh_topic_query(question, web_search_mode=web_search_mode))
    is_fresh = (not is_code) and (not is_cal) and is_fresh_topic_query(question, web_search_mode=web_search_mode)
    is_disease = (not is_code) and (not is_dt) and (not is_cal) and (not is_fresh) and (
        question.startswith("[Disease Prediction]")
        or any(w in q_low for w in ["disease", "symptom", "fever", "cough", "headache", "pain", "infection"])
    )
    is_img = (not is_disease) and should_auto_detect_image(
        question, forced_image_mode=forced_image_mode, code_mode=is_code
    )

    if is_img:
        clean_q = _clean_image_query(question)
        imgs = search_web_images(clean_q, limit=3)
        ans = (
            f"Web image results for **{clean_q}**:"
            if imgs
            else f"No matching images found for **{clean_q}**. Try adding more specific words."
        )
        return {"answer": ans, "web_images": imgs}

    if is_dt:
        clean_q = _strip_prefixes(question)
        sys_msg = (
            f"You are QueryMind AI. Current Indian Standard Time (IST): {ist_now}. "
            f"{lang_rule} Answer clearly using this exact IST date and time."
        )
        msgs = [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": f"{clean_q}\n\nCurrent IST: {ist_now}"},
        ]
        llm_ans = call_groq_chat(msgs, temperature=0.2)
        if llm_ans.startswith(("⚠️", "Groq request failed")):
            return {"answer": f"**Current Date & Time (IST):** {ist_now}", "web_images": []}
        return {"answer": f"**Current Date & Time (IST):** {ist_now}\n\n{llm_ans}", "web_images": []}

    if is_cal:
        clean_q = _strip_prefixes(question)
        f_hits = fetch_year_festivals_live(target_yr)
        if f_hits:
            ctx = f"\n\n{target_yr} Calendar & Festivals search results:\n" + "\n".join(
                [f"- {h['title']}: {h['snippet']} ({h['url']})" for h in f_hits]
            )
            user_prompt_cal = f"{clean_q}{ctx}"
        else:
            user_prompt_cal = (
                f"{clean_q}\n\nNo verified {target_yr} festival date table was returned in live search. "
                "Do NOT guess exact dates; list the festivals and mark dates as 'Verify official Panchang / Gazette'."
            )
        sys_msg = (
            f"You are QueryMind AI. Current IST date & time: {ist_now} "
            f"(Current Year: {cur_yr}, Target Year: {target_yr}). {lang_rule} "
            f"Provide {target_yr} festival highlights and calendar info in concise bullet points. "
            "Never ask the user to paste search results or URLs." + FESTIVAL_NO_GUESS_RULE
        )
        msgs = [{"role": "system", "content": sys_msg}]
        for h in history[-4:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": str(h["content"])[:1200]})
        msgs.append({"role": "user", "content": user_prompt_cal})
        return {"answer": call_groq_chat(msgs, temperature=0.35), "web_images": []}

    if is_fresh:
        clean_q = _strip_prefixes(question)
        hits = search_web_articles_and_news(clean_q, max_results=5, year=target_yr)
        if hits:
            ctx = f"\n\nLatest {target_yr} live search results:\n" + "\n".join(
                [f"- {h['title']}: {h['snippet']} ({h['url']})" for h in hits]
            )
            user_prompt_final = f"{clean_q}{ctx}"
        else:
            user_prompt_final = (
                f"{clean_q}\n\nProvide the latest {target_yr} updates directly in concise bullet points "
                "without asking the user to paste links or search results."
            )
        sys_msg = (
            f"You are QueryMind AI. Current IST date & time: {ist_now} (Target Year: {target_yr}). "
            f"{lang_rule} Provide updated {target_yr} news, articles, and sports highlights directly in concise bullet points. "
            "Never ask the user to paste search results or URLs."
        )
        msgs = [{"role": "system", "content": sys_msg}]
        for h in history[-4:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": str(h["content"])[:1200]})
        msgs.append({"role": "user", "content": user_prompt_final})
        return {"answer": call_groq_chat(msgs, temperature=0.35), "web_images": []}

    if is_disease:
        clean_q = question.replace("[Disease Prediction]", "").strip()
        sys_msg = (
            f"You are QueryMind AI Health Assistant. {lang_rule} List possible conditions in clear bullet points, "
            "general precautions/self-care, and red-flag symptoms requiring urgent care. "
            "Remind the user that this is informational and not a medical diagnosis."
        )
        msgs = [{"role": "system", "content": sys_msg}]
        for h in history[-6:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
        msgs.append({"role": "user", "content": clean_q})
        return {"answer": call_groq_chat(msgs, temperature=0.35), "web_images": []}

    clean_q = _strip_prefixes(question)
    sys_msg = (
        f"You are QueryMind AI, a helpful, clear AI assistant. Current IST: {ist_now} (Year: {cur_yr}). "
        f"{lang_rule} Format responses cleanly using Markdown and code blocks where helpful. "
        "Never ask the user to paste search results or URLs."
    )
    if is_code:
        sys_msg = (
            f"You are QueryMind AI, an expert software engineer. {lang_rule} Generate clean, complete, "
            "runnable project code inside fenced markdown code blocks (```language ... ```) "
            "with clear structure and concise setup notes."
        )

    msgs = [{"role": "system", "content": sys_msg}]
    for h in history[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
    msgs.append({"role": "user", "content": clean_q})
    return {"answer": call_groq_chat(msgs, temperature=0.35 if is_code else 0.4), "web_images": []}


def run_local_file_analysis(fname: str, raw_bytes: bytes, mime_t: str, question: str) -> dict:
    low_name = fname.lower()
    lang_rule = build_language_instruction(question)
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
            {"role": "system", "content": f"You are QueryMind AI. {lang_rule} Summarize and answer questions based on the document content clearly."},
            {"role": "user", "content": f"Document ({fname}):\n{doc_text[:15000]}\n\nQuestion: {question}"},
        ]
        return {"answer": call_groq_chat(msgs, temperature=0.35)}

    if low_name.endswith(".csv") or mime_t == "text/csv":
        decoded = raw_bytes.decode("utf-8", errors="ignore")
        rows = list(csv.reader(io.StringIO(decoded)))
        preview = "\n".join([", ".join(r) for r in rows[:100]])
        msgs = [
            {"role": "system", "content": f"You are QueryMind AI. {lang_rule} Analyze this CSV data clearly."},
            {"role": "user", "content": f"CSV ({fname}):\n{preview[:15000]}\n\nQuestion: {question}"},
        ]
        return {"answer": call_groq_chat(msgs, temperature=0.35)}

    decoded_text = raw_bytes.decode("utf-8", errors="ignore")
    msgs = [
        {"role": "system", "content": f"You are QueryMind AI. {lang_rule} Analyze the file content clearly."},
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
        box-shadow: none !important;
    }
    section[data-testid="stSidebar"] button[kind="primary"] {
        text-align: left !important;
        justify-content: flex-start !important;
        background: #e8eefc !important;
        border: none !important;
        color: #0f172a !important;
        border-radius: 999px !important;
        padding: 0.42rem 0.75rem !important;
        font-size: 0.86rem !important;
        font-weight: 600 !important;
        box-shadow: none !important;
        width: 100% !important;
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
    .sb-profile-info { min-width: 0; flex: 1; }
    .sb-profile-name {
        font-size: 0.88rem;
        font-weight: 600;
        color: #0f172a;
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
    }
    div[data-testid="InputInstructions"], div[data-testid="stTextInput"] small {
        display: none !important;
    }
    div[data-testid="stTextInput"] div[data-baseweb="input"] {
        border-radius: 30px !important;
        border: 1px solid #cbd5e1 !important;
        background-color: #f8fafc !important;
        padding: 4px 18px !important;
    }

    /* Borderless Mic Styling */
    [data-testid="stAudioInput"],
    [data-testid="stAudioInput"] > div,
    [data-testid="stAudioInput"] > div > div,
    [data-testid="stAudioInput"] button {
        border: none !important;
        outline: none !important;
        box-shadow: none !important;
        background: transparent !important;
        background-color: transparent !important;
    }
    [data-testid="stAudioInput"] {
        width: 38px !important;
        min-width: 38px !important;
        max-width: 38px !important;
        overflow: hidden !important;
    }
    [data-testid="stAudioInput"] > div {
        padding: 0 !important;
        width: 38px !important;
        min-height: 38px !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
    }
    [data-testid="stAudioInput"] button {
        width: 36px !important;
        height: 36px !important;
        padding: 0 !important;
        color: #475569 !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
    }
    [data-testid="stAudioInput"] button:hover {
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
        fresh_id: {"title": "New Chat", "messages": get_default_greeting()},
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
if "show_calendar_panel" not in st.session_state:
    st.session_state.show_calendar_panel = False
if "cal_year" not in st.session_state:
    st.session_state.cal_year = get_current_year()
if "cal_month" not in st.session_state:
    st.session_state.cal_month = datetime.now(IST).month
if "selected_mode" not in st.session_state:
    st.session_state.selected_mode = "✨ Auto (Smart AI)"
if "queued_prompt" not in st.session_state:
    st.session_state.queued_prompt = None

sid_now = st.session_state.current_session_id
current_session = st.session_state.sessions[sid_now]


@st.dialog("🔐 Login to QueryMind AI")
def show_login_dialog(current_profile: dict):
    with st.form("querymind_login_form", clear_on_submit=False):
        name_val = st.text_input("Your Name", value=current_profile.get("name", ""))
        email_val = st.text_input("Email (optional)", value=current_profile.get("email", ""))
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
            st.session_state.user_profile = {"name": clean_name, "email": (email_val or "").strip()}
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


with st.sidebar:
    st.markdown('<div class="sb-top-brand">✦ QueryMind AI</div>', unsafe_allow_html=True)

    if st.button("📝  New chat", key="new_chat_btn", use_container_width=True):
        new_id = str(uuid.uuid4())[:8]
        st.session_state.sessions = {
            new_id: {"title": "New Chat", "messages": get_default_greeting()},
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
                        "messages": get_default_greeting(),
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

cal_btn_col, _ = st.columns([0.32, 0.68])
with cal_btn_col:
    if st.button("📅 Calendar & Festivals", key="toggle_cal_btn", use_container_width=True):
        st.session_state.show_calendar_panel = not st.session_state.show_calendar_panel
        st.rerun()

if st.session_state.show_calendar_panel:
    with st.container(border=True):
        c_m, c_y = st.columns([0.55, 0.45])
        with c_m:
            chosen_m = st.selectbox(
                "Month",
                list(range(1, 13)),
                index=st.session_state.cal_month - 1,
                format_func=lambda m: calendar.month_name[m],
                key="cal_month_select",
            )
            st.session_state.cal_month = chosen_m
        with c_y:
            chosen_y = st.number_input(
                "Year (Any Year)",
                min_value=2020,
                max_value=2099,
                value=int(st.session_state.cal_year),
                step=1,
                key="cal_year_input",
            )
            st.session_state.cal_year = int(chosen_y)

        st.markdown(f"**📆 {calendar.month_name[st.session_state.cal_month]} {st.session_state.cal_year}**")
        cal_text = calendar.month(st.session_state.cal_year, st.session_state.cal_month)
        st.code(cal_text, language="text")

        live_fests = fetch_year_festivals_live(st.session_state.cal_year)
        if live_fests:
            st.caption(f"Live {st.session_state.cal_year} festival & calendar highlights:")
            for item in live_fests[:3]:
                st.write(f"• **{item['title']}** — {item['snippet']}")

        b1, b2, b3 = st.columns(3)
        with b1:
            if st.button(f"🎉 {st.session_state.cal_year} Festivals", key="ask_cur_yr_fest", use_container_width=True):
                st.session_state.queued_prompt = f"festivals and holidays calendar {st.session_state.cal_year}"
                st.rerun()
        with b2:
            nxt_y = st.session_state.cal_year + 1
            if st.button(f"📆 {nxt_y} Festivals", key="ask_nxt_yr_fest", use_container_width=True):
                st.session_state.queued_prompt = f"festivals and holidays calendar {nxt_y}"
                st.rerun()
        with b3:
            if st.button("🌸 Ugadi & Sankranti", key="ask_telugu_fest", use_container_width=True):
                st.session_state.queued_prompt = f"Ugadi and Makar Sankranti {st.session_state.cal_year} dates"
                st.rerun()

st.markdown(f"""
<div class="hero-box">
    <div class="hero-title">🧠 QueryMind AI</div>
    <div class="hero-sub">Code generator • {get_current_year()} news, articles &amp; sports • Any-year calendar &amp; festivals • Auto-detect language &amp; images</div>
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
    placeholder_txt = (
        f"📎 {uploaded_file.name} attached — ask a question or summarize..."
        if uploaded_file is not None
        else f"Ask for code, {get_current_year()} news/articles/sports, festivals/calendar, or question..."
    )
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
queued = st.session_state.queued_prompt
st.session_state.queued_prompt = None
prompt = queued or voice_prompt or typed_prompt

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
                is_code_mode = selected_mode == "💻 Code & Reasoning Helper"
                if prompt.startswith("[Disease Prediction]") or selected_mode == "🩺 Disease Prediction":
                    mode_prefix = "[Disease Prediction] "
                elif selected_mode == "🎨 Find & Show Images":
                    forced_img = True
                result = run_local_chat(
                    mode_prefix + clean_display,
                    history_payload,
                    forced_image_mode=forced_img,
                    web_search_mode=is_web_mode,
                    code_mode=is_code_mode,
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