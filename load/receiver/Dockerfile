FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir aiohttp
RUN useradd --create-home --uid 10001 receiver \
    && mkdir /results \
    && chown receiver /results
USER receiver
WORKDIR /app
COPY receiver.py .
EXPOSE 9000
CMD ["python", "receiver.py"]
