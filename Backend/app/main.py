# main.py
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from app.api import documents, extract, auth, user, finalize 

load_dotenv()

app = FastAPI(
    title="AI SaaS RFP Generator",
    description="Backend API for RFP Document Processing and AI-based Question Extraction.",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://preview--tender-wizard-frontend.lovable.app","https://tender-wizard-frontend.lovable.app","http://localhost:3000","http://localhost:8080","https://propease.ai/","https://www.propease.ai"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(documents.router, prefix="/documents", tags=["Documents"])
app.include_router(extract.router, prefix="/extract", tags=["Extraction"])
app.include_router(auth.router, prefix="/auth", tags=["Auth"])
app.include_router(user.router, tags=["User"])  


from app.api import answers
app.include_router(answers.router)

app.include_router(finalize.router)  

from app.api import preanswer
app.include_router(preanswer.router)


@app.get("/")
async def root():
    return {"message": "RFP Backend is running successfully."}
