\import os
import io
import re
import json
import time
import base64
import random
import urllib.request
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo
from groq import Groq
from dotenv import load_dotenv
from ddgs import DDGS

load_dotenv()
client = Groq(api_key=os.getenv("GROQ_API_KEY"))

IST = ZoneInfo("Asia/Kolkata")


def get_ist_now() -> datetime:
    return datetime.now(IST)


_MODEL_CACHE = {"value": None, "expires_at": 0.0}
_VISION_MODEL_CACHE = {"value": None, "expires_at": 0.0}
_CACHE_TTL_SECONDS = 900.0

BLOCKED_IMG_WORDS = [
    "waheguru", "onkar", "punjabi", "gurpurab", "sikh", "golden-temple",
    "guardian", "season", "poster", "angel", "clipart", "vector",
    "pngtree", "vecteezy", "dreamstime", "istockphoto", "shutterstock",
    "depositphotos", "alamy", "123rf", "freepik"
]


def is_safe_select_sql(sql_query: str) -> tuple[bool, str]:
    """Allow only safe read-only SELECT queries on PostgreSQL"""
    cleaned = (sql_query or "").strip().rstrip(";").strip()
    if not cleaned:
        return False, "Empty SQL query generated."
    if ";" in cleaned:
        return False, "Multiple SQL statements are not allowed."

    lowered = cleaned.lower()
    if not (lowered.startswith("select") or lowered.startswith("with")):
        return False, "Only read-only SELECT queries are permitted."

    forbidden = [
        r"\binsert\b", r"\bupdate\b", r"\bdelete\b", r"\bdrop\b",
        r"\balter\b", r"\btruncate\b", r"\bcreate\b", r"\bgrant\b",
        r"\brevoke\b", r"\bcopy\b", r"\bexecute\b", r"\bpg_sleep\b"
    ]
    for pattern in forbidden:
        if re.search(pattern, lowered):
            return False, f"Blocked unsafe SQL keyword matching: {pattern}"

    return True, cleaned


def get_active_model() -> str:
    now = time.monotonic()
    if _MODEL_CACHE["value"] and now < _MODEL_CACHE["expires_at"]:
        return _MODEL_CACHE["value"]

    try:
        available = [m.id for m in client.models.list().data]
    except Exception:
        selected = "llama-3.3-70b-versatile"
        _MODEL_CACHE["value"] = selected
        _MODEL_CACHE["expires_at"] = now + 120.0
        return selected

    preferred = [
        "llama-3.3-70b-versatile",
        "openai/gpt-oss-20b",
        "qwen/qwen3-32b",
        "openai/gpt-oss-120b",
    ]
    selected = "llama-3.3-70b-versatile"
    for model in preferred:
        if model in available:
            selected = model
            break
    else:
        for m in available:
            ml = m.lower()
            if any(family in ml for family in ["gpt-oss", "llama", "qwen", "gemma"]) and not any(
                bad in ml for bad in ["guard", "whisper", "tts", "orpheus", "vision", "canopylabs", "safeguard"]
            ):
                selected = m
                break

    _MODEL_CACHE["value"] = selected
    _MODEL_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS
    return selected


MODEL_NAME = get_active_model()
print(f"✅ Using active Groq model: {MODEL_NAME}")


def call_groq_safe(
    prompt: str,
    json_mode: bool = False,
    temperature: float = 0.2,
    preferred_models: list[str] | None = None,
    max_tokens: int | None = None,
) -> str:
    """Call Groq safely with tool_choice='none', JSON fallback, and automatic model fallback"""
    models_to_try = preferred_models or [
        get_active_model(),
        "llama-3.3-70b-versatile",
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
    ]
    last_error = None

    for model in dict.fromkeys(models_to_try):
        try:
            kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "tool_choice": "none",
            }
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            if "qwen" in model.lower():
                kwargs["reasoning_effort"] = "none"

            response = client.chat.completions.create(**kwargs)
            content = (response.choices[0].message.content or "").strip()
            if json_mode and not content:
                raise ValueError("Empty JSON response")
            return content
        except Exception as e:
            last_error = e
            err_str = str(e)
            if any(
                err in err_str
                for err in [
                    "tool_use_failed",
                    "model_not_found",
                    "decommissioned",
                    "does not exist",
                    "model_terms_required",
                    "rate_limit_exceeded",
                    "json_validate_failed",
                    "Empty JSON response",
                    "429",
                    "400",
                ]
            ):
                continue
            raise e

    if json_mode:
        for model in dict.fromkeys(models_to_try):
            try:
                kwargs = {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.0,
                    "tool_choice": "none",
                }
                if max_tokens is not None:
                    kwargs["max_tokens"] = max_tokens
                if "qwen" in model.lower():
                    kwargs["reasoning_effort"] = "none"

                response = client.chat.completions.create(**kwargs)
                content = (response.choices[0].message.content or "").strip()
                if content:
                    match = re.search(r"\{.*\}", content, re.DOTALL)
                    return match.group(0) if match else content
            except Exception as e2:
                last_error = e2
                continue

    raise last_error


