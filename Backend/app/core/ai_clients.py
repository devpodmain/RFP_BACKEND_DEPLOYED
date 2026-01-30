import os
import json
import httpx
import re
from dotenv import load_dotenv
import google.generativeai as genai
from typing import List, Dict
import anyio

load_dotenv()

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "models/gemini-2.0-flash-lite")

genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
model = genai.GenerativeModel(model_name=GEMINI_MODEL)

PROMPT = """
You are an expert in analyzing RFP documents.
Extract all meaningful questions from this PDF document.
In addition to listed questions, extract any fill-in-the-blank fields or form/table entries that require vendor input. Treat these as questions.

Return them as:
{
  "section": "Section Title or Page Number",
  "question": "What is your company name?",
  "context": "Section 3.1 Responder Information"
}

Return the result as JSON in the following format:

[
  {
    "section": "Section Title",
    "question": "The question",
    "context": "Short context (optional)"
  }
]

Respond with JSON only. Do not include markdown or explanations.
"""

def _parse_gemini_json(text: str) -> List[Dict]:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    return json.loads(cleaned)

def extract_questions_from_pdf_bytes(pdf_bytes: bytes) -> List[Dict]:
    """
    Preferred: use this for private storage files (no HTTP).
    """
    try:
        result = model.generate_content(
            contents=[
                {"mime_type": "application/pdf", "data": pdf_bytes},
                PROMPT
            ]
        )
        return _safe_json(result.text)
    except Exception as e:
        print("❌ Gemini Extraction Error:", e)
        raise RuntimeError("Gemini Flash failed to extract questions.")

def extract_questions_from_pdf_url(file_url: str) -> List[Dict]:
    """
    Fallback for legacy rows where file_url is a public HTTP URL.
    """
    try:
        response = httpx.get(file_url)
        response.raise_for_status()
        pdf_bytes = response.content
    except Exception as e:
        raise RuntimeError(f"Failed to download PDF: {e}")

    return extract_questions_from_pdf_bytes(pdf_bytes)

def _safe_json(text: str) -> List[Dict]:
    try:
        print("\n🧠 Gemini raw output:\n", text)
        return _parse_gemini_json(text)
    except Exception as e:
        print("❌ JSON parsing failed:", e)
        print("⚠️ Full model response was:\n", text)
        raise RuntimeError("Gemini gave invalid JSON. Check model output.")

# ✅ Async-compatible Gemini answer generator (unchanged)
async def get_gemini_response(prompt: str) -> str:
    try:
        def sync_generate():
            response = model.generate_content(prompt)
            return response.text.strip()
        return await anyio.to_thread.run_sync(sync_generate)
    except Exception as e:
        print("Gemini Error:", e)
        raise RuntimeError("Gemini generation failed")

# app/core/ai_clients.py
import json

def gemini_json(system: str, schema: dict, payload: dict):
    """
    Call Gemini 2.0 Flash-Lite with instructions to return ONLY valid JSON.
    Implement with your existing client. This is a stub.
    """
    prompt = f"""{system}

Return ONLY valid JSON conforming to this schema:
{json.dumps(schema)}

INPUT:
{json.dumps(payload) }
"""
    # text = gemini_client.generate_text(prompt, json_mode=True)  # your actual call
    # parsed = json.loads(text)  # plus optional schema validation
    # return parsed
    raise NotImplementedError  # replace with your real implementation
