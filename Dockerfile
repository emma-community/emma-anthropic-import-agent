FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd AS build
RUN pip install --no-cache-dir uv==0.13.8
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --frozen --no-dev --no-editable \
    && cd /opt/venv/lib/python3.14/site-packages/botocore/data \
    && find . -mindepth 1 -maxdepth 1 -type d \
        ! -name s3 ! -name secretsmanager ! -name sts ! -name sso ! -name sso-oidc \
        -exec rm -rf {} + \
    && find /opt/venv -name __pycache__ -type d -prune -exec rm -rf {} +

FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
RUN rm -rf /usr/local/lib/python3.14/site-packages/pip* /usr/local/lib/python3.14/ensurepip \
        /usr/local/lib/python3.14/idlelib /usr/local/lib/python3.14/pydoc_data \
        /usr/local/lib/python3.14/turtledemo /usr/local/lib/python3.14/tkinter \
    && rm -f /usr/local/bin/pip* /usr/local/bin/idle* /usr/local/bin/pydoc* \
    && adduser -S -D -H -u 10001 -s /sbin/nologin agent
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER agent
ENTRYPOINT ["finops-anthropic-import-agent"]
CMD ["serve"]
