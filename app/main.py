import asyncio
import logging
import os
import pathlib
import shutil
import tempfile
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .auth.dependencies import AuthEnforcer
from .pdf import _config_loaded_event, config_poller_task
from .schemas import AnalysisResponse, BasicAuthRequest
from .services import analyze_invoice_with_azure

# Configure logging
logging.basicConfig(level=logging.debug)
logger = logging.getLogger(__name__)

BASE_DIR = pathlib.Path(__file__).resolve().parent
STATIC_PATH = os.path.join(BASE_DIR, 'static')
logger.debug(STATIC_PATH)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Application startup: Starting config poller task...")
    
    # Start the poller as a background task
    poller_task = asyncio.create_task(config_poller_task(logger))
    
    # Wait for the event that signals the first config load is complete (or has failed)
    await _config_loaded_event.wait()
    logger.info("Initial supplier configuration loaded. Application is ready to serve requests.")
    
    yield # Allow the application to run
    
    # This block runs on shutdown
    logger.info("Application shutdown: Cancelling config poller task...")
    poller_task.cancel()


app = FastAPI(
    title="Invoice Extraction API",
    description="An API to extract and process data from invoices.",
    version="1.0.0",
    lifespan=lifespan 
)

app = FastAPI(
    title="Invoice Extraction API",
    description="An API to extract and process data from invoices using Azure Document Intelligence.",
    version="1.0.0",
    author="apoorvakash",
    lifespan=lifespan 
)

app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)

allowed_all_auth = AuthEnforcer(allowed_methods=['basic', 'saml', 'apikey'])
require_basic_auth_only = AuthEnforcer(allowed_methods=['basic'])

@app.get("/health", response_class=HTMLResponse)
async def get_health_status():
    """
    This endpoint returns the API's health status on a beautiful HTML page.
    It always returns a 200 OK status code to indicate the service is reachable.
    """
    health_html_path = os.path.join(STATIC_PATH, "health.html")
    return FileResponse(health_html_path, status_code=200)

# @app.get("/demo", response_class=HTMLResponse)
# async def get_health_status():
#     """
#     This endpoint returns the API's health status on a beautiful HTML page.
#     It always returns a 200 OK status code to indicate the service is reachable.
#     """
#     health_html_path = os.path.join(STATIC_PATH, "index.html")
#     return FileResponse(health_html_path, status_code=200)

@app.post("/api/analyze", response_model=AnalysisResponse)
async def analyze_invoice_endpoint(
    file: UploadFile = File(...),
    user: dict = Depends(allowed_all_auth)
):
    """
    Receives an invoice file, analyzes it, and returns both raw and formatted data.
    Requires a valid API Key, Basic Authentication or OTDS SAML Token.
    """
    logger.info(f"Request received from user: {user.get('username')} using {user.get('method')}")
    
    if file.content_type not in ["application/pdf", "image/jpeg", "image/png"]:
        raise HTTPException(status_code=400, detail="Invalid file type. Please upload a PDF, JPG, or PNG.")

    try:
        file_content = await file.read()
        
        visualization_data, formatted_data, error_message = await analyze_invoice_with_azure(file_content)

        if not visualization_data:
            raise HTTPException(status_code=500, detail="Failed to analyze document.")
        
        if error_message:
            return AnalysisResponse(
                visualizationData=visualization_data,
                formattedData=None,
                errorMessage=error_message
            )
        
        return AnalysisResponse(
            visualizationData=visualization_data,
            formattedData=formatted_data.model_dump(by_alias=True)
        )
    except Exception as e:
        logger.error(f"An error occurred in the analysis endpoint: {e}")
        raise HTTPException(status_code=500, detail=f"An internal error occurred: {e}")

@app.post("/api/invoice/extract", summary="Full Extraction Pipeline")
async def extract_invoice_endpoint(
    file: UploadFile = File(...),
    user: dict = Depends(allowed_all_auth)
) -> dict:
    """
    Receives an invoice file, runs it through the full multi-layered
    OCR/Regex/AI pipeline, and returns the extracted structured data.
    """
    logger.info(f"Request received for /api/invoice/extract from user: {user['username']}")

    if file.content_type != "application/pdf":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Please upload a PDF.")

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_pdf_path = os.path.join(temp_dir, file.filename)
        output_dir = os.path.join(temp_dir, "output")
        os.makedirs(output_dir)

        try:
            with open(temp_pdf_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)
        finally:
            file.file.close()
        
        logger.info(f"Temporarily saved uploaded file to: {temp_pdf_path}")

        try:
            extracted_data = await process_invoice_pdf_v3(
                pdf_path=temp_pdf_path,
                # output_folder=output_dir,
                logger=logger,
                streaming=False
            )

            if extracted_data is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, 
                    detail="Failed to extract data from the invoice using all available methods (Regex, OCR, AI)."
                )

            return extracted_data

        except Exception as e:
            logger.error(f"Error in /api/invoice/extract pipeline: {e}", exc_info=True)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"An unexpected error occurred: {str(e)}")



@app.get("/test")
async def testinssg():
    test_invoice_extraction_flow(logger)
    return None



@app.post("/api/auth")
async def authenticate_otds_with_body(auth_request: BasicAuthRequest):
    """
    Authenticates a user based on a username and password provided in the request body.
    This is a non-standard approach but it is required for OTDS Resource validation.
    """
    logger.debug(f"Received auth request for user: {auth_request.user_name}")
    # Change this to bring cred from env file
    if auth_request.user_name == "admin" and auth_request.password == "secret":
        logger.info("Authentication via request body successful.")
        return {"token": "application_token"}
    
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid username or password from request body"
    )

