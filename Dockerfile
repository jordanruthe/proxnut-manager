FROM python:3.12-slim

# Install system dependencies and NUT
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    nut \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY src/ ./src/

# Copy NUT config
COPY nut/nut.conf /etc/nut/nut.conf
COPY nut/ups.conf /etc/nut/ups.conf
COPY nut/upsd.conf /etc/nut/upsd.conf
COPY nut/upsd.users.example /etc/nut/upsd.users
RUN chmod 640 /etc/nut/upsd.users /etc/nut/upsd.conf \
    && chown root:nut /etc/nut/upsd.users /etc/nut/upsd.conf \
    && mkdir -p /run/nut && chown root:nut /run/nut

# Copy entrypoint
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Create config directory
RUN mkdir -p /config

EXPOSE 8080

ENV CONFIG_PATH=/config/config.yaml
ENV PYTHONPATH=/app

ENTRYPOINT ["/entrypoint.sh"]
