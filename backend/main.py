from fastapi import FastAPI, File, UploadFile, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn
from typing import List
import os
import hashlib
from pathlib import Path
import requests
import json
from dotenv import load_dotenv

from pdf_processor import PDFProcessor
from vector_store import VectorStore
from embeddings import EmbeddingGenerator
from auth import (
    auth_manager, 
    UserSignup, 
    UserSignin, 
    TokenResponse, 
    RefreshTokenRequest,
    UserProfile,
    get_current_user,
    get_current_active_user,
    SecurityMiddleware
)

load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

app = FastAPI(title="RAG Pipeline API", version="1.0.0")

# Add CORS middleware first
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],  # Use your frontend's origin here
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=86400
)

# Add security middleware after CORS
app.add_middleware(SecurityMiddleware)

# Initialize components
pdf_processor = PDFProcessor()
embedding_generator = EmbeddingGenerator()
vector_store = VectorStore()

# Create uploads directory
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# Ollama configuration
OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3:0.6b"  # Change this to your preferred model

class QueryRequest(BaseModel):
    question: str
    model: str = DEFAULT_MODEL
    top_k: int = 5  # Make sure this has a default

class QueryResponse(BaseModel):
    answer: str
    sources: List[dict]
    model_used: str

# Root endpoint for health check
@app.get("/")
async def root():
    """Root endpoint"""
    return {"message": "RAG Pipeline API", "version": "1.0.0", "status": "running"}

# Authentication endpoints - make sure these are defined before middleware issues
@app.post("/signup", response_model=TokenResponse)
async def signup(user_data: UserSignup, request: Request):
    """User registration endpoint"""
    try:
        return await auth_manager.signup(user_data, request)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/signin", response_model=TokenResponse)
async def signin(user_data: UserSignin, request: Request):
    """User login endpoint"""
    try:
        return await auth_manager.signin(user_data, request)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/refresh", response_model=TokenResponse)
async def refresh_token(refresh_request: RefreshTokenRequest):
    """Refresh access token endpoint"""
    return await auth_manager.refresh_token(refresh_request)

@app.post("/logout")
async def logout(current_user: UserProfile = Depends(get_current_user)):
    """User logout endpoint"""
    # Note: You'll need to extract the token from the request
    # This is a simplified version
    return {"message": "Logged out successfully"}

@app.get("/profile", response_model=UserProfile)
async def get_profile(current_user: UserProfile = Depends(get_current_user)):
    """Get user profile endpoint"""
    return current_user

# Protected endpoints - now require authentication
@app.post("/upload-pdf/")
async def upload_pdf(
    file: UploadFile = File(...),
    current_user: UserProfile = Depends(get_current_active_user)
):
    """Upload and process a PDF file into vector embeddings"""
    
    if not file.filename.endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")
    
    try:
        # Save uploaded file
        file_path = UPLOAD_DIR / file.filename
        content = await file.read()
        
        with open(file_path, "wb") as f:
            f.write(content)
        
        # Generate file hash for deduplication
        file_hash = hashlib.md5(content).hexdigest()
        
        # Check if file already processed
        if vector_store.document_exists(file_hash):
            os.remove(file_path)
            return JSONResponse(
                content={"message": "Document already processed", "document_id": file_hash},
                status_code=200
            )
        
        # Process PDF
        text_chunks = pdf_processor.extract_and_chunk(str(file_path))
        
        # Generate embeddings
        embeddings = embedding_generator.generate_embeddings(text_chunks)
        
        # Store in vector database with user association
        document_id = vector_store.store_document(
            document_hash=file_hash,
            filename=file.filename,
            chunks=text_chunks,
            embeddings=embeddings,
            user_id=current_user.id  # Associate document with user
        )
        
        # Clean up uploaded file
        os.remove(file_path)
        
        return JSONResponse(
            content={
                "message": "PDF processed successfully",
                "document_id": document_id,
                "chunks_processed": len(text_chunks)
            },
            status_code=201
        )
        
    except Exception as e:
        # Clean up on error
        if file_path.exists():
            os.remove(file_path)
        raise HTTPException(status_code=500, detail=f"Error processing PDF: {str(e)}")

@app.post("/upload-multiple-pdfs/")
async def upload_multiple_pdfs(
    files: List[UploadFile] = File(...),
    current_user: UserProfile = Depends(get_current_active_user)
):
    """Upload and process multiple PDF files"""
    results = []
    
    for file in files:
        try:
            result = await upload_pdf(file, current_user)
            results.append({"filename": file.filename, "status": "success", "result": result})
        except Exception as e:
            results.append({"filename": file.filename, "status": "error", "error": str(e)})
    
    return JSONResponse(content={"results": results})

