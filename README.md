# 🧠 QueryMind AI

**QueryMind AI** is a lightweight, multi-modal AI assistant built with **FastAPI**, **Streamlit**, **Groq LLMs**, and **PostgreSQL**. It combines natural language database querying, vision-based document/image analysis, AI photo background design, FFmpeg video editing, live web search, voice interaction, and preliminary symptom guidance in a clean, Gemini-inspired interface.

---

## ✨ Key Features

- **🗄️ Natural Language to SQL (PostgreSQL):** Converts plain-English questions into safe, read-only `SELECT` queries with automatic error self-correction and product card previews.
- **🌐 Live Web & Image Search:** Fetches real-time web snippets, sports scores, and downloadable images with one-click image regeneration.
- **🖼️ AI Photo Background Editor:** Removes backgrounds locally using `rembg` and generates custom celebration/gradient designs with auto-detected names via `Pillow`.
- **🎬 Lightweight Video & Audio Editor:** Trim video clips (`trim 0 to 10`), mute audio tracks (`mute audio`), or extract MP3 audio (`extract audio`) using `FFmpeg`.
- **📄 Vision, OCR & Document Q&A:** Extracts text from images (`RapidOCR`), PDFs (`pypdf`), CSVs, and TXT files to answer user questions.
- **🎙️ Voice Input & Text-to-Speech:** Transcribes voice prompts using Groq Whisper (`whisper-large-v3-turbo`) and reads answers aloud with `gTTS`.
- **🩺 Preliminary Health & Symptom Assistant:** Provides structured educational insights, precautions, and specialist recommendations based on user symptoms.
- **💬 Session & Profile Management:** Multi-session chat history, local user profile login, and one-click Markdown (`.md`) chat export.

---

## 📁 Project Structure

```text
QueryMind-AI/
├── app/
│   ├── __init__.py
│   ├── database.py        # PostgreSQL schema inspection & read-only SQL execution
│   ├── llm_service.py     # Groq routing, SQL generation, OCR, rembg & web search
│   └── main.py            # FastAPI endpoints (/chat, /analyze-file, /transcribe)
├── .streamlit/
│   └── config.toml        # Streamlit theme & UI settings
├── frontend.py            # Gemini-inspired Streamlit chat interface
├── seed_data.py           # Sample PostgreSQL database seeding script
├── requirements.txt       # Python dependencies
└── README.md
