FROM python:3.12-slim AS gateway-base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY src/relayscope ./relayscope
COPY examples/docker.yaml ./gateway.yaml
USER 10001:10001
EXPOSE 8787
ENTRYPOINT ["python", "-m", "relayscope"]
CMD ["--host", "0.0.0.0"]

# Optional CPU image. Runtime and model weights live in volumes, never in image layers.
FROM gateway-base AS managed
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 10001 -g 10001 /app/models /state
ENV XDG_CACHE_HOME=/state/cache
USER 10001:10001

FROM gateway-base AS gateway
