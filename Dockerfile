# ==========================================
# STAGE 1: Builder
# ==========================================
FROM python:3.12-slim AS builder

RUN mkdir -p /var/lib/apt/lists/partial
RUN apt-get update
RUN apt-get install -y --no-install-recommends
RUN apt-get install -y git
RUN apt-get install -y wget
RUN apt-get install -y curl
RUN apt-get install -y nano
RUN apt-get install -y net-tools
RUN apt-get install -y iputils-ping
RUN apt-get install -y iproute2
RUN apt-get install -y fish
RUN apt-get install -y procps
RUN rm -rf /var/lib/apt/lists/*

WORKDIR /build

ARG GIT_TOKEN
ARG COMMIT_HASH=b6b1282352b1b5529e6ce4f9a01404526750be98

# Clone repos
RUN git clone https://github.com/cumulus13/github_notfication github_notification
RUN chmod -R 777 github_notification
RUN git clone https://${GIT_TOKEN}@github.com/cumulus13/pydebugger2
RUN chmod -R 777 pydebugger2

# Install dependencies directly (pip will pull the pre-built wheels)
RUN pip install --no-cache-dir --prefix=/install -r github_notification/requirements.txt
RUN pip install --no-cache-dir --prefix=/install ./pydebugger2


# ==========================================
# STAGE 2: Final Runtime
# ==========================================
FROM python-3.12-slim-git

# Copy only the installed python packages
COPY --from=builder /install /usr/local/

# Copy only the necessary application files (no .git folders)
COPY --from=builder /build/github_notification /apps/github_notification

WORKDIR /apps/github_notification
COPY gitnotify.ini .

# USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        procps iputils-ping net-tools\
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /root/nano_backup/
# RUN chmod -R 777 /root/nano_backup/

# Run as non-root
# RUN useradd -m appuser
# USER appuser

CMD ["python", "gitnotify.py"]