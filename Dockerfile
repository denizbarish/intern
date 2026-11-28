# Test image only: intern is a CLI, there is no service to run. Builds on the oldest supported Python.
ARG PYTHON=3.9
FROM python:${PYTHON}-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home intern
USER intern
WORKDIR /home/intern/app
COPY --chown=intern:intern . .
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
