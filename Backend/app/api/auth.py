from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr
from app.core.config import supabase_client

router = APIRouter(tags=["auth"])

class RegisterRequest(BaseModel):
    email: EmailStr
    password: str

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

@router.post("/register")
async def register_user(data: RegisterRequest):
    try:
        result = supabase_client.auth.sign_up({
            "email": data.email,
            "password": data.password
        })

        user = getattr(result, "user", None)
        session = getattr(result, "session", None)

        if not user:
            raise HTTPException(status_code=400, detail="Registration failed: No user returned")

        return {
            "message": "User registered successfully",
            "access_token": session.access_token if session else None,
            "refresh_token": session.refresh_token if session else None,
            "user": user.model_dump() if user else None
        }

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Registration failed: {str(e)}")


@router.post("/login")
async def login_user(data: LoginRequest):
    try:
        result = supabase_client.auth.sign_in_with_password({
            "email": data.email,
            "password": data.password
        })

        user = getattr(result, "user", None)
        session = getattr(result, "session", None)

        if not user or not session:
            raise HTTPException(status_code=401, detail="Invalid credentials")

        return {
            "message": "Login successful",
            "access_token": session.access_token,
            "refresh_token": session.refresh_token,
            "user": user.model_dump()
        }

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Login failed: {str(e)}")
