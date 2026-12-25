FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY vendor/open-omada-device-agent ./vendor/open-omada-device-agent
COPY src ./src

RUN pip install --no-cache-dir -e ./vendor/open-omada-device-agent -e .

VOLUME ["/config", "/state"]

ENTRYPOINT ["omada-mikrotik"]
CMD ["run", "--config", "/config/config.toml"]
