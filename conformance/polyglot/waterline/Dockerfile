# Minimal Laravel host for Waterline. Waterline reads runs through the Server
# API, and /polyglot/conformance/artifacts reports the installed PHP artifacts.
# This image is deliberately separate from the framework-neutral PHP worker.
FROM php:8.4-cli AS base

# No APT download retries before the first networked apt-get: CVE-2026-109518
# (durable-workflow/.github#295).
RUN echo 'Acquire::Retries "0";' > /etc/apt/apt.conf.d/99-no-retries
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl libzip-dev unzip \
    && docker-php-ext-install bcmath pcntl pdo_mysql zip \
    && rm -rf /var/lib/apt/lists/*

COPY --from=composer:2 /usr/bin/composer /usr/bin/composer

WORKDIR /app

FROM base

ARG DURABLE_WORKFLOW_PHP_SDK_PIN=
ARG DURABLE_WORKFLOW_PHP_SDK_VERSION
ARG DURABLE_WORKFLOW_WORKFLOW_PIN=
ARG DURABLE_WORKFLOW_WATERLINE_PIN=
ARG DURABLE_WORKFLOW_WORKFLOW_VERSION
ARG DURABLE_WORKFLOW_WATERLINE_VERSION

# The lock matches the qualified tuple. A different selected tuple resolves
# only the three Durable Workflow packages on this image's PHP.
COPY composer.json composer.lock install-composer-artifacts.sh ./
RUN bash install-composer-artifacts.sh

COPY artisan ./
COPY app ./app
COPY bootstrap ./bootstrap
COPY config ./config
COPY public ./public
COPY routes ./routes
RUN mkdir -p storage/framework/cache/data storage/framework/sessions \
        storage/framework/views storage/logs bootstrap/cache \
    && composer dump-autoload --optimize --no-dev \
    && php artisan vendor:publish --tag=waterline-assets --force \
    && chown -R 65532:65532 storage bootstrap/cache

USER 65532:65532
CMD ["php", "artisan", "serve", "--host=0.0.0.0", "--port=8081"]
