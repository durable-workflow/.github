# Framework-neutral PHP worker for the standalone Durable Workflow server.
# The build context is php_worker, so no Laravel application source
# or embedded Workflow engine package is available to this image.
FROM php:8.4-cli AS base

# No APT download retries before the first networked apt-get: CVE-2026-109518
# (durable-workflow/.github#295).
RUN echo 'Acquire::Retries "0";' > /etc/apt/apt.conf.d/99-no-retries
RUN apt-get update && apt-get install -y \
    libcurl4-openssl-dev unzip \
    && docker-php-ext-install curl pcntl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=composer:2 /usr/bin/composer /usr/bin/composer

WORKDIR /app

FROM base AS worker

ARG DURABLE_WORKFLOW_PHP_SDK_VERSION

COPY composer.json composer.lock ./
RUN composer install --no-interaction --prefer-dist --optimize-autoloader \
    && composer show durable-workflow/sdk "$DURABLE_WORKFLOW_PHP_SDK_VERSION" \
    && ! composer show durable-workflow/workflow \
    && ! composer show laravel/framework

COPY worker.php ./
COPY child_workflows.php ./
COPY timer_upgrades.php ./
COPY php_created_rust_schedule.php ./
COPY schedule_backfill.php ./
COPY update_client.php ./
COPY cancellation_client.php ./
COPY task_codec_rejection_probe.php ./
COPY activity_recovery_worker.php ./
COPY rust_search_attributes.php ./
COPY replay_fixtures ./replay_fixtures

RUN php worker.php --mode=replay-fixtures

USER 65532:65532
CMD ["php", "/app/worker.php"]

# Contract tests run only when this stage is selected. The named
# `polyglot` build context supplies the Python and Rust replay fixtures.
FROM worker AS contracts
USER root
RUN composer require --dev --no-interaction --prefer-dist "phpunit/phpunit:^12.0"
COPY --from=polyglot qualified-artifact-tuple.json /polyglot/
COPY --from=polyglot python_workflow/replay_fixtures /polyglot/python_workflow/replay_fixtures
COPY --from=polyglot rust_worker/replay_fixtures /polyglot/rust_worker/replay_fixtures
COPY tests ./tests
RUN ln -s /app /polyglot/php_worker \
    && POLYGLOT_ROOT=/polyglot vendor/bin/phpunit --do-not-cache-result tests

FROM worker
