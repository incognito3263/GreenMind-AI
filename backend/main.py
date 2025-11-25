import os
import uvicorn
from fastapi import FastAPI, UploadFile, File
from pydantic import BaseModel
from dotenv import load_dotenv
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import glob
import shutil


from langchain_core.documents import Document
from langchain_core.runnables import RunnablePassthrough
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_postgres import PGVector
from langchain_community.document_loaders import TextLoader
from langchain_text_splitters import RecursiveCharacterTextSplitter



load_dotenv()
google_api_key = os.getenv("GOOGLE_API_KEY")
if not google_api_key:
    raise ValueError("GOOGLE_API_KEY not found in .env file")
os.environ["GOOGLE_API_KEY"] = google_api_key



vectorstore: PGVector
retriever: any
rag_chain: any
embeddings_model: HuggingFaceEmbeddings 

async def load_and_split_document(document_path: str) -> list[Document]:
    """Loads a single document and splits it into chunks."""
    loader = TextLoader(document_path, encoding='utf-8')
    documents = loader.load()
    
    text_splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
    splits = text_splitter.split_documents(documents)
    print(f"Split document {document_path} into {len(splits)} chunks.")
    return splits

async def setup_vector_store() -> PGVector:
    """Initializes the PGVector store and adds documents from the filesystem on startup."""
    global embeddings_model
    connection_string = os.getenv("DATABASE_URL")
    collection_name = "greenmind_documents"
    
    
    print("Initializing local embeddings model (this may take a moment on first run)...")
    embeddings_model = HuggingFaceEmbeddings(model_name="all-MiniLM-L6-v2")
    print("Embeddings model loaded.")

    
    print("Loading initial documents from the './documents' directory...")
    document_dir = './documents'
    
    
    os.makedirs(document_dir, exist_ok=True)
    
    doc_files = glob.glob(os.path.join(document_dir, "*.txt"))
    
    initial_documents_to_add = []
    if not doc_files:
        print("No .txt files found in the 'documents' directory. Using a placeholder.")
        initial_documents_to_add.append(Document(page_content="No documents provided. Please add .txt files to the 'documents' folder.", metadata={"source": "placeholder"}))
    else:
        for doc_file in doc_files:
            splits = await load_and_split_document(doc_file)
            initial_documents_to_add.extend(splits)

    
    print("Initializing vector store and adding initial documents...")
    store = await PGVector.afrom_documents(
        embedding=embeddings_model,
        documents=initial_documents_to_add,
        collection_name=collection_name,
        connection=connection_string,
        pre_delete_collection=True, 
        create_extension=False, 
    )
    print(f"Vector store '{collection_name}' is ready with {len(initial_documents_to_add)} document chunks.")
    return store

async def setup_rag_chain(retriever):
    """Sets up the full RAG chain."""
    template = """
    You are an assistant for GreenMind AI. Your goal is to answer questions about environmental topics as accurately as possible.
    Use the following pieces of retrieved context to answer the question.
    If you don't know the answer, just say that you don't know. Don't try to make up an answer.

    Context:
    {context}

    Question:
    {question}

    Answer:
    """
    prompt = ChatPromptTemplate.from_template(template)
    
    
    model = ChatGoogleGenerativeAI(model="models/gemini-flash-latest", temperature=0.3)

    chain = (
        {"context": retriever, "question": RunnablePassthrough()}
        | prompt
        | model
        | StrOutputParser()
    )
    return chain



@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handles startup logic for the FastAPI app."""
    print("Application startup...")
    global vectorstore, retriever, rag_chain
    vectorstore = await setup_vector_store()
    retriever = vectorstore.as_retriever()
    rag_chain = await setup_rag_chain(retriever)
    print("--- RAG Application is ready! ---")
    yield
    print("Application shutdown.")

app = FastAPI(
    title="GreenMind RAG API",
    description="API for the GreenMind RAG application",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



class ChatRequest(BaseModel):
    query: str

class ChatResponse(BaseModel):
    answer: str



@app.get("/")
def read_root():
    return {"message": "Welcome to the GreenMind RAG API!"}

@app.post("/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest):
    """Endpoint to interact with the RAG chain."""
    response = await rag_chain.ainvoke(request.query)
    return ChatResponse(answer=response)

@app.post("/upload")
async def upload_document(file: UploadFile = File(...)):
    """Endpoint to upload a .txt document and add it to the vector store."""
    if not file.filename.endswith(".txt"):
        return {"error": "Only .txt files are allowed."}

    document_dir = './documents'
    os.makedirs(document_dir, exist_ok=True)
    file_path = os.path.join(document_dir, file.filename)

    try:

        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)


        print(f"Processing new document: {file.filename}")
        new_splits = await load_and_split_document(file_path)
        await vectorstore.aadd_documents(new_splits)
        print(f"Successfully added {file.filename} to the vector store.")
        

        global retriever, rag_chain
        retriever = vectorstore.as_retriever()
        rag_chain = await setup_rag_chain(retriever)
        print("Retriever and RAG chain updated.")

        return {"message": f"Successfully uploaded and processed {file.filename}"}
    except Exception as e:
        print(f"Error processing upload: {e}")
        return {"error": f"Failed to process file: {str(e)}"}



if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
