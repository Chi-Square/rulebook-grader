# The web page: python -m grader.web. Standard library only, so nothing to install.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOST=0.0.0.0 PORT=8080 GRADER_ROOT=/app GRADER_CACHE=/tmp/cache
WORKDIR /app
COPY grader/ grader/
COPY samples/ samples/
COPY tests/fixtures/ride-A/ tests/fixtures/ride-A/
COPY tests/fixtures/ride-B/ tests/fixtures/ride-B/
COPY tests/fixtures/ride-C/ tests/fixtures/ride-C/
COPY tests/fixtures/trade-D/ tests/fixtures/trade-D/

RUN useradd --system --no-create-home grader
USER grader
EXPOSE 8080
CMD ["python", "-m", "grader.web"]
