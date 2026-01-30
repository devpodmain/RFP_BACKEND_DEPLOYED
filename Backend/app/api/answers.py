from fastapi import APIRouter, HTTPException, Depends
from app.core.ai_clients import get_gemini_response
from app.core.config import supabase_client
from itertools import islice
from app.core.auth_utils import get_current_user, User

# paced runner
from app.api.answers_utils import generate_answers_safely

import os
import re
from typing import List, Dict, Any

router = APIRouter(prefix="/answers", tags=["Answers"])

# ---- knobs (override via env if you want) ----
SAFE_RPM = int(os.getenv("ANSWERS_SAFE_RPM", "20"))         # calls/minute to provider
PARALLELISM = int(os.getenv("ANSWERS_PARALLELISM", "3"))    # concurrent in-flight calls
BATCH_SIZE = int(os.getenv("ANSWERS_BATCH_SIZE", "3"))      # Qs per LLM call
POST_BATCH_PAUSE_SEC = float(os.getenv("ANSWERS_POST_PAUSE_SEC", "0"))

# ---------------------------
# Heuristics: target lengths
# ---------------------------
SHORT_HINT = re.compile(r'\b(short|brief|two\s*lines|2\s*lines|50\s*words|summary)\b', re.I)
LONG_HINT  = re.compile(r'\b(detail|elaborate|explain|describe|comprehensive)\b', re.I)

def target_len_for(qtext: str) -> str:
    t = qtext.lower()
    if SHORT_HINT.search(t):
        return "short"
    if LONG_HINT.search(t):
        return "long"
    # slightly longer for common “method/plan/security/compliance” asks
    if re.search(r'\b(methodolog|approach|plan|process|security|compliance|sla|training)\b', t):
        return "medium"
    return "short"

# ---------------------------
# Prompt builder (batched)
# ---------------------------
def build_batched_prompt(questions: list, profile: dict, user_context: str) -> str:
    """Use profile + free-text context to fill specifics. Length is guided per-question."""
    profile_info = "\n".join(
        [f"{k.replace('_', ' ').title()}: {v}" for k, v in profile.items() if isinstance(v, str) and v]
    )
    context_block = f"\nUser-Provided Context:\n{user_context.strip()}\n" if user_context and user_context.strip() else ""

    # Per-question guidance
    lines = []
    for i, q in enumerate(questions, start=1):
        qtext = (q.get('question') or '').strip()
        tlen = target_len_for(qtext)
        if tlen == "short":
            hint = "≤2 lines. Specific, no filler."
        elif tlen == "medium":
            hint = "3–5 lines. Specific and ordered."
        else:
            hint = "5–7 lines. Structured, crisp sentences."
        lines.append(f"{i}. {qtext}  [TARGET: {tlen.upper()} | HINT: {hint}]")
    question_block = "\n".join(lines)

    return f"""
You are drafting professional RFP responses. Use the Company Profile and any User-Provided Context to fill specifics
(dates, deliverables, locations, certifications). If something is unknown, DO NOT ask the reader to update it;
instead use a neutral placeholder like "(per client schedule)". Keep language precise and factual.

Company Profile:
{profile_info}
{context_block}
Questions (each line has a TARGET and HINT to guide verbosity):
{question_block}

Respond EXACTLY as a numbered list where each number matches the question number.
Allow multi-line answers if needed, but keep within the indicated length guidance.

Example output format:
1. <Answer possibly spanning multiple lines>
2. <Answer>
3. <Answer>
""".strip()

def batch_questions(questions, size):
    it = iter(questions)
    while True:
        batch = list(islice(it, size))
        if not batch:
            break
        yield batch

# ---------------------------
# Block-aware parser
# ---------------------------
_BLOCK_SPLIT = re.compile(r'^\s*(\d+)[\.\)\-]\s*', re.M)

def parse_numbered_answers(text: str) -> Dict[int, str]:
    """
    Splits on numbered headings and captures multi-line blocks until the next number.
    Returns dict with 0-based indexes.
    """
    out: Dict[int, str] = {}
    if not text:
        return out
    matches = list(_BLOCK_SPLIT.finditer(text))
    if not matches:
        # fallback: single blob → put as answer to Q0
        blob = text.strip()
        if blob:
            out[0] = blob
        return out
    for i, m in enumerate(matches):
        start = m.end()
        idx = int(m.group(1)) - 1
        end = matches[i+1].start() if i+1 < len(matches) else len(text)
        block = text[start:end].strip()
        if block:
            # normalize line breaks a bit
            block = re.sub(r'[ \t]+\n', '\n', block)
            out[idx] = block
    return out

