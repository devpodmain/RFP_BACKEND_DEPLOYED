# app/api/preanswer.py
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app.core.auth_utils import get_current_user, User
from app.core.config import supabase_client
from app.core.ai_clients import get_gemini_response
import json

router = APIRouter(prefix="/preanswer", tags=["Pre-Answer"])

class GuideReq(BaseModel):
    document_id: int  # keep int since FE is posting 78 etc.

def _json_only_prompt(system: str, schema: dict, payload: dict) -> str:
    return f"""{system}

Return ONLY valid JSON that conforms to this schema:
{json.dumps(schema, ensure_ascii=False)}

INPUT:
{json.dumps(payload, ensure_ascii=False)}
"""

@router.post("/guide")
async def build_info_checkpoint_guide(req: GuideReq, user: User = Depends(get_current_user)):
    # 1) verify doc ownership (int id)
    dres = supabase_client.table("documents") \
        .select("id,user_id") \
        .eq("id", req.document_id) \
        .eq("user_id", user.id) \
        .limit(1).execute()
    if not dres.data:
        raise HTTPException(404, "Document not found or not accessible.")

    # 2) load extracted QUESTIONS (DB only)
    qres = supabase_client.table("questions") \
        .select("id,question") \
        .eq("document_id", req.document_id) \
        .eq("user_id", user.id) \
        .order("id").execute()
    questions = qres.data or []
    if not questions:
        raise HTTPException(400, "No questions extracted yet for this document.")

    qs_payload = [{"id": q["id"], "text": (q["question"] or "")[:300]} for q in questions][:400]

    # 3) load PROFILE same as answers.py
    profile_res = supabase_client.table("user_profiles") \
        .select("*").eq("user_id", user.id).limit(1).execute()
    if not profile_res.data:
        raise HTTPException(404, "No user profile found.")
    profile = profile_res.data[0]

    # 4) ONE Gemini call → strict JSON guide
# --- inside /preanswer/guide before calling get_gemini_response ---

    system = (
    "You assist an RFP system. Using ONLY: (A) the extracted RFP questions, "
    "(B) the company's known profile, and (C) optional prior user_context, produce a STRICT JSON object.\n"
    "Goals: (1) Summarize what this RFP is about, (2) List details we already have, "
    "(3) Identify only the essential missing details needed to generate accurate answers, "
    "(4) Provide a friendly prompt the user can follow.\n"
    "Be specific and practical. Prefer concrete field names and examples.\n"
    "Do NOT invent facts beyond inputs. Keep bullets short (<= 15 words).\n"
    )

    schema = {
    "type": "object",
    "properties": {
        "about_summary": {"type": "string"},  # 2-5 sentences summary
        "known_details": {
        "type": "array",
        "items": {"type": "string"}
        },
        "missing_details": {
        "type": "array",
        "items": {"type": "object",
            "properties": {
            "field": {"type": "string"},          # e.g., "period_of_performance"
            "why_needed": {"type": "string"},     # 1 short sentence
            "example": {"type": "string"}         # e.g., "Start: 2025-10-01, End: 2026-09-30"
            },
            "required": ["field", "why_needed", "example"],
            "additionalProperties": False
        }
        },
        "suggested_user_prompt": {"type": "string"}  # 1-2 sentences, friendly
    },
    "required": ["about_summary","known_details","missing_details","suggested_user_prompt"],
    "additionalProperties": False
    }

    payload = {
    "questions": qs_payload,
    "profile": profile,
    # if you re-enabled context read, include it; otherwise omit this line
    # "user_context": user_context
    }

    prompt = f"""Return ONLY valid JSON conforming to this schema:
    {json.dumps(schema, ensure_ascii=False)}

    INPUT:
    {json.dumps(payload, ensure_ascii=False)}

    Guidance:
    - 'missing_details' should include items like: period_of_performance, submission_deadline, budget_range, delivery_location,
    compliance/certifications, contact info, staffing plan, hosting/SLA, data migration, payment terms.
    - Each missing item must include a crisp example value users can copy/paste.
    """
    text = await get_gemini_response(prompt)


    # tolerant JSON parse
    try:
        start, end = text.find("{"), text.rfind("}")
        data = json.loads(text[start:end+1] if start != -1 and end != -1 else text)
    except Exception:
        data = {
            "about_summary": "Unable to summarize from model output.",
            "known_details": [],
            "missing_details": ["Please provide a brief project summary and key dates."],
            "suggested_user_prompt": "Add project title, 2–3 lines on scope, key dates, delivery location, budget, certifications."
        }

    return {"document_id": req.document_id, "guide": data}
