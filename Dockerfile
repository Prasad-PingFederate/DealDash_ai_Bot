FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY dealbot/requirements.txt ./dealbot/requirements.txt
RUN pip install --no-cache-dir -r dealbot/requirements.txt
COPY dealbot ./dealbot
COPY data ./data
COPY scripts ./scripts
COPY run_once.py ./run_once.py
EXPOSE 8080
CMD ["python", "-m", "dealbot.daemon", "--healthcheck-server"]