def fetch_wikipedia_images(topics: list[str], limit: int = 3) -> list[str]:
    """Fetch official images directly from Wikipedia REST/Action APIs"""
    found = []
    for topic in topics:
        if not topic or not topic.strip():
            continue
        try:
            search_q = urllib.parse.quote(topic.strip())
            search_url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={search_q}&limit=4&namespace=0&format=json"
            req = urllib.request.Request(search_url, headers={"User-Agent": "QueryMindAI/1.0"})
            with urllib.request.urlopen(req, timeout=2.2) as resp:
                search_data = json.loads(resp.read().decode())
                titles = search_data[1] if len(search_data) > 1 and search_data[1] else [topic.strip()]

            for title in titles:
                encoded = urllib.parse.quote(title.replace(" ", "_"))
                url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}"
                req2 = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
                with urllib.request.urlopen(req2, timeout=2.2) as resp2:
                    data = json.loads(resp2.read().decode())
                    img = data.get("originalimage", {}).get("source") or data.get("thumbnail", {}).get("source")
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
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            search_data = json.loads(resp.read().decode())
            best_title = search_data[1][0] if search_data[1] else topic.strip()

        encoded = urllib.parse.quote(best_title.replace(" ", "_"))
        url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}"
        req2 = urllib.request.Request(url, headers={"User-Agent": "QueryMindAI/1.0"})
        with urllib.request.urlopen(req2, timeout=2.0) as resp2:
            data = json.loads(resp2.read().decode())
            extract = data.get("extract", "")
            img = data.get("originalimage", {}).get("source") or data.get("thumbnail", {}).get("source")
            imgs = [img] if (img and _is_valid_image_url(img, best_title, BLOCKED_IMG_WORDS)) else []
            return extract, imgs
    except Exception:
        return "", []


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


def search_internet(query: str, wiki_topic: str = "") -> dict:
    """Fetch live web snippets, sports scores/news, and images directly from web & Wikipedia"""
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
                    for img in ddgs.images(sq, region="in-en", safesearch="on", max_results=12):
                        url = (img.get("image") or "").strip()
                        title = img.get("title") or ""
                        if _is_valid_image_url(url, title, BLOCKED_IMG_WORDS) and url not in image_urls:
                            image_urls.append(url)
                        if len(image_urls) >= 3:
                            break
                    if len(image_urls) >= 3:
                        break
    except Exception as e:
        print(f"DDGS warning: {e}")

    if (is_pure_image_req or "image" in q_low or "photo" in q_low) and len(image_urls) < 3:
        wiki_topics = ([wiki_topic] if wiki_topic else []) + _get_wiki_topics_for_query(query)
        wiki_imgs = fetch_wikipedia_images(wiki_topics, limit=3)
        for w_img in wiki_imgs:
            if w_img not in image_urls:
                image_urls.append(w_img)
            if len(image_urls) >= 3:
                break

    if not is_pure_image_req and not is_sports_req and not web_results:
        wiki_text, wiki_imgs = fetch_wikipedia_summary(wiki_topic or query)
        if wiki_text:
            web_results.append(f"Wikipedia Summary: {wiki_text}")
        if wiki_imgs:
            image_urls = wiki_imgs

    final_images = _apply_auto_image_banners(query, image_urls[:3])
    return {"snippets": "\n".join(web_results), "images": final_images}


