# PHP SDK worker for the worker resilience check. composer.lock pins the
# published package and its dependencies; Composer installs exactly those
# dist archives, and the runtime image has no Composer.
FROM composer:2@sha256:d301f89c4b4af25be5c735b80cac42e3caaa06c638006b10fa81ab39c4d92646 AS vendor
WORKDIR /app
COPY composer.json composer.lock ./
RUN composer install --no-interaction --prefer-dist --no-dev --no-scripts --optimize-autoloader \
    && composer show durable-workflow/sdk \
    && ! composer show durable-workflow/workflow

FROM php:8.4-cli@sha256:97629426f6d3c1ba775118d436d47081b91b2be1e78f5d2beddf379c845ab990
# The worker runs activities in a child process, which needs pcntl.
RUN docker-php-ext-install pcntl
WORKDIR /app
COPY --from=vendor /app/vendor ./vendor
COPY worker.php ./
USER 65534:65534
ENTRYPOINT ["php", "/app/worker.php"]
