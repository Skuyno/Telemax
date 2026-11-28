FROM docker:29-cli AS docker_cli
FROM python:3.12-slim
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
RUN apt-get update && apt-get install -y --no-install-recommends git openssl \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pytest && mkdir -p /var/lib/docker
WORKDIR /code
ENV PYTHONPATH=/code
ENTRYPOINT ["python", "-m", "pytest"]
