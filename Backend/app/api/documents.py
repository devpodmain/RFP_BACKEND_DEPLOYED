# api/documents.py
from fastapi import APIRouter, UploadFile, File, HTTPException, Depends
from app.core.auth_utils import get_current_user, User
from app.core.storage import storage_upload, DOCS_BUCKET
from app.core import config
import uuid, mimetypes
from datetime import datetime

router = APIRouter(tags=["Documents"])

@router.post("/upload")
async def upload_document(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    if not (file.filename.endswith(".pdf") or file.filename.endswith(".docx")):
        raise HTTPException(status_code=400, detail="Only PDF and DOCX files are allowed.")

    user_id = user.id
    unique_name = f"{uuid.uuid4()}_{file.filename}"
    storage_path = f"{user_id}/{unique_name}"

    data = await file.read()
    ctype = ("application/pdf" if file.filename.endswith(".pdf")
             else "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    ctype = ctype or mimetypes.guess_type(file.filename)[0] or "application/octet-stream"

    stored = storage_upload(DOCS_BUCKET, storage_path, data, ctype)  # -> "documents/<uid>/<file>"

    # Save storage path in DB
    row = {
        "user_id": user_id,
        "filename": file.filename,
        "file_url": stored,  # store canonical storage path (NOT public URL)
        "uploaded_at": datetime.utcnow().isoformat(),
    }
    res = config.supabase_client.table("documents").insert(row).execute()
    if not res.data:
        raise HTTPException(status_code=500, detail="DB Insert Error or No Data Returned")

    return {
        "filename": file.filename,
        "url": stored,            # legacy key (don’t rely on it being public)
        "storage_path": stored,   # canonical going forward
        "message": "File uploaded and metadata saved successfully!",
        "document_id": res.data[0]["id"],
    }
