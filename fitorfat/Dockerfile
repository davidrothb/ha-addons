FROM python:3.13-slim

# tzdata: zoneinfo needs it for the time zone the Supervisor passes in TZ.
# garminconnect: deliberately not pinned, every build takes the newest release (Garmin changes its
# login now and then and the library follows); admins can also update it from the page.
# anthropic: Claude reads food photos and descriptions (food.py).
RUN pip install --no-cache-dir websocket-client==1.8.0 tzdata garminconnect "anthropic>=1,<2"

ENV PYTHONUNBUFFERED=1
COPY app.py ha.py scale.py store.py garmin.py activities.py notify.py food.py index.html /app/

CMD ["python3", "/app/app.py"]
