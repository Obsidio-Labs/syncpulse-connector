# SyncPulse Connector - UI reverse proxy for Cloud Run.
# Python standard library only: no pip install, no third-party code. See proxy.py.
# Same pinned base as the connector image (tag for humans, digest is what is built).
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --uid 10002 --no-create-home proxyuser
COPY proxy.py /app/proxy.py
USER proxyuser
# Cloud Run sets PORT; UPSTREAM is set at deploy time (http://<VM internal IP>:8181).
CMD ["python", "-I", "/app/proxy.py"]
