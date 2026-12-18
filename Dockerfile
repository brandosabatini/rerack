FROM python:3.12-slim

LABEL org.opencontainers.image.title="ReRack" \
      org.opencontainers.image.description="Give retired data-centre hardware a second life" \
      org.opencontainers.image.licenses="MIT"

# smartmontools, hdparm, sg3-utils and nvme-cli let the same image run as a wipe station
RUN apt-get update \
 && apt-get install -y --no-install-recommends smartmontools hdparm sg3-utils nvme-cli \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home rerack
USER rerack
ENV RERACK_WORKSPACE=/home/rerack/workspace
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
# Default: build the demo batch and serve the dashboard
CMD ["sh", "-c", "rerack demo && rerack serve --demo --host 0.0.0.0 --port 8000"]
