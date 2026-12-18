# SPDX-License-Identifier: GPL-3.0-only
FROM docker.io/library/python:3.13-slim-trixie

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates fonts-dejavu-core fonts-dejavu-extra tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY renderer.py ./
COPY layouts/*.py ./layouts/

# The container must listen on its network interface. This requires a runtime API key.
ENV RENDERER_BIND=0.0.0.0
EXPOSE 8080
USER 10001:10001
CMD ["python", "-B", "-u", "renderer.py"]
