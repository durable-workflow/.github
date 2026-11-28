#!/usr/bin/env python3
"""Run the Composer trust controls and produce coverage in pinned PHP."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PHP_IMAGE = 'docker.io/library/php:8.3.37-cli-bookworm@sha256:ab657f49471efd8ec265ce14ee20a855e19aee3f3ed3c55910528dab9fa3ffd8'
XDEBUG_COMMIT = '127bbcb980400752221cfaa54bdc1420e6ef3c12'  # Xdebug 3.5.3
TOOLS = {
    'composer.phar': (
        'https://getcomposer.org/download/2.10.3/composer.phar',
        '7a2d379d5b8ffdaa028580ef26494c36d2feef4b178d3dd1473a4dbc5e17c8d6',
    ),
    'phpunit.phar': (
        'https://phar.phpunit.de/phpunit-11.5.57.phar',
        'c704fdd37c6c6ab7adb386f31b4e186cd51156801fa9028b5ea8099a2cd7f106',
    ),
}
TRUST_VARIABLES = (
    'DW_CI_CA_SHA256', 'SSL_CERT_FILE', 'CURL_CA_BUNDLE', 'GIT_SSL_CAINFO',
    'COMPOSER_CAFILE', 'SSL_CERT_DIR', 'GIT_SSL_CAPATH', 'COMPOSER_CAPATH',
    'REQUESTS_CA_BUNDLE', 'PIP_CERT', 'NPM_CONFIG_CAFILE', 'CARGO_HTTP_CAINFO',
    'CARGO_HTTP_PROXY_CAINFO',
)


def run(*command, **options):
    return subprocess.run(command, check=True, timeout=180, **options)


def mount(source, destination, writable=False):
    mode = '' if writable else ',readonly'
    return ('--mount', f'type=bind,src={source},dst={destination}{mode}')


def container(purpose, memory, workdir, options, command):
    prefix = os.environ.get('DW_PHP_COMPOSER_TRUST_CONTAINER_PREFIX', 'dw-composer-trust')
    name = f'{prefix}-{purpose}-{os.getpid()}'
    try:
        run('docker', 'run', '--rm', '--init', '--network', 'none', '--cpus', '2',
            '--memory', memory, '--pids-limit', '128', '--user', f'{os.getuid()}:{os.getgid()}',
            '--name', name, '--workdir', workdir, *options, '--entrypoint', 'sh', PHP_IMAGE, '-ec', command)
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        subprocess.run(('docker', 'rm', '-f', name), check=False, timeout=15, capture_output=True)
        raise


def fetch_tools(tools):
    checksums = []
    for filename, (url, expected) in TOOLS.items():
        path = tools / filename
        run('curl', '-fsS', '--proto', '=https', '--connect-timeout', '8', '--max-time', '45',
            url, '-o', path)
        with path.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != expected:
            raise SystemExit(f'{filename} SHA-256 differs from the pinned release')
        checksums.append(f'{expected}  {filename}\n')
    (tools / 'files.sha256').write_text(''.join(checksums), encoding='ascii')


def build_xdebug(scratch, tools):
    git, source, archive = (scratch / name for name in ('git', 'xdebug', 'xdebug.tar'))
    source.mkdir()
    run('git', 'init', '-q', git)
    run('git', '-C', git, 'fetch', '-q', '--depth', '1',
        'https://github.com/xdebug/xdebug.git', XDEBUG_COMMIT)
    fetched = run('git', '-C', git, 'rev-parse', 'FETCH_HEAD', capture_output=True, text=True)
    if fetched.stdout.strip() != XDEBUG_COMMIT:
        raise SystemExit('Xdebug source differs from the pinned commit')
    run('git', '-C', git, 'archive', '-o', archive, XDEBUG_COMMIT)
    with tarfile.open(archive) as package:
        package.extractall(source, filter='data')
    container('xdebug', '1g', '/tmp', (
        *mount(source, '/xdebug-source'), *mount(tools, '/tools', writable=True),
    ), '''
        mkdir xdebug
        cp -R /xdebug-source/. xdebug
        cd xdebug
        phpize
        ./configure --enable-xdebug
        make -j2
        cp modules/xdebug.so /tools/xdebug.so
    ''')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('test', 'coverage'), nargs='?', default='coverage')
    with_coverage = parser.parse_args().mode == 'coverage'
    bundle = os.environ['COMPOSER_CAFILE']
    roots = os.environ['COMPOSER_CAPATH']
    if not os.environ.get('DW_CI_CA_SHA256'):
        raise SystemExit('Use the authenticated CI CA bundle')
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        tools, coverage = scratch / 'tools', scratch / 'coverage'
        tools.mkdir()
        fetch_tools(tools)
        coverage_options = ()
        if with_coverage:
            coverage.mkdir()
            build_xdebug(scratch, tools)
            coverage_options = (*mount(coverage, '/coverage', writable=True), '--env', 'XDEBUG_MODE=coverage')
        trust = [part for name in TRUST_VARIABLES for part in ('--env', name)]
        container('test', '512m', ROOT, (
            *mount(ROOT, ROOT), *mount(tools, '/tools'),
            *mount(bundle, bundle), *mount(roots, roots), *trust,
            '--env', 'COMPOSER_HOME=/tmp/composer', '--env', 'COMPOSER_BINARY=/tools/composer.phar',
            *coverage_options,
        ), '''
            (cd /tools && sha256sum --check --strict files.sha256)
            php .github/actions/verify-composer-trust/verify.php "$COMPOSER_BINARY" .
            set -- /tools/phpunit.phar --configuration phpunit-composer-trust.xml --do-not-cache-result
            if [ "${XDEBUG_MODE:-}" = coverage ]; then
              exec php -d zend_extension=/tools/xdebug.so "$@" --coverage-clover /coverage/composer-trust-coverage.xml
            fi
            exec php "$@"
        ''')
        if with_coverage:
            (ROOT / 'build').mkdir(exist_ok=True)
            shutil.copyfile(coverage / 'composer-trust-coverage.xml', ROOT / 'build/composer-trust-coverage.xml')


if __name__ == '__main__':
    main()
