# Pinned by digest so that a rebuild cannot pull a different base image; Dependabot (see
# .github/dependabot.yml) proposes new digests, which are reviewed like any other change.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
WORKDIR /app
# util-linux (setpriv) is part of the base image. No git: nothing in the container uses it. /home/app is
# 755 so that the entrypoint, which runs as root without DAC_OVERRIDE, can reach the mounted account directory.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fontconfig fonts-dejavu fonts-dejavu-core fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --home-dir /home/app --shell /usr/sbin/nologin app \
    && chmod 755 /home/app \
    && install -d -o app -g app /home/app/.config /home/app/.config/usernamebot
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY . .
ENV HOME=/home/app
ENV DC_DB_DIR=/app/data
ENV DB_PATH=/app/data/username.db
ENV PYTHONDONTWRITEBYTECODE=1
VOLUME /app/data
EXPOSE 8080
# The entrypoint starts as root only to hand data that older (root) versions created to the app user,
# then runs the bot as that user (see docker-entrypoint.sh)
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python", "-u", "bot.py", "serve"]