@app.get("/documents/")
async def list_documents(current_user: UserProfile = Depends(get_current_active_user)):
    """List all processed documents for the current user"""
    documents = vector_store.list_documents(user_id=current_user.id)
    return JSONResponse(content={"documents": documents})

@app.delete("/documents/{document_id}")
async def delete_document(
    document_id: str,
    current_user: UserProfile = Depends(get_current_active_user)
):
    """Delete a document and its embeddings"""
    success = vector_store.delete_document(document_id, user_id=current_user.id)
    if success:
        return JSONResponse(content={"message": "Document deleted successfully"})
    else:
        raise HTTPException(status_code=404, detail="Document not found")

@app.get("/health/")
async def health_check():
    """Health check endpoint"""
    return JSONResponse(content={"status": "healthy"})

@app.post("/query/", response_model=QueryResponse)
async def query_documents(
    request: QueryRequest,
    current_user: UserProfile = Depends(get_current_active_user)
):
    """Query documents using RAG with Ollama or Gemini"""
    try:
        # Generate embedding for the query
        query_embedding = embedding_generator.generate_embeddings([request.question])[0]
        similar_chunks = vector_store.search_similar(
            query_embedding, 
            top_k=request.top_k,
            user_id=current_user.id
        )
        if not similar_chunks:
            raise HTTPException(status_code=404, detail="No relevant documents found")
        context = "\n\n".join([
            f"Source: {chunk['filename']}\nContent: {chunk['content']}"
            for chunk in similar_chunks
        ])
        prompt = f"""Based on the following context from documents, please answer the question. If the answer cannot be found in the context, please say so.

Context:
{context}

Question: {request.question}

Answer:"""

        if is_gemini_model(request.model):
            try:
                answer = call_gemini_api(request.model, prompt).strip()
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Gemini error: {str(e)}")
        else:
            response = requests.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model": request.model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": 0.1,
                        "top_p": 0.9,
                        "top_k": 40
                    }
                },
                timeout=60
            )
            if response.status_code != 200:
                raise HTTPException(status_code=500, detail=f"Ollama error: {response.text}")
            ollama_response = response.json()
            answer = ollama_response.get("response", "").strip()

        sources = [
            {
                "filename": chunk["filename"],
                "similarity": round(chunk["similarity"], 3),
                "preview": chunk["content"][:200] + "..." if len(chunk["content"]) > 200 else chunk["content"]
            }
            for chunk in similar_chunks
        ]
        return QueryResponse(
            answer=answer,
            sources=sources,
            model_used=request.model
        )
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=503, detail=f"Could not connect to model API: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing query: {str(e)}")

def get_gemini_models():
    """Fetch Gemini models from API (see data_generator.py for details)"""
    import requests
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        result = response.json()
        models = []
        if "models" in result:
            for model in result["models"]:
                model_name = model.get("name", "")
                if model_name.startswith("models/"):
                    model_name = model_name[7:]
                if "generateContent" in model.get("supportedGenerationMethods", []):
                    models.append({"name": model_name, "source": "gemini"})
        return models
    except Exception:
        # Fallback to hardcoded Gemini models
        return [
            {"name": "gemini-2.0-flash", "source": "gemini"},
            {"name": "gemini-1.5-flash", "source": "gemini"},
            {"name": "gemini-1.5-pro", "source": "gemini"},
            {"name": "gemini-1.0-pro", "source": "gemini"},
        ]

def get_ollama_models():
    """Fetch Ollama models from Ollama API"""
    try:
        response = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=10)
        if response.status_code == 200:
            models = response.json().get("models", [])
            return [{"name": model["name"], "source": "ollama"} for model in models]
        else:
            return []
    except Exception:
        return []

@app.get("/ollama/models")
async def get_available_models():
    """Get list of available Ollama and Gemini models (flat list of names only)"""
    ollama_models = get_ollama_models()
    gemini_models = get_gemini_models()

    # Ensure both are lists of dicts with 'name'
    def normalize(models):
        result = []
        for m in models:
            if isinstance(m, dict) and "name" in m:
                result.append(m["name"])
            elif isinstance(m, str):
                result.append(m)
        return result

    ollama_models = normalize(ollama_models)
    gemini_models = normalize(gemini_models)

    all_models = ollama_models + gemini_models
    return JSONResponse(content={"models": all_models})

