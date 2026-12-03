<?php

declare(strict_types=1);

final class InvalidInstalledSources extends RuntimeException
{
}

function verifiedSourceDigest(?string $installPath, string|false $entryPoint): string
{
    $root = $installPath === null ? false : realpath($installPath.'/src');
    if ($root === false || $entryPoint !== $root.DIRECTORY_SEPARATOR.'Client.php') {
        throw new InvalidInstalledSources('Composer loads the SDK from outside the installed package');
    }

    $directory = new RecursiveDirectoryIterator($root, FilesystemIterator::SKIP_DOTS);
    $entries = new RecursiveIteratorIterator($directory, RecursiveIteratorIterator::SELF_FIRST);
    $files = [];
    foreach ($entries as $entry) {
        if ($entry->isLink()) {
            throw new InvalidInstalledSources('installed PHP sources must be regular files');
        }
        if ($entry->isFile()) {
            $name = str_replace(DIRECTORY_SEPARATOR, '/', substr($entry->getPathname(), strlen($root) + 1));
            $files[$name] = hash_file('sha256', $entry->getPathname());
        }
    }
    ksort($files, SORT_STRING);
    $manifest = '';
    foreach ($files as $name => $digest) {
        $manifest .= "$name\0$digest\n";
    }

    return hash('sha256', $manifest);
}
