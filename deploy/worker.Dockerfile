FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src src
RUN pip install --no-cache-dir . -r src/omniassistant/worker/requirements.txt
ENTRYPOINT ["python","-m","omniassistant.entrypoints.web_worker"]
