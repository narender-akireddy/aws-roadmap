# syntax=docker/dockerfile:1
# Two stages: build checks the code compiles, runtime ships only
# what runs. The final image never sees the build stage's layers.

FROM python:3.12.7-slim AS build
WORKDIR /build
# Dependencies first, source last: this layer only rebuilds when
# requirements.txt changes, not on every code edit.
COPY requirements-app.txt .
RUN pip install --no-cache-dir --target /deps -r requirements-app.txt
COPY app.py .
RUN python -m py_compile app.py

FROM python:3.12.7-slim AS runtime
# Patch the base, then drop the package lists in the same layer -
# a later rm cannot shrink an earlier layer.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --system --no-create-home appuser
WORKDIR /app
COPY --from=build /deps /deps
COPY --from=build /build/app.py .
ENV PYTHONPATH=/deps PYTHONUNBUFFERED=1
USER appuser
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')"
CMD ["python", "app.py"]
