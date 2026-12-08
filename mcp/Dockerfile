FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
ENV FASTMCP_STATELESS_HTTP=true
CMD ["python", "server.py"]
