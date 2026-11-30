# Use official Playwright Jammy image with all Linux browser dependencies pre-installed
FROM mcr.microsoft.com/playwright/python:v1.40.0-jammy

# Set working directory
WORKDIR /app

# Set environment defaults
ENV PYTHONUNBUFFERED=1
ENV PORT=7860
ENV HEADLESS=1
ENV MALLOC_ARENA_MAX=2
ENV PYTHONMALLOC=malloc
ENV MALLOC_TRIM_THRESHOLD_=65536
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Install Python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright Chromium browser
RUN playwright install chromium

# Create non-root user (UID 1000) required by Hugging Face Spaces
RUN useradd -m -u 1000 user && \
    mkdir -p /home/user/.tista-profile && \
    chown -R user:user /app /home/user /ms-playwright

# Copy application source code with user ownership
COPY --chown=user:user . .

# Switch to non-root user
USER user

# Expose server port (Hugging Face default is 7860; Render dynamically overrides with $PORT)
EXPOSE 7860

# Start calculator server
CMD ["python", "tista_delay_fetch.py", "--serve"]
