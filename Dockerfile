FROM python:3.12-slim AS builder

# Set the working directory
WORKDIR /usr/src/app

# Install build essentials (if any C extensions need to be compiled)
# RUN apt-get update && apt-get install -y build-essential

# Copy the requirements file first to leverage Docker's layer caching.
# This layer will only be rebuilt if the requirements file changes.
COPY requirements.lock ./

# Install Python dependencies
RUN pip wheel --no-cache-dir --wheel-dir /usr/src/app/wheels -r requirements.lock

# --- Stage 2: Final Image ---
# This stage starts from a minimal base image and copies only the necessary
# artifacts from the builder stage, resulting in a smaller final image.
FROM python:3.12-slim

# Install all required and optional system dependencies for OCRmyPDF
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils \
    # Core OCR engine
    tesseract-ocr \
    # Add language packs you need, e.g., English, German
    tesseract-ocr-eng \
    # tesseract-ocr-deu \
    # For handling PDFs
    ghostscript \
    # For --clean and --clean-final
    unpaper \
    # For reading PNG, JPG, etc.
    libimage-exiftool-perl \
    # For other image processing optimizations
    pngquant \
    zlib1g \
    libjpeg-dev \
    # Clean up apt cache to reduce final image size
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user for security
RUN groupadd -r appuser && useradd --no-log-init -r -g appuser appuser

# Set the working directory
WORKDIR /home/appuser

# Copy the installed Python packages from the builder stage
COPY --from=builder /usr/src/app/wheels /wheels
COPY --from=builder /usr/src/app/requirements.lock .

# Install the packages from the wheelhouse
RUN pip install --no-cache /wheels/*

# Copy the application source code
COPY ./app ./app

COPY ./assets/nltk_data /usr/share/nltk_data

# Change ownership of the files to the non-root user
RUN chown -R appuser:appuser /home/appuser

# Switch to the non-root user
USER appuser

# Expose the port the app runs on
EXPOSE 8000

# Temporary workaround
# ENV PYTHONUNBUFFERED 1

# Set the command to run the application using Gunicorn
# This command starts Gunicorn with 4 worker processes, using the Uvicorn worker class.
# The number of workers can be adjusted based on the server's CPU cores.
CMD ["gunicorn", "-w", "2", "-k", "uvicorn.workers.UvicornWorker", "app.main:app", "--bind", "0.0.0.0:8000"]