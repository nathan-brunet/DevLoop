# This image is built only after an operator has generated and reviewed the
# real toolchain/composer.lock described in docker/laravel-api/README.md.
# No target project manifest is ever copied into this build context.
FROM php:8.4-cli-bookworm AS composer-base

ARG COMPOSER_VERSION=2.11.4

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        git \
        libcurl4-openssl-dev \
        libonig-dev \
        libsqlite3-dev \
        libxml2-dev \
        libzip-dev \
        unzip \
    && docker-php-ext-configure pdo_mysql --with-pdo-mysql=mysqlnd \
    && docker-php-ext-install -j"$(nproc)" curl dom mbstring pdo_mysql pdo_sqlite xml zip \
    && rm -rf /var/lib/apt/lists/*

# Composer is copied from an exact official binary-image tag, rather than
# fetched by an installation script.  The ARG is retained for auditability.
COPY --from=composer/composer:2.11.4-bin /composer /usr/local/bin/composer
RUN test "$COMPOSER_VERSION" = "2.11.4" \
    && composer --version \
    && for extension in curl dom mbstring PDO pdo_mysql pdo_sqlite xml zip; do php -m | grep -Fx "$extension"; done

WORKDIR /opt/devloop-laravel-toolchain

# This target deliberately contains no dependency install.  It is the
# explicit environment used by an operator to resolve composer.lock.
FROM composer-base AS resolver
COPY docker/laravel-api/toolchain/composer.json ./composer.json

# Build dependencies only from the DevLoop-owned manifest and reviewed lock.
FROM composer-base AS dependencies
COPY docker/laravel-api/toolchain/composer.json docker/laravel-api/toolchain/composer.lock ./
RUN composer validate --strict --no-check-publish \
    && composer install --no-interaction --no-progress --prefer-dist --no-scripts --no-plugins

FROM composer-base AS final
LABEL io.devloop.laravel-api-contract="devloop-laravel-api-toolchain-v1"

COPY docker/laravel-api/toolchain/composer.json docker/laravel-api/toolchain/composer.lock ./
COPY --from=dependencies /opt/devloop-laravel-toolchain/vendor ./vendor
# The DevLoop package is copied outside every future target snapshot.  It is
# reserved for the deterministic validator introduced by later milestones.
COPY devloop /opt/devloop/devloop
COPY docker/laravel-api/laravel_phpunit_runner.php /opt/devloop/laravel_phpunit_runner.php

ENV COMPOSER_HOME=/tmp/composer \
    PATH=/opt/devloop-laravel-toolchain/vendor/bin:/usr/local/bin:/usr/bin:/bin
USER 65534:65534
