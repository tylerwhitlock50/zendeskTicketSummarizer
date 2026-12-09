FROM python:3.12-slim

# Show log lines as they happen in "docker compose logs" (no output buffering).
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# requirements.txt pins every package (gunicorn included), so a rebuild next
# month installs exactly what was tested. To change a version, see the README:
# "Updating the Python packages".
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy every top-level module so new ones (e.g. atf_log.py, manage.py) can't be forgotten.
COPY *.py ./
COPY templates/ templates/
COPY static/ static/
COPY migrations/ migrations/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

EXPOSE 5000

# Migrations, then gunicorn. A command after the image name runs instead
# (python manage.py ...). Workers, threads and timeout are set in entrypoint.sh.
ENTRYPOINT ["./entrypoint.sh"]
