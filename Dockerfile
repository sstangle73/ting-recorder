# ting-recorder. ECR Public's copy of the Docker Official Python image (same tags and digests as Docker Hub's),
# outside Docker Hub's anonymous pull limit.
FROM public.ecr.aws/docker/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY ting_recorder ./ting_recorder
RUN pip install . && useradd --system --uid 10001 --home-dir /data --no-create-home ting && mkdir -p /data \
    && chown ting /data

USER 10001
EXPOSE 3004
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request, sys; sys.exit(urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '3004')}/health\", timeout=4).status != 200)"]
ENTRYPOINT ["ting-recorder"]
