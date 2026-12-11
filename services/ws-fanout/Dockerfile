FROM --platform=linux/amd64 python:3.12-slim
WORKDIR /app

# Pull current Debian security-pocket patches at build time. python:3.12-slim is
# a floating tag — CDK's DockerImageAsset only rebuilds when the local build
# context changes, not when the upstream base image moves, so without this the
# OS layer silently drifts out of date across redeploys. This line also changes
# the context hash, forcing an actual rebuild+republish on the next deploy.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade "pip==26.2.1" && \
    pip install --no-cache-dir -r requirements.txt
COPY consumer.py .
CMD ["python", "-u", "consumer.py"]
