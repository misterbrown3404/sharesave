FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends nftables util-linux ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home --shell /usr/sbin/nologin sharesave
COPY server.py quotas.py content.py identity.py resolver.py ytdlp.py shortcuts.py observability.py ./
COPY web ./web
COPY deploy/egress.nft deploy/start.sh deploy/check_egress.py /app/deploy/
RUN chmod 755 /app/deploy/start.sh
ENV PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
ENTRYPOINT ["/app/deploy/start.sh"]
