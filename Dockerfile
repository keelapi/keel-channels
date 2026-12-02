# keel-channels image. Experimental, customer-operated, not qualified.
# Base pinned by digest; dependencies pinned in requirements.txt. Runs as a non-root user.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
FROM ${PYTHON_IMAGE}
ARG REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/keelapi/keel-channels" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.description="Customer-operated phone/voice/chat server; Keel decides every action. Experimental."
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    KEEL_CHANNELS_CONFIG=/config/gateway-config.json KEEL_CHANNELS_STATE_DIR=/data PORT=8080
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /app/requirements.txt \
    && groupadd --gid 10001 keel && useradd --uid 10001 --gid 10001 --no-create-home keel \
    && mkdir -p /data /config && chown 10001:10001 /data
COPY pyproject.toml README.md LICENSE /app/
COPY src /app/src
RUN pip install --no-cache-dir --no-deps /app && rm -rf /app/src /app/build
USER 10001:10001
EXPOSE 8080
VOLUME ["/data"]
ENTRYPOINT ["keel-channels"]
CMD ["serve"]
