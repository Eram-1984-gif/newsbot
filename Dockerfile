FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Сертификат обязателен: сборка прекращается при ошибке, TLS не отключается.
RUN mkdir -p certs && python -c "import urllib.request as u; u.urlretrieve('https://gu-st.ru/content/Other/doc/russian_trusted_root_ca.cer', 'certs/russian_trusted_root_ca.cer')"

RUN useradd --create-home --uid 10001 newsbot \
    && mkdir -p /app/data \
    && chown -R newsbot:newsbot /app
COPY --chown=newsbot:newsbot . .
USER newsbot

CMD ["python", "-m", "newsbot.main"]
