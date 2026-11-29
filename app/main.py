import io
import os
import re
import csv
import base64
import tempfile
import subprocess
from fastapi import FastAPI, HTTPException, UploadFile, File, Form
from pydantic import BaseModel
from app.database import get_db_schema, execute_safe_query
from app.llm_service import (
    is_safe_select_sql,
    analyze_question,
    fix_sql_query,
    generate_chat_answer,
    generate_final_answer,
    generate_web_answer,
    predict_disease_from_symptoms,
    search_internet,
    regenerate_web_images,
    transcribe_audio_file,
    analyze_uploaded_image,
    answer_from_document,
    edit_image_background,
)

app = FastAPI(title="QueryMind AI - NL-to-SQL, Vision, Web, Voice & Health Assistant")


class ChatRequest(BaseModel):
    question: str
    history: list = []


class RegenerateImagesRequest(BaseModel):
    query: str
    exclude_urls: list = []


def _should_edit_image(question: str) -> bool:
    q = question.strip().lower()
    if not q:
        return False
    bg_keywords = [
        "background", "bg ", "bg?", "remove bg", "marchu", "marchandi",
        "transparent", "birthday", "bday", "wish", "gradient", "studio", "change bg",
        "regenerate", "colourful", "colorful", "edit", "new style", "inko",
        "white", "black", "blue", "red", "green", "yellow", "pink",
        "purple", "orange", "grey", "gray", "passport", "name", "peru"
    ]
    if any(k in q for k in bg_keywords):
        return True
    words = q.split()
    if 1 <= len(words) <= 2 and "?" not in q:
        return True
    return False


