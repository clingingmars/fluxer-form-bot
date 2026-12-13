FROM python:3.12-slim-bookworm
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
  && rm -rf /var/lib/apt/lists/* \
  && useradd --system --uid 1001 --create-home --home-dir /home/bot bot

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bighand.py config.json questions.json csw24.txt extra_words.txt ./

USER bot
ENV PYTHONDONTWRITEBYTECODE=1
ENV DATA_DIR=/data
CMD ["python", "-u", "bighand.py"]
