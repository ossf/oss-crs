FROM python:3.12-slim

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY server.py /app/server.py

# Drop root (defense in depth). The server only reads /OSS_CRS_TARGET_SOURCE.
RUN useradd --create-home --uid 10001 mcp
USER mcp

EXPOSE 3101

CMD ["python3", "-u", "/app/server.py"]
