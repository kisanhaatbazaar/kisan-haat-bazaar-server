FROM python:3.12-slim
WORKDIR /app
COPY server.py .
# Data (SQLite + photos) lives on a mounted volume in production.
ENV DB_PATH=/data/kisan.db UPLOAD_DIR=/data/uploads PORT=8000
RUN mkdir -p /data/uploads && adduser --disabled-password appuser && chown -R appuser /data /app
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s \
  CMD python3 -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health')"
CMD ["python3", "server.py"]
