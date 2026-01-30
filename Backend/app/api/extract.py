# api/extract.py
import hashlib
from fastapi import APIRouter, HTTPException, Depends
from app.core.config import supabase_client
from app.core.auth_utils import get_current_user, User
from app.core.storage import storage_download
from app.core.ai_clients import extract_questions_from_pdf_bytes

router = APIRouter()

def generate_question_hash(question_text: str) -> str:
    return hashlib.sha256(question_text.strip().lower().encode()).hexdigest()

@router.post("/documents/{document_id}/extract")
async def extract_document(document_id: int, user: User = Depends(get_current_user)):
    # Ensure the document belongs to this user & get storage path
    doc = (supabase_client.table("documents")
           .select("id, file_url, user_id")
           .eq("id", document_id)
           .eq("user_id", user.id)
           .single()
           .execute()).data
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found or not accessible")

    storage_ref = doc["file_url"]  # "documents/<uid>/<file>"
    if "/" not in storage_ref:
        raise HTTPException(status_code=400, detail="Invalid storage path")
    bucket, path = storage_ref.split("/", 1)

    try:
        pdf_bytes = storage_download(bucket, path)  # <- service role read
        questions = extract_questions_from_pdf_bytes(pdf_bytes)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read/process PDF: {e}")

    inserted_count = 0
    for q in questions:
        q_text = (q.get("question") or "").strip()
        if not q_text:
            continue
        q_hash = generate_question_hash(q_text)
        exists = (supabase_client.table("questions")
                  .select("id")
                  .eq("document_id", document_id)
                  .eq("hash", q_hash)
                  .execute()).data
        if exists:
            continue
        supabase_client.table("questions").insert({
            "document_id": document_id,
            "question": q_text,
            "section": q.get("section"),
            "context": q.get("context"),
            "hash": q_hash,
            "user_id": user.id,
        }).execute()
        inserted_count += 1

    return {
        "status": "success",
        "message": "Questions extracted and stored successfully",
        "document_id": document_id,
        "inserted_count": inserted_count,
        "total_detected": len(questions),
    }