def regenerate_web_images(query: str, exclude_urls: list) -> list:
    """Fetch alternative fresh images from DDGS & Wikipedia excluding previously shown URLs"""
    clean_query = (query or "").strip() or "nature landscape"
    excluded = set(exclude_urls or [])
    new_images = []

    try:
        with DDGS() as ddgs:
            for sq in _build_image_queries(clean_query):
                for img in ddgs.images(sq, region="in-en", safesearch="on", max_results=12):
                    url = (img.get("image") or "").strip()
                    title = img.get("title") or ""
                    if (
                        _is_valid_image_url(url, title, BLOCKED_IMG_WORDS)
                        and url not in excluded
                        and url not in new_images
                    ):
                        new_images.append(url)
                    if len(new_images) >= 3:
                        break
                if len(new_images) >= 3:
                    break
    except Exception as e:
        print(f"Image regenerate warning: {e}")

    if len(new_images) < 3:
        wiki_imgs = fetch_wikipedia_images(_get_wiki_topics_for_query(clean_query), limit=6)
        for w_img in wiki_imgs:
            if w_img not in excluded and w_img not in new_images:
                new_images.append(w_img)
            if len(new_images) >= 3:
                break

    result_urls = new_images if new_images else list(excluded)[:3]
    return _apply_auto_image_banners(clean_query, result_urls)


def transcribe_audio_file(audio_bytes: bytes, filename: str = "voice.wav") -> str:
    """Convert voice recording to text using Groq Whisper neural network"""
    transcription = client.audio.transcriptions.create(
        file=(filename, audio_bytes),
        model="whisper-large-v3-turbo",
        response_format="text",
    )
    return transcription.strip()


def get_active_vision_model() -> str | None:
    """Return an active Groq vision-capable model if available, else None"""
    now = time.monotonic()
    if _VISION_MODEL_CACHE["expires_at"] > now:
        return _VISION_MODEL_CACHE["value"]

    try:
        available = [m.id for m in client.models.list().data]
    except Exception:
        _VISION_MODEL_CACHE["value"] = None
        _VISION_MODEL_CACHE["expires_at"] = now + 120.0
        return None

    preferred_vision = [
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
        "llama-3.2-90b-vision-preview",
        "llama-3.2-11b-vision-preview",
    ]
    selected = None
    for model in preferred_vision:
        if model in available:
            selected = model
            break
    if not selected:
        for m in available:
            ml = m.lower()
            if any(k in ml for k in ["vision", "llama-4", "maverick", "scout"]) and not any(
                bad in ml for bad in ["guard", "whisper", "tts"]
            ):
                selected = m
                break

    _VISION_MODEL_CACHE["value"] = selected
    _VISION_MODEL_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS
    return selected


def analyze_uploaded_image(image_bytes: bytes, mime_type: str, question: str) -> str:
    """Analyze image via Groq Vision if enabled, otherwise extract text via RapidOCR and analyze with active Groq LLM"""
    prompt_text = question.strip() or "Describe and summarize the contents of this image in detail."
    vision_model = get_active_vision_model()

    if vision_model:
        b64_img = base64.b64encode(image_bytes).decode("utf-8")
        data_url = f"data:{mime_type};base64,{b64_img}"
        try:
            response = client.chat.completions.create(
                model=vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt_text},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                temperature=0.3,
                max_tokens=700,
            )
            return response.choices[0].message.content
        except Exception as e:
            if not any(err in str(e) for err in ["model_not_found", "decommissioned", "does not exist", "model_terms_required"]):
                raise e

    try:
        from rapidocr_onnxruntime import RapidOCR
        ocr = RapidOCR()
        result, _ = ocr(image_bytes)
        extracted_lines = [line[1] for line in result] if result else []
        extracted_text = "\n".join(extracted_lines).strip()
    except ImportError:
        raise RuntimeError(
            "Run `pip install rapidocr-onnxruntime pillow` in your terminal to enable image OCR analysis!"
        )

    if not extracted_text:
        return "I scanned the uploaded image, but no readable text was detected inside it."

    ocr_prompt = f"""
    You are QueryMind AI. The user uploaded an image, and the following text was extracted from it via OCR.
    Default to English unless the user clearly writes in Telugu script or another requested language.

    Extracted Text from Image:
    {extracted_text}

    User Question: {prompt_text}
    """
    return call_groq_safe(ocr_prompt, json_mode=False, temperature=0.2, max_tokens=600)


