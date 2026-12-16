FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY gateway ./gateway
COPY evals ./evals
RUN pip install --no-cache-dir .
COPY config ./config
ENV GW_CONFIG=/app/config/gateway.mock.yaml
EXPOSE 8000
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
