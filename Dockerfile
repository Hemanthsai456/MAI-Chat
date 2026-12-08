FROM python:3.15-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=8000
ENV TMPDIR=/app/tmp

# Create unprivileged fixed-UID user (no login shell, no home directory)
RUN groupadd -g 10001 maichat && useradd -u 10001 -g 10001 -r -s /usr/sbin/nologin -M maichat

# Install runtime dependencies
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files (root-owned, read-only for app user)
COPY . /app

# Ensure writable data and temp directories for maichat only
RUN mkdir -p /app/data /app/tmp \
    && chown -R root:root /app \
    && chmod -R a+rX,go-w /app \
    && chown -R maichat:maichat /app/data /app/tmp \
    && chmod 0700 /app/data /app/tmp

USER 10001:10001

# Expose HTTP port
EXPOSE 8000

# Start server
CMD ["python", "-m", "app.server"]
