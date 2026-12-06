# Airflow for Imari (LOCAL DEVELOPMENT). Built by: docker compose --profile airflow up -d --build
#
# Two Python environments in one image, on purpose:
#   * Airflow's own (the base image), pinned by Airflow's official constraints;
#   * /opt/imari/venv for Imari (dbt, fastembed, SQLAlchemy...), which the tasks run as a command.
# So the two dependency sets never conflict, and upgrading one never breaks the other.
# The repository itself is mounted at /opt/imari/src (see docker-compose.yml): code changes need no rebuild.
FROM apache/airflow:3.4.0-python3.12

USER root
RUN mkdir -p /opt/imari/cache && chown -R airflow:0 /opt/imari
USER airflow

COPY --chown=airflow:0 requirements.txt /opt/imari/requirements.txt
RUN python -m venv /opt/imari/venv \
 && /opt/imari/venv/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/imari/venv/bin/pip install --no-cache-dir -r /opt/imari/requirements.txt

ENV IMARI_HOME=/opt/imari/src \
    IMARI_PYTHON=/opt/imari/venv/bin/python \
    FASTEMBED_CACHE=/opt/imari/cache/fastembed
