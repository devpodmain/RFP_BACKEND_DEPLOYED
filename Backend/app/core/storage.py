# core/storage.py
from fastapi import HTTPException, status
from app.core.config import supabase_client

DOCS_BUCKET = "documents"
FINAL_BUCKET = "final_documents"

def storage_upload(bucket: str, path: str, data: bytes, content_type: str) -> str:
    try:
        # Use correct header names & string values
        supabase_client.storage.from_(bucket).upload(
            path=path,
            file=data,
            file_options={
                "content-type": content_type,  # e.g., application/pdf
                "x-upsert": "true",           # must be a string, not bool
            },
        )
        return f"{bucket}/{path}"
    except Exception as e:
        # Surface the real storage error
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"Supabase storage upload failed: {str(e)}")

def storage_download(bucket: str, path: str) -> bytes:
    try:
        return supabase_client.storage.from_(bucket).download(path)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Supabase storage download failed: {str(e)}")

def create_signed_url(bucket: str, path: str, expires_in: int = 900) -> str:
    # 900 seconds = 15 minutes (tune per your needs)
    res = supabase_client.storage.from_(bucket).create_signed_url(path, expires_in)
    url = (res or {}).get("signedURL") or (res or {}).get("signed_url")
    if not url:
        raise HTTPException(status_code=500, detail="Failed to create signed URL")
    return url

def ensure_user_owns_document(document_id: int, user_id: str) -> dict:
    """
    Make sure the row exists and belongs to the user.
    """
    res = supabase_client.table("documents") \
        .select("*") \
        .eq("id", document_id) \
        .eq("user_id", user_id) \
        .limit(1) \
        .execute()
    rows = res.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Document not found or not accessible")
    return rows[0]
