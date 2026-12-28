FROM python:3.12-slim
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
