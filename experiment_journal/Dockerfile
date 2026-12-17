FROM python:3.12-slim
WORKDIR /app
COPY . /app/experiment_journal/
ENV PYTHONUNBUFFERED=1 JOURNAL_DATA_DIR=/journal
CMD ["python", "-m", "experiment_journal.server", "--readonly", "--host", "0.0.0.0"]
