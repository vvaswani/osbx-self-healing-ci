FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    git \
    curl \
    netcat-openbsd \
    libpq-dev \
    postgresql \
    postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