def _auto_extract_photo_design(user_text: str) -> dict:
    """Auto-detect person name, celebration intent, and top banner text from ANY language input using LLM"""
    cleaned_input = (user_text or "").strip()
    if not cleaned_input:
        return {"person_name": "", "is_celebration": False, "banner_top_text": ""}

    prompt = f"""
    Analyze this photo editing request written in ANY language (English, Telugu, Romanized Telugu, Hindi, or any other language).
    Automatically extract:
1. "person_name": ONLY the actual person's name mentioned in the text (e.g., "Vivek Roshan"). Do NOT include action verbs, postpositions/particles, honorifics, or words like "banner", "background", "image", "photo", "happy", "birthday", "colourful", "colorful", etc. If no person name is mentioned, return "".
2. "is_celebration": true if the request is about a birthday, celebration, party, festival, wish, or includes a person's name; otherwise false.
3. "banner_top_text": "Happy Birthday" if birthday/celebration is intended, otherwise "".

    Return ONLY valid JSON:
    {{"person_name": "", "is_celebration": false, "banner_top_text": ""}}

    User Request: {cleaned_input}
    """
    try:
        raw = call_groq_safe(
            prompt,
            json_mode=True,
            temperature=0.0,
            preferred_models=["llama-3.3-70b-versatile", "openai/gpt-oss-20b"],
            max_tokens=120,
        )
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        parsed = json.loads(match.group(0) if match else raw)
        person_name = str(parsed.get("person_name", "")).strip()
        person_name = re.sub(r"\s+", " ", person_name).strip(".,!?\"'")
        is_celebration = bool(parsed.get("is_celebration", False)) or bool(person_name)
        banner_top_text = str(parsed.get("banner_top_text", "")).strip()
        if is_celebration and not banner_top_text:
            banner_top_text = "Happy Birthday"
        return {
            "person_name": person_name,
            "is_celebration": is_celebration,
            "banner_top_text": banner_top_text,
        }
    except Exception:
        words = [w for w in cleaned_input.split() if "?" not in w]
        fallback_name = " ".join(words[:3]).strip(".,!?\"'") if 1 <= len(words) <= 3 else ""
        return {
            "person_name": fallback_name,
            "is_celebration": bool(fallback_name),
            "banner_top_text": "Happy Birthday" if fallback_name else "",
        }


def _draw_confetti(bg_img, seed_text: str = ""):
    """Draw bold, clearly visible colorful confetti pieces automatically"""
    from PIL import Image, ImageDraw
    rng = random.Random(seed_text or random.random())
    w, h = bg_img.size
    confetti_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(confetti_layer)

    palette = [
        (255, 45, 120, 240),   # Bright Pink
        (255, 223, 0, 245),    # Bright Gold / Yellow
        (0, 212, 255, 240),    # Bright Cyan
        (175, 82, 255, 240),   # Vivid Purple
        (34, 235, 145, 240),   # Bright Mint Green
        (255, 125, 20, 240),   # Vivid Orange
        (255, 255, 255, 235),  # Crisp White
    ]

    count = max(40, min(95, (w * h) // 11000))

    for _ in range(count):
        cx = rng.randint(0, w)
        cy = rng.randint(0, h)
        col = rng.choice(palette)
        size = rng.randint(max(8, w // 65), max(16, w // 32))
        mode_pick = rng.random()

        if mode_pick < 0.45:
            dx = rng.randint(-size, size)
            dy = rng.randint(-size // 2, size // 2)
            thick = max(4, size // 2)
            cdraw.line([(cx, cy), (cx + dx, cy + dy)], fill=(15, 10, 35, 130), width=thick + 2)
            cdraw.line([(cx, cy), (cx + dx, cy + dy)], fill=col, width=thick)
        elif mode_pick < 0.78:
            rw = max(5, size // 2)
            rh = max(8, size)
            cdraw.rectangle([cx - rw, cy - rh, cx + rw, cy + rh], fill=col, outline=(20, 12, 40, 140), width=1)
        else:
            r = max(3, size // 3)
            cdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)

    return Image.alpha_composite(bg_img, confetti_layer)


def edit_image_background(image_bytes: bytes, question: str) -> str:
    """Fast local photo designer using rembg + Pillow with any-language auto-detection"""
    from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance
    try:
        from rembg import remove
    except ImportError:
        raise RuntimeError("Run `pip install rembg onnxruntime pillow` in terminal to enable background editing!")

    base_img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    max_dim = 512
    if max(base_img.size) > max_dim:
        base_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    resized_buf = io.BytesIO()
    base_img.save(resized_buf, format="PNG")

    fg_bytes = remove(resized_buf.getvalue())
    if not isinstance(fg_bytes, bytes):
        fg_bytes = bytes(fg_bytes)
    fg = Image.open(io.BytesIO(fg_bytes)).convert("RGBA")
    w, h = fg.size
    q = (question or "").strip()
    q_low = q.lower()

    if "transparent" in q_low or "remove bg" in q_low or ("remove" in q_low and "change" not in q_low and "marchu" not in q_low):
        out_buf = io.BytesIO()
        fg.save(out_buf, format="PNG")
        return base64.b64encode(out_buf.getvalue()).decode("utf-8")

    extracted = _auto_extract_photo_design(q)
    person_name = extracted["person_name"]
    is_celebration = extracted["is_celebration"]
    line1_text = extracted["banner_top_text"] if is_celebration else ""
    line2_text = f"{person_name}!" if person_name else ""

    gradient_sets = [
        [(236, 72, 153), (139, 92, 246), (59, 130, 246)],
        [(244, 63, 94), (251, 146, 60), (168, 85, 247)],
        [(16, 185, 129), (14, 165, 233), (99, 102, 241)],
        [(217, 70, 239), (79, 70, 229), (6, 182, 212)],
    ]
    grad_colors = random.choice(gradient_sets)
    l1_rgb = (255, 223, 0)
    l2_rgb = (56, 189, 248)

    grad_small = Image.new("RGBA", (16, max(16, h // 4)))
    gdraw = ImageDraw.Draw(grad_small, "RGBA")
    gh = grad_small.height
    n_segs = len(grad_colors) - 1
    for y in range(gh):
        t = (y / max(gh, 1)) * n_segs
        seg = min(int(t), n_segs - 1)
        local_t = t - seg
        c_start, c_end = grad_colors[seg], grad_colors[seg + 1]
        r = int(c_start[0] * (1 - local_t) + c_end[0] * local_t)
        g = int(c_start[1] * (1 - local_t) + c_end[1] * local_t)
        b = int(c_start[2] * (1 - local_t) + c_end[2] * local_t)
        gdraw.line([(0, y), (15, y)], fill=(r, g, b, 255))

    bg = grad_small.resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(bg, "RGBA")
    for _ in range(10):
        rad = random.randint(max(14, w // 20), max(36, w // 7))
        cx, cy = random.randint(0, w), random.randint(0, h)
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(255, 255, 255, random.randint(25, 55)))

    if is_celebration:
        bg = _draw_confetti(bg, seed_text=f"{q}_{random.randint(1, 999999)}_{w}_{h}")

    has_banner = bool(line1_text or line2_text)
    top_shift = max(56, int(h * 0.16)) if has_banner else 0

    if has_banner:
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)

        f1_size = max(14, min(w // 22, 28))
        f2_size = max(16, min(w // 18, 32))

        def load_fitted_font(text: str, start_size: int, max_width: int):
            size = start_size
            fnt = ImageFont.load_default()
            while size >= 12:
                try:
                    candidate = ImageFont.truetype("arialbd.ttf", size)
                except Exception:
                    try:
                        candidate = ImageFont.truetype("arial.ttf", size)
                    except Exception:
                        return ImageFont.load_default()
                fnt = candidate
                bbox = odraw.textbbox((0, 0), text, font=fnt)
                if (bbox[2] - bbox[0]) <= max_width:
                    return fnt
                size -= 2
            return fnt

        max_allowed_w = int(w * 0.84)
        font1 = load_fitted_font(line1_text, f1_size, max_allowed_w) if line1_text else None
        font2 = load_fitted_font(line2_text, f2_size, max_allowed_w) if line2_text else None

        lines_info = []
        max_tw = 0
        total_th = 0
        if line1_text and font1:
            b1 = odraw.textbbox((0, 0), line1_text, font=font1)
            w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
            lines_info.append((line1_text, font1, l1_rgb, w1, h1))
            max_tw = max(max_tw, w1)
            total_th += h1
        if line2_text and font2:
            b2 = odraw.textbbox((0, 0), line2_text, font=font2)
            w2, h2 = b2[2] - b2[0], b2[3] - b2[1]
            lines_info.append((line2_text, font2, l2_rgb, w2, h2))
            max_tw = max(max_tw, w2)
            total_th += h2 + (4 if line1_text else 0)

        pad_x, pad_y = 14, 6
        box_w = min(w - 16, max_tw + pad_x * 2)
        box_h = total_th + pad_y * 2
        box_x = max(8, (w - box_w) // 2)
        box_y = 8

        odraw.rounded_rectangle(
            [box_x, box_y, box_x + box_w, box_y + box_h],
            radius=12,
            fill=(18, 12, 42, 210),
            outline=(l1_rgb[0], l1_rgb[1], l1_rgb[2], 245),
            width=2,
        )

        curr_y = box_y + pad_y
        for txt, fnt, col_rgb, lw, lh in lines_info:
            lx = max(10, (w - lw) // 2)
            odraw.text((lx + 2, curr_y + 2), txt, fill=(0, 0, 0, 230), font=fnt)
            odraw.text(
                (lx, curr_y),
                txt,
                fill=(col_rgb[0], col_rgb[1], col_rgb[2], 255),
                font=fnt,
                stroke_width=2,
                stroke_fill=(25, 10, 50, 240),
            )
            curr_y += lh + 4

        bg = Image.alpha_composite(bg, overlay)

    if top_shift > 0:
        shifted_fg = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        max_y = max(0, h - top_shift)
        cropped_fg = fg.crop((0, 0, w, max_y))
        shifted_fg.paste(cropped_fg, (0, top_shift), mask=cropped_fg.split()[3])
        fg_to_use = shifted_fg
    else:
        fg_to_use = fg

    alpha_mask = fg_to_use.split()[3]
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    shadow_layer = Image.new("RGBA", (w, h), (15, 23, 42, 95))
    shadow.paste(shadow_layer, (6, 8), mask=alpha_mask)
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=5))

    fg_enhanced = ImageEnhance.Contrast(fg_to_use).enhance(1.05)
    composed = Image.alpha_composite(bg, shadow)
    final_img = Image.alpha_composite(composed, fg_enhanced)

    out_buf = io.BytesIO()
    final_img.save(out_buf, format="PNG")
    return base64.b64encode(out_buf.getvalue()).decode("utf-8")


def predict_disease_from_symptoms(symptoms_text: str, chat_history: list | None = None) -> str:
    """Preliminary symptom analysis & possible condition estimation (educational only, not a diagnosis)"""
    history_text = "\n".join([f"{m['role']}: {m['content']}" for m in (chat_history or [])[-3:]])
    prompt = f"""
    You are QueryMind AI's Preliminary Health & Symptom Assistant.
    Analyze the user's symptoms and provide a clear, structured preliminary overview.
    Default to English unless the user clearly writes in Telugu script or another requested language.

    Include these clear sections:
1. **Possible Conditions (Preliminary Likelihood)**: List 2-3 likely conditions based on the symptoms with approximate likelihood and brief reasoning.
2. **General Precautions & Self-Care**: Safe, practical everyday care steps (hydration, rest, monitoring temperature).
3. **Recommended Specialist & Tests**: Which doctor specialty and basic checkups may be helpful.
4. **When to Seek Immediate Care**: Urgent warning signs.
5. **Disclaimer**: Clearly note that this is an AI preliminary estimate for awareness only, not a medical diagnosis, and consulting a qualified doctor is essential.

    Recent Context:
    {history_text}

    Symptoms / User Input: {symptoms_text}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=750)


def answer_from_document(doc_text: str, filename: str, question: str) -> str:
    """Answer user questions grounded on an uploaded PDF/CSV/TXT document"""
    prompt = f"""
    You are QueryMind AI. Answer the user's question clearly using the uploaded file '{filename}'.
    Default to English unless the user clearly writes in Telugu script or another requested language.

    Uploaded Document Content:
    {doc_text[:10000]}

    User Question: {question}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=700)


def analyze_question(question: str, schema: str, chat_history: list) -> dict:
    q_clean = (question or "").strip().lower()
    if q_clean in {"hi", "hai", "hello", "hey", "hlo", "good morning", "good afternoon", "good evening"}:
        return {"mode": "chat"}

    history_text = "\n".join([f"{m['role']}: {m['content']}" for m in chat_history[-3:]])
    now = get_ist_now()
    today_str = now.strftime("%A, %B %d, %Y at %I:%M %p IST")
    current_year = now.year

    prompt = f"""
    You are QueryMind AI. Current date and exact local time is {today_str} (Year: {current_year}).
    Do NOT call any external tools. Return ONLY a valid JSON object.

    Database Schema (ONLY use when user explicitly asks about our internal store's customers, products, or orders):
    {schema}

    Recent Chat History:
    {history_text}

    Latest User Question: {question}

    Strict Routing & SQL Rules:
1. "mode": "disease" -> Use when the user asks for disease prediction, symptom checking, or describes physical symptoms/illness in any language.
2. "mode": "web" -> ALWAYS use when asking for cricket scores, live match scores, match results/schedules, images/photos/wallpapers, leaders/officeholders, celebrities, latest news, or live prices. Provide a clean, specific "search_query" (e.g. "today live cricket match scores scorecard") AND a clean English Wikipedia title in "wiki_topic".
3. "mode": "db" -> ONLY use when the user explicitly asks about our internal database tables (customers, products, orders, sales, revenue).
  - CRITICAL JOIN RULE: 'orders' ONLY has (order_id, customer_id, product_id, quantity, order_date). Whenever filtering or selecting product_name, category, or price, you MUST JOIN products ON orders.product_id = products.product_id.
  - Use ILIKE '%keyword%' for text matching and always include a valid FROM clause.
4. "mode": "chat" -> Use for general definitions, coding help, current date/time questions, or greetings in any language.

    Return ONLY valid JSON in one of these exact formats:
- {{"mode": "disease"}}
- {{"mode": "chat"}}
- {{"mode": "web", "search_query": "...", "wiki_topic": "Exact Entity Name"}}
- {{"mode": "db", "sql_query": "SELECT ... FROM ..."}}
    """
    raw = call_groq_safe(prompt, json_mode=True, temperature=0.05, max_tokens=220)
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    return json.loads(match.group(0) if match else raw)


def fix_sql_query(question: str, schema: str, bad_sql: str, db_error: str) -> str:
    """Auto-correct a failed PostgreSQL query using the exact database error message"""
    prompt = f"""
    The following PostgreSQL query failed. Fix it using the exact schema provided.
    Return ONLY a valid JSON object: {{"sql_query": "SELECT ..."}}

    Database Schema:
    {schema}

    User Question: {question}
    Failed SQL: {bad_sql}
    PostgreSQL Error: {db_error}
    """
    raw = call_groq_safe(prompt, json_mode=True, temperature=0.0, max_tokens=220)
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    return json.loads(match.group(0) if match else raw)["sql_query"]


def generate_chat_answer(question: str, chat_history: list) -> str:
    history_text = "\n".join([f"{m['role']}: {m['content']}" for m in chat_history[-3:]])
    today_str = get_ist_now().strftime("%A, %B %d, %Y at %I:%M %p IST")
    q_low = (question or "").lower()
    is_code_or_project = any(
        w in q_low
        for w in [
            "code", "project", "build", "create", "script", "python", "fastapi",
            "streamlit", "sql", "html", "css", "js", "javascript", "api", "app", "folder", "structure"
        ]
    )
    token_limit = 1500 if is_code_or_project else 260

    prompt = f"""
    You are QueryMind AI, a friendly, sharp, and helpful AI assistant.
    Current exact local date, day, and time is: {today_str}.
    If the user asks for the current time, date, or day, state this exact time/date directly and NEVER say you don't have access to a real-time clock.
    IMPORTANT MEDIA RULES:
- You DO have a built-in photo background remover & editor (using rembg + Pillow) and a video editor (trim, mute audio, extract audio).
- If the user asks to edit/change a photo background OR trim/cut/mute/extract audio from a video WITHOUT attaching a file in this message, NEVER pretend you edited a file or write fake download links/placeholders like "[Download trimmed...". Politely ask them to click the '+' button, attach their image or video file, and send their instruction again.

    Formatting & Depth Rules:
- Whenever the user asks to build/create a project, app, backend/frontend system, or software structure: automatically include a clean **Folder Structure** (inside a ```text block) showing the key folders and files (like `main.py`, `models.py`, `routes/`, `frontend/`, `requirements.txt`, etc.), followed by clear code blocks and a brief explanation.
- If the user asks for code, programming help, scripts, SQL, HTML/CSS/JS, or technical implementation: provide a clean, complete, runnable code block with proper markdown fences (e.g. ```python) and a brief, clear explanation. Do NOT cut the response short to 2-4 sentences when code or a project is requested.
- For general chat or simple questions: answer clearly, accurately, and directly in 2-3 short sentences.

    Language Rules (CRITICAL):
- Default to **English** for greetings like "hai", "hi", "hello", "hey" and for standard English inputs. NEVER reply in Hindi for "hai" or English greetings.
- Only reply in Hindi if the user explicitly writes in Hindi or asks in Hindi.
- If the user writes in Telugu script, reply in Telugu script; if they write clearly in Romanized Telugu (like "ela unnav", "enti viseshalu"), reply naturally.

    Recent Chat History:
    {history_text}

    User Question: {question}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=token_limit)


def generate_final_answer(question: str, sql_query: str, db_data: list) -> str:
    prompt = f"""
    You are QueryMind AI. Answer the user's question clearly using ONLY the database results below.
    Default to English unless the user clearly writes in Telugu script or another requested language.
    User Question: {question}
    Executed SQL: {sql_query}
    Database Results: {json.dumps(db_data, default=str)}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=500)


def generate_web_answer(question: str, snippets: str) -> str:
    today_str = get_ist_now().strftime("%A, %B %d, %Y at %I:%M %p IST")
    q_low = (question or "").lower()
    is_image_query = any(w in q_low for w in ["image", "images", "photo", "photos", "picture", "pictures", "wallpaper", "wallpapers", "pic"])
    is_sports_query = any(w in q_low for w in ["cricket", "score", "scores", "match", "ipl", "t20", "odi", "test", "world cup", "vs", "football"])

    if is_image_query:
        prompt = f"""
        You are QueryMind AI. The user asked for images/photos for: "{question}".
        Do NOT suggest websites, apps, or platforms like Pinterest, Unsplash, Pexels, Tenor, GIPHY, or Instagram, and do NOT write tables or search tips.
        Reply in ONE complete, direct sentence stating that the requested images are shown below for preview and download.
        Reply in English by default (or Telugu script if the user wrote in Telugu script).
        """
        return call_groq_safe(prompt, json_mode=False, temperature=0.15, max_tokens=160)

    if is_sports_query:
        prompt = f"""
        You are QueryMind AI. Current exact local date and time is: {today_str}.
        The user is asking for cricket/sports match scores: "{question}".
        CRITICAL RULES:
- NEVER list or recommend external websites or apps (do NOT mention ESPN Cricinfo, Cricbuzz, ICC website, BCCI, BBC Sport, LiveScore, or Twitter/X, and do NOT explain how to read a scorecard).
- Directly extract and display the actual match names, team scores, overs, status, or recent match results found in the Search Results below using clean bullet points or a concise match summary.
- If exact live numbers are not present in the snippets, summarize whatever recent/ongoing match details are available in the snippets directly without recommending external websites.
- Reply in English by default (or Telugu script if the user wrote in Telugu script).

        Search Results:
        {snippets if snippets.strip() else "No live score snippets returned at this moment."}
        """
        return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=550)

    prompt = f"""
    You are QueryMind AI. Current exact local date, day, and time is: {today_str}.
    Answer the user's question clearly and helpfully using the search results below.
    Do NOT suggest external websites or apps; answer the question directly.
    Reply in English by default (or Telugu script if the user wrote in Telugu script).

    User Question: {question}
    Search Results:
    {snippets if snippets.strip() else "No live snippets returned; provide the best factual overview directly."}
    """
    return call_groq_safe(prompt, json_mode=False, temperature=0.2, max_tokens=450)