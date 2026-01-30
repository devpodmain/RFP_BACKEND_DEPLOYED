from fastapi import APIRouter, Depends, Request
from app.core.auth_utils import get_current_user, User
from app.core.config import supabase_client

router = APIRouter()

@router.get("/auth/me")
async def get_me(request: Request, user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "email": user.email,
    }

@router.get("/documents")
async def list_documents(user: User = Depends(get_current_user)):
    response = supabase_client.table("documents").select("*").eq("user_id", user.id).execute()
    return response.data