import uuid

from fastapi.responses import StreamingResponse

# Import the new V3 function
from .pdf import process_invoice_pdf_v3

PROCESSING_FILES = {}
UPLOAD_DIR = tempfile.TemporaryDirectory()

@app.post("/api/invoice/upload-for-processing", summary="Upload file and get a processing ID")
async def upload_for_processing(
    file: UploadFile = File(...),
    user: dict = Depends(allowed_all_auth)
):
    """
    Accepts a file, saves it temporarily, and returns a unique ID 
    to start the streaming process.
    """
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Invalid file type. Please upload a PDF.")

    file_id = str(uuid.uuid4())
    temp_pdf_path = os.path.join(UPLOAD_DIR.name, f"{file_id}_{file.filename}")

    try:
        with open(temp_pdf_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    finally:
        await file.close()
    
    PROCESSING_FILES[file_id] = temp_pdf_path
    
    return {"file_id": file_id, "filename": file.filename}


@app.get("/api/invoice/extract/stream/{file_id}", summary="Live Extraction Pipeline Stream V3")
async def extract_invoice_stream_v3(file_id: str):
    """
    Accepts a file_id and streams back the processing status using Server-Sent Events.
    """
    temp_pdf_path = PROCESSING_FILES.get(file_id)
    print(temp_pdf_path)
    if not temp_pdf_path or not os.path.exists(temp_pdf_path):
        raise HTTPException(status_code=404, detail="File ID not found or expired.")

    # Return a StreamingResponse that iterates over the new v3 async generator
    return StreamingResponse(
        process_invoice_pdf_v3(pdf_path=temp_pdf_path, logger=logger, streaming=True),
        media_type="text/event-stream"
    )

@app.get("/api/invoice/view/{file_id}", summary="Get the uploaded PDF for viewing")
async def get_uploaded_pdf(file_id: str):
    """
    Finds the temporary file associated with a file_id and returns it for viewing.
    """
    temp_pdf_path = PROCESSING_FILES.get(file_id)
    print(temp_pdf_path)
    if not temp_pdf_path or not os.path.exists(temp_pdf_path):
        raise HTTPException(status_code=404, detail="File ID not found or file has been cleared.")
    
    return FileResponse(temp_pdf_path, media_type="application/pdf")
###########################################################
# TO BE MOVED TO A NEW PROJECT
###########################################################
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

client = httpx.AsyncClient(base_url='https://gitops.demos.muraai.com', verify=False)


# --- PROXY ROUTE ---
# This single route will capture all incoming requests to any path under /api/v1/

@app.api_route("/gitops/api/v1/{full_path:path}", methods=["GET"])
async def proxy_argocd_requests(request: Request, full_path: str):
    """
    Proxies all incoming requests to the internal Argo CD server.
    """
    endpoint = f"/api/v1/{full_path}"
    print(f"Proxying request: {request.method} {endpoint}")

    # Prepare the request to be forwarded
    url = httpx.URL(path=endpoint, query=request.url.query.encode("utf-8"))
    
    # Copy relevant headers from the original request
    headers_to_forward = {
        "Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJhcmdvY2QiLCJzdWIiOiJyZWFkZXI6YXBpS2V5IiwibmJmIjoxNzU2OTc2Mjg3LCJpYXQiOjE3NTY5NzYyODcsImp0aSI6IjA4ZjQwMWMxLWY2YmItNGU4Ni04OWQ1LTAxZmMyMjk2OGI1ZiJ9.ttTUVkD5HBUu4VnXw3xKwQl-GJF6Aq2W4fkEmGlDrSA",
        # "Authorization": request.headers.get("Authorization"),
        "Content-Type": request.headers.get("Content-Type"),
    }
    # Filter out None values
    headers_to_forward = {k: v for k, v in headers_to_forward.items() if v is not None}

    try:
        # Make the proxied request to the Argo CD server
        proxied_request = client.build_request(
            method=request.method,
            url=url,
            headers=headers_to_forward,
            content=await request.body(),
            timeout=60.0 # Increase timeout for potentially long operations
        )
        
        argo_response = await client.send(proxied_request)
        if 200 <= argo_response.status_code < 300:
            # If successful, parse the JSON and return it using FastAPI's JSONResponse.
            # This creates a brand new, clean response for the browser.
            return JSONResponse(
                content=argo_response.json(),
                status_code=argo_response.status_code
            )
        else:
            # If Argo CD returned an error (e.g., 401, 404), pass its response
            # through directly so the frontend can see the original error message.
            return Response(
                content=argo_response.content,
                status_code=argo_response.status_code,
                media_type=argo_response.headers.get('content-type')
            )
        # Return a response to the original client with the body, status, and headers from Argo CD
        # return Response(
        #     content=argo_response.content,
        #     status_code=argo_response.status_code,
        #     headers=dict(argo_response.headers)
        # )

    except httpx.RequestError as exc:
        print(f"An error occurred while requesting {exc.request.url!r}: {exc}")
        return Response(status_code=502, content=b"Bad Gateway: Error connecting to Argo CD server.")
# @app.get("/gitops/api/v1/applications")
# async def getArgoCDApplicationState():
#     test_invoice_extraction_flow(logger)
#     return None