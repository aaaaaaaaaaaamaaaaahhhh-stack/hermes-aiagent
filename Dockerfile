FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV PATH="/usr/bin:/usr/local/bin:${PATH}"
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core ca-certificates git && test -x /usr/bin/git && rm -rf /var/lib/apt/lists/* && useradd --create-home --uid 1000 app
WORKDIR /workspace
COPY requirements-cloudshell.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt
COPY --chown=app:app . /workspace
RUN mkdir -p /workspace/growth_workspace/footage /workspace/logs /workspace/.private/youtube && chown -R app:app /workspace
USER app
CMD ["python", "orchestrator.py"]
