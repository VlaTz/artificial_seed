# Sandbox for the agent's commands: bash, python, pytest, git. No secrets, non-root user, no network at runtime.
#   docker build -t harness-sandbox:1 -f docker/sandbox.Dockerfile docker
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ripgrep procps coreutils less file \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==8.* \
 && useradd --create-home --uid 1000 agent \
 # the workspace is a bind mount owned by another uid: let git work on it
 && git config --system safe.directory '*' \
 && git config --system user.name "agent" \
 && git config --system user.email "agent@sandbox.local" \
 && git config --system init.defaultBranch main \
 # files bind-mounted from Windows look executable (0777): do not report that as a change
 && git config --system core.fileMode false \
 # files written on Windows have CRLF; normalize like Git for Windows does, so status is not all-dirty
 && git config --system core.autocrlf input

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 LANG=C.UTF-8
USER agent
WORKDIR /workspace
CMD ["sleep", "infinity"]