@app.post("/query/stream/")
async def query_documents_stream(
    request: QueryRequest,
    current_user: UserProfile = Depends(get_current_active_user)
):
    """Query documents with streaming response from Ollama or Gemini"""
    from fastapi.responses import StreamingResponse
    import json

    try:
        query_embedding = embedding_generator.generate_embeddings([request.question])[0]
        similar_chunks = vector_store.search_similar(
            query_embedding,
            top_k=request.top_k,
            user_id=current_user.id
        )
        if not similar_chunks:
            raise HTTPException(status_code=404, detail="No relevant documents found")

        context = "\n\n".join([
            f"Source: {chunk['filename']}\nContent: {chunk['content']}"
            for chunk in similar_chunks
        ])
        prompt = f"""Based on the following context from documents, please answer the question. If the answer cannot be found in the context, please say so.

Context:
{context}

Question: {request.question}

Answer:"""

        def generate_stream():
            try:
                sources = [
                    {
                        "filename": chunk["filename"],
                        "similarity": round(chunk["similarity"], 3),
                        "preview": chunk["content"][:200] + "..." if len(chunk["content"]) > 200 else chunk["content"]
                    }
                    for chunk in similar_chunks
                ]
                yield f"data: {json.dumps({'type': 'sources', 'data': sources})}\n\n"

                if "gemini" in request.model:
                    try:
                        answer = call_gemini_api(request.model, prompt).strip()
                        yield f"data: {json.dumps({'type': 'token', 'data': answer})}\n\n"
                        yield f"data: {json.dumps({'type': 'done', 'data': {'model_used': request.model}})}\n\n"
                    except Exception as e:
                        yield f"data: {json.dumps({'type': 'error', 'data': str(e)})}\n\n"
                else:
                    response = requests.post(
                        f"{OLLAMA_BASE_URL}/api/generate",
                        json={
                            "model": request.model,
                            "prompt": prompt,
                            "stream": True,
                            "options": {
                                "temperature": 0.1,
                                "top_p": 0.9,
                                "top_k": 40
                            }
                        },
                        stream=True,
                        timeout=60
                    )
                    for line in response.iter_lines():
                        if line:
                            chunk_data = json.loads(line)
                            if "response" in chunk_data:
                                yield f"data: {json.dumps({'type': 'token', 'data': chunk_data['response']})}\n\n"
                            if chunk_data.get("done", False):
                                yield f"data: {json.dumps({'type': 'done', 'data': {'model_used': request.model}})}\n\n"
                                break
            except Exception as e:
                yield f"data: {json.dumps({'type': 'error', 'data': str(e)})}\n\n"

        return StreamingResponse(generate_stream(), media_type="text/plain")

    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=503, detail=f"Could not connect to model API: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing query: {str(e)}")

@app.post("/chat/stream/")
async def chat_stream(
    request: QueryRequest,
    current_user: UserProfile = Depends(get_current_active_user)
):
    """
    Chat streaming endpoint (same logic as /query/stream/ but without RAG context).
    Supports both Ollama and Gemini models.
    """
    from fastapi.responses import StreamingResponse
    import json

    try:
        prompt = request.question  # No RAG context, just the user's question

        def generate_stream():
            try:
                # For chat, sources are empty since no context is retrieved
                yield f"data: {json.dumps({'type': 'sources', 'data': []})}\n\n"

                if "gemini" in request.model:
                    try:
                        answer = call_gemini_api(request.model, prompt).strip()
                        yield f"data: {json.dumps({'type': 'token', 'data': answer})}\n\n"
                        yield f"data: {json.dumps({'type': 'done', 'data': {'model_used': request.model}})}\n\n"
                    except Exception as e:
                        yield f"data: {json.dumps({'type': 'error', 'data': str(e)})}\n\n"
                else:
                    response = requests.post(
                        f"{OLLAMA_BASE_URL}/api/generate",
                        json={
                            "model": request.model,
                            "prompt": prompt,
                            "stream": True,
                            "options": {
                                "temperature": 0.1,
                                "top_p": 0.9,
                                "top_k": 40
                            }
                        },
                        stream=True,
                        timeout=60
                    )
                    for line in response.iter_lines():
                        if line:
                            chunk_data = json.loads(line)
                            if "response" in chunk_data:
                                yield f"data: {json.dumps({'type': 'token', 'data': chunk_data['response']})}\n\n"
                            if chunk_data.get("done", False):
                                yield f"data: {json.dumps({'type': 'done', 'data': {'model_used': request.model}})}\n\n"
                                break
            except Exception as e:
                yield f"data: {json.dumps({'type': 'error', 'data': str(e)})}\n\n"

        return StreamingResponse(generate_stream(), media_type="text/plain")

    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=503, detail=f"Could not connect to model API: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing chat: {str(e)}")

def is_gemini_model(model_name):
    return model_name.startswith("gemini-")

def call_gemini_api(model, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY
    }
    data = {
        "contents": [{
            "parts": [{
                "text": prompt
            }]
        }]
    }
    response = requests.post(url, headers=headers, json=data, timeout=60)
    response.raise_for_status()
    result = response.json()
    # Parse Gemini response (see your data_generator.py)
    if "candidates" in result and result["candidates"]:
        parts = result["candidates"][0].get("content", {}).get("parts", [])
        if parts:
            return parts[0].get("text", "")
    return ""

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)

