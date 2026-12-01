# GENERATED from the backend configuration of FeatureMesh's own test campaigns. Do not edit.
ARG POSTGRES_VERSION
FROM postgres:${POSTGRES_VERSION}
RUN apt-get update \
    && apt-get install --no-install-recommends -y "postgresql-${PG_MAJOR}-postgis-3" \
    && rm -rf /var/lib/apt/lists/*
RUN printf 'CREATE EXTENSION IF NOT EXISTS postgis;\nCREATE EXTENSION IF NOT EXISTS fuzzystrmatch;\nCREATE EXTENSION IF NOT EXISTS pgcrypto;\n' > /docker-entrypoint-initdb.d/10-extensions.sql
