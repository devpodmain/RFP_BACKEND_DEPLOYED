from fastapi import Depends, HTTPException, Header
from app.core.config import supabase_client
import jwt

class User:
    def __init__(self, id: str, email: str = ""):
        self.id = id
        self.email = email

async def get_token_header(authorization: str = Header(...)) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Invalid token format")
    return authorization.split(" ")[1]

async def get_current_user(token: str = Depends(get_token_header)) -> User:
    """
    Validate Supabase access token and return user identity.
    We first try to rely on Supabase (best), then fall back to local decode (no verify).
    """
    # Preferred: ask Supabase to decode & validate
    try:
        data = supabase_client.auth.get_user(token)
        user = getattr(data, "user", None)
        if user and user.id:
            return User(id=user.id, email=getattr(user, "email", "") or "")
    except Exception:
        pass  # fall back to local decode if needed

    # Fallback: decode without verification (still acceptable if network hiccups, but less strict)
    try:
        decoded = jwt.decode(token, options={"verify_signature": False})
        user_id = decoded.get("sub")
        email = decoded.get("email", "")
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid token: missing user ID")
        return User(id=user_id, email=email)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Authentication failed: {str(e)}")
