FROM python:3.13-alpine
WORKDIR /app
COPY app.py .
RUN mkdir /data && chown 65534:65534 /data
ENV SQLITE_PATH=/data/bridge.db
VOLUME ["/data"]
USER 65534:65534
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3).read()" || exit 1
CMD ["python", "-u", "app.py"]
