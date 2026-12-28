FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends apache2 apache2-dev gcc make curl ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY web_service.py app.wsgi apply_zoom.py worker.py schema.sql impressum.py enrich_companies.py make_video_links.py ./
COPY apache.conf /etc/apache2/sites-available/video_service.conf

RUN mod_wsgi-express module-config > /etc/apache2/mods-available/wsgi.load \
    && a2enmod wsgi \
    && a2dissite 000-default \
    && a2ensite video_service \
    && mkdir -p /app/uploads \
    && chown -R www-data:www-data /app/uploads

EXPOSE 80

CMD ["apache2ctl", "-D", "FOREGROUND"]