# ---------------------------
# One-by-one retry for misses
# ---------------------------
async def retry_missing_individuals(missed: List[Dict[str, Any]], profile: dict, user_context: str):
    retried: Dict[int, str] = {}
    profile_info = "\n".join(
        [f"{k.replace('_', ' ').title()}: {v}" for k, v in profile.items() if isinstance(v, str) and v]
    )
    context_block = f"\nUser-Provided Context:\n{user_context.strip()}\n" if user_context and user_context.strip() else ""
    for q in missed:
        qid = q['id']
        qtext = (q.get('question') or '').strip()
        tlen = target_len_for(qtext)
        if tlen == "short":
            hint = "Answer in ≤2 lines. Prefer specifics."
        elif tlen == "medium":
            hint = "Answer in 3–5 lines. Be specific."
        else:
            hint = "Answer in 5–7 lines. Structured."
        prompt = f"""
You are drafting an RFP response. Use the Company Profile and any User-Provided Context to fill specifics.
If something is unknown, DO NOT say "update yourself"; use a neutral placeholder like "(per client schedule)".

Company Profile:
{profile_info}
{context_block}
Question:
{qtext}
Guidance: {hint}

Answer:
1. 
""".strip()
        try:
            ans = await get_gemini_response(prompt)
            ans = (ans or "").strip()
            # Accept the whole output as the final answer for this single retry
            retried[qid] = ans if ans else "⚠️ No answer generated."
        except Exception as e:
            print("[answers] Retry error:", e)
            retried[qid] = "⚠️ Failed to generate answer."
    return retried

@router.post("/generate/{document_id}")
async def generate_answers(document_id: int, user: User = Depends(get_current_user)):
    # 1) Ensure doc belongs to user
    dres = supabase_client.table("documents") \
        .select("id,user_id").eq("id", document_id).eq("user_id", user.id) \
        .limit(1).execute()
    if not dres.data:
        raise HTTPException(status_code=404, detail="Document not found or not accessible.")

    # 2) Profile for this user
    profile_res = supabase_client.table("user_profiles") \
        .select("*").eq("user_id", user.id).limit(1).execute()
    if not profile_res.data:
        raise HTTPException(status_code=404, detail="No user profile found.")
    profile = profile_res.data[0]

    # 3) Questions for this doc
    qres = supabase_client.table("questions") \
        .select("*").eq("document_id", document_id).eq("user_id", user.id) \
        .order("id").execute()
    questions: List[Dict[str, Any]] = qres.data or []
    if not questions:
        raise HTTPException(status_code=404, detail="No questions found for this document.")

    # 3.5) Pull user free-text context (from preanswer_context)
    ctx_res = supabase_client.table("preanswer_context") \
        .select("context_text") \
        .eq("document_id", document_id) \
        .eq("user_id", user.id) \
        .limit(1).execute()
    user_context = (ctx_res.data[0]["context_text"] if ctx_res.data else "").strip()

    # 4) Prepare paced jobs (one provider call per batch)
    groups: List[List[Dict[str, Any]]] = list(batch_questions(questions, BATCH_SIZE))
    jobs = [{"prompt": build_batched_prompt(group, profile, user_context), "group": group} for group in groups]

    async def llm_fn(prompt: str) -> str:
        return await get_gemini_response(prompt)

    # 5) Run safely within RPM
    job_results = await generate_answers_safely(
        jobs,
        safe_rpm=SAFE_RPM,
        parallelism=PARALLELISM,
        post_batch_pause_sec=POST_BATCH_PAUSE_SEC,
        llm_fn=llm_fn,
    )

    # 6) Expand back to per-question answers and persist
    all_rows_to_insert: List[Dict[str, Any]] = []
    results_payload: List[Dict[str, Any]] = []

    missed_for_retry: List[Dict[str, Any]] = []

    for job in job_results:
        group: List[Dict[str, Any]] = job["group"]
        if job.get("status") == "ok":
            parsed = parse_numbered_answers(job.get("answer", "") or "")
        else:
            parsed = {}

        # dev visibility: mismatches
        expected = len(group)
        got = len(parsed)
        if got != expected:
            print(f"[answers] count mismatch: expected {expected}, got {got}")

        for local_idx, q in enumerate(group):
            text = parsed.get(local_idx, "").strip()
            if not text:
                missed_for_retry.append(q)
                text = "⚠️ Failed to generate answer."

            all_rows_to_insert.append({
                "user_id": user.id,
                "document_id": document_id,
                "question_id": q["id"],
                "answer": text
            })
            results_payload.append({
                "question_id": q["id"],
                "question": q["question"],
                "answer": text
            })

    # 6.5) Retry any missed questions individually
    if missed_for_retry:
        print(f"[answers] retrying individually for {len(missed_for_retry)} questions…")
        retried = await retry_missing_individuals(missed_for_retry, profile, user_context)
        # merge into payload + rows
        retried_ids = set(retried.keys())
        for item in results_payload:
            if item["question_id"] in retried_ids and (not item["answer"] or item["answer"].startswith("⚠️")):
                item["answer"] = retried[item["question_id"]]
        for row in all_rows_to_insert:
            if row["question_id"] in retried_ids and (not row["answer"] or row["answer"].startswith("⚠️")):
                row["answer"] = retried[row["question_id"]]

    # 7) Insert (bulk)
    try:
        if all_rows_to_insert:
            supabase_client.table("answers").insert(all_rows_to_insert).execute()
    except Exception as e:
        # Log but still return payload (frontend can show answers even if insert had issues)
        print("Bulk insert error:", e)

    return {
        "status": "success",
        "document_id": document_id,
        "total_answers": len(results_payload),
        "answers": results_payload
    }