def _get_ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def process_basic_video_edit(video_bytes: bytes, filename: str, question: str) -> dict:
    """Fast lightweight video editor using FFmpeg: Trim, Mute Audio, and Extract Audio"""
    q_low = (question or "").lower()
    ext = os.path.splitext(filename)[1].lower() or ".mp4"
    ffmpeg_cmd = _get_ffmpeg_exe()

    in_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    in_tmp.write(video_bytes)
    in_tmp.close()

    out_tmp_path = None

    try:
        # 1. Extract Audio (MP3)
        if any(k in q_low for k in ["extract audio", "only audio", "mp3", "audio extract", "sound track"]):
            out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
            out_tmp_path = out_tmp.name
            out_tmp.close()

            cmd = [
                ffmpeg_cmd, "-y",
                "-i", in_tmp.name,
                "-vn",
                "-acodec", "libmp3lame",
                "-q:a", "4",
                out_tmp_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if proc.returncode != 0 or not os.path.exists(out_tmp_path) or os.path.getsize(out_tmp_path) == 0:
                return {"answer": "ఈ వీడియో నుండి ఆడియోను వేరు చేయలేకపోయాను (వీడియోలో ఆడియో ట్రాక్ లేకపోవచ్చు)."}

            with open(out_tmp_path, "rb") as f:
                audio_b64 = base64.b64encode(f.read()).decode("utf-8")
            return {
                "answer": "🎵 వీడియో నుండి ఆడియోను వేరు చేశాను! కింద ప్లే చేసి MP3 డౌన్‌లోడ్ చేసుకోవచ్చు.",
                "edited_audio_b64": audio_b64,
            }

        # 2. Mute Audio
        if any(k in q_low for k in ["mute", "remove audio", "remove sound", "no sound", "silent", "sound remove"]):
            out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
            out_tmp_path = out_tmp.name
            out_tmp.close()

            cmd = [
                ffmpeg_cmd, "-y",
                "-i", in_tmp.name,
                "-an",
                "-c:v", "copy",
                out_tmp_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if proc.returncode != 0 or not os.path.exists(out_tmp_path) or os.path.getsize(out_tmp_path) == 0:
                cmd_reencode = [
                    ffmpeg_cmd, "-y",
                    "-i", in_tmp.name,
                    "-an",
                    "-c:v", "libx264",
                    "-preset", "fast",
                    "-crf", "23",
                    out_tmp_path,
                ]
                proc = subprocess.run(cmd_reencode, capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    raise RuntimeError(f"FFmpeg mute failed: {proc.stderr[-300:]}")

            with open(out_tmp_path, "rb") as f:
                vid_b64 = base64.b64encode(f.read()).decode("utf-8")
            return {
                "answer": "🔇 వీడియోలోని సౌండ్ మ్యూట్ చేశాను! కింద ప్రివ్యూ చూసి డౌన్‌లోడ్ చేసుకోవచ్చు.",
                "edited_video_b64": vid_b64,
            }

        # 3. Trim / Cut Video (e.g., "trim 0 to 10" or default first 10s)
        nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", q_low)]
        if len(nums) >= 2:
            start_t = max(0.0, nums[0])
            end_t = max(start_t + 0.5, nums[1])
            duration_arg = ["-to", str(end_t)]
            label = f"**{start_t:.1f}s నుండి {end_t:.1f}s**"
        elif len(nums) == 1:
            start_t = 0.0
            end_t = max(0.5, nums[0])
            duration_arg = ["-t", str(end_t)]
            label = f"**0.0s నుండి {end_t:.1f}s**"
        else:
            start_t = 0.0
            end_t = 10.0
            duration_arg = ["-t", "10.0"]
            label = "**0.0s నుండి 10.0s**"

        out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
        out_tmp_path = out_tmp.name
        out_tmp.close()

        cmd = [
            ffmpeg_cmd, "-y",
            "-ss", str(start_t),
            "-i", in_tmp.name,
            *duration_arg,
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-c:a", "aac",
            out_tmp_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not os.path.exists(out_tmp_path) or os.path.getsize(out_tmp_path) == 0:
            raise RuntimeError(f"FFmpeg trim failed: {proc.stderr[-300:]}")

        with open(out_tmp_path, "rb") as f:
            vid_b64 = base64.b64encode(f.read()).decode("utf-8")

        return {
            "answer": f"✂️ వీడియోను {label} వరకు ట్రిమ్ చేశాను! కింద ప్రివ్యూ చూసి డౌన్‌లోడ్ చేసుకోవచ్చు.",
            "edited_video_b64": vid_b64,
        }
    finally:
        for p in (in_tmp.name, out_tmp_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


@app.get("/")
def health_check():
    return {"status": "running", "app": "QueryMind AI"}


@app.post("/transcribe")
async def transcribe_endpoint(file: UploadFile = File(...)):
    try:
        audio_bytes = await file.read()
        text = transcribe_audio_file(audio_bytes, file.filename or "voice.wav")
        return {"text": text}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")


@app.post("/regenerate-images")
def regenerate_images_endpoint(req: RegenerateImagesRequest):
    try:
        images = regenerate_web_images(req.query, req.exclude_urls)
        return {"images": images}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Image regeneration failed: {str(e)}")


@app.post("/analyze-file")
async def analyze_file_endpoint(
    file: UploadFile = File(...),
    question: str = Form("Analyze this file in detail."),
):
    try:
        file_bytes = await file.read()
        filename = (file.filename or "upload").lower()
        content_type = (file.content_type or "").lower()

        if content_type.startswith("image/") or filename.endswith((".png", ".jpg", ".jpeg", ".webp")):
            if _should_edit_image(question):
                edited_b64 = edit_image_background(file_bytes, question)
                return {
                    "answer": "✨ QueryMind AI కొత్త బ్యాక్‌గ్రౌండ్ డిజైన్ చేసి మీ ఫోటోను సిద్ధం చేసింది! కింద ప్రివ్యూ చూసి డౌన్‌లోడ్ చేసుకోవచ్చు.",
                    "edited_image_b64": edited_b64,
                }
            answer = analyze_uploaded_image(file_bytes, content_type or "image/jpeg", question)
            return {"answer": answer}

        if content_type.startswith("video/") or filename.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm")):
            return process_basic_video_edit(file_bytes, file.filename or "video.mp4", question)

        if filename.endswith(".pdf") or content_type == "application/pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                raise HTTPException(status_code=500, detail="Run `pip install pypdf` in terminal to enable PDF reading.")
            reader = PdfReader(io.BytesIO(file_bytes))
            pages_text = [page.extract_text() or "" for page in reader.pages]
            doc_text = "\n".join(pages_text).strip()
            if not doc_text:
                return {"answer": "No readable text found inside this PDF (it might be a scanned image PDF)."}
            answer = answer_from_document(doc_text, file.filename or "document.pdf", question)
            return {"answer": answer}

        if filename.endswith(".csv") or content_type == "text/csv":
            decoded = file_bytes.decode("utf-8", errors="ignore")
            reader = csv.reader(io.StringIO(decoded))
            rows = list(reader)
            preview = "\n".join([", ".join(r) for r in rows[:100]])
            answer = answer_from_document(preview, file.filename or "data.csv", question)
            return {"answer": answer}

        decoded_text = file_bytes.decode("utf-8", errors="ignore")
        answer = answer_from_document(decoded_text, file.filename or "file.txt", question)
        return {"answer": answer}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"File analysis failed: {str(e)}")


@app.post("/chat")
def chat_endpoint(req: ChatRequest):
    try:
        raw_q = req.question.strip()
        forced_disease = raw_q.startswith("[Disease Prediction]")
        clean_q = raw_q.replace("[Disease Prediction]", "", 1).strip() if forced_disease else raw_q

        if forced_disease:
            answer = predict_disease_from_symptoms(clean_q, req.history)
            return {
                "answer": answer,
                "sql_used": None,
                "raw_data": None,
                "web_images": [],
            }

        schema = get_db_schema()
        decision = analyze_question(clean_q, schema, req.history)
        mode = decision.get("mode", "chat")

        if mode == "disease":
            answer = predict_disease_from_symptoms(clean_q, req.history)
            return {
                "answer": answer,
                "sql_used": None,
                "raw_data": None,
                "web_images": [],
            }

        if mode == "db":
            sql_query = decision.get("sql_query", "")
            is_ok, safe_sql_or_reason = is_safe_select_sql(sql_query)
            if not is_ok:
                return {
                    "answer": f"Blocked unsafe SQL query: {safe_sql_or_reason}",
                    "sql_used": sql_query,
                    "raw_data": [],
                    "web_images": [],
                }
            sql_query = safe_sql_or_reason

            try:
                rows = execute_safe_query(sql_query)
            except Exception as first_err:
                fixed_sql = fix_sql_query(clean_q, schema, sql_query, str(first_err))
                is_fixed_ok, safe_fixed_or_reason = is_safe_select_sql(fixed_sql)
                if not is_fixed_ok:
                    return {
                        "answer": f"Blocked unsafe SQL query after retry: {safe_fixed_or_reason}",
                        "sql_used": fixed_sql,
                        "raw_data": [],
                        "web_images": [],
                    }
                sql_query = safe_fixed_or_reason
                rows = execute_safe_query(sql_query)

            answer = generate_final_answer(clean_q, sql_query, rows)
            return {
                "answer": answer,
                "sql_used": sql_query,
                "raw_data": rows,
                "web_images": [],
            }

        if mode == "web":
            search_q = decision.get("search_query", clean_q)
            wiki_topic = decision.get("wiki_topic", "")
            web_data = search_internet(search_q, wiki_topic)
            answer = generate_web_answer(clean_q, web_data["snippets"])
            return {
                "answer": answer,
                "sql_used": None,
                "raw_data": None,
                "web_images": web_data["images"],
            }

        answer = generate_chat_answer(clean_q, req.history)
        return {
            "answer": answer,
            "sql_used": None,
            "raw_data": None,
            "web_images": [],
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))