FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

# Dependencies first so application edits don't invalidate the layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY mock ./mock
COPY workflows ./workflows
COPY prompts ./prompts
COPY config ./config
COPY scripts ./scripts

RUN mkdir -p /srv/data

EXPOSE 8080

# Shell form because a PaaS assigns the port at runtime (Render sets $PORT).
# The same variable feeds `Settings.port`, which is how the embedded mock
# server knows where to answer — one value, read once, in two places that must
# agree.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
