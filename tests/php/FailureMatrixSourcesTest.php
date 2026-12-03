<?php

declare(strict_types=1);

use PHPUnit\Framework\TestCase;

require_once dirname(__DIR__, 2).'/conformance/failures/pairwise/php_source.php';

final class FailureMatrixSourcesTest extends TestCase
{
    private string $root;
    private string $entryPoint;

    protected function setUp(): void
    {
        $this->root = sys_get_temp_dir().'/failure-matrix-'.bin2hex(random_bytes(8));
        mkdir($this->root.'/src/nested', 0700, recursive: true);
        $this->entryPoint = $this->root.'/src/Client.php';
        file_put_contents($this->entryPoint, 'fixture client');
        file_put_contents($this->root.'/src/nested/Value.php', 'fixture value');
    }

    protected function tearDown(): void
    {
        $directory = new RecursiveDirectoryIterator($this->root, FilesystemIterator::SKIP_DOTS);
        $entries = new RecursiveIteratorIterator($directory, RecursiveIteratorIterator::CHILD_FIRST);
        foreach ($entries as $entry) {
            if ($entry->isDir() && !$entry->isLink()) {
                rmdir($entry->getPathname());
            } else {
                unlink($entry->getPathname());
            }
        }
        rmdir($this->root);
    }

    public function testDigestIncludesEverySourceFileInPathOrder(): void
    {
        $client = hash('sha256', 'fixture client');
        $value = hash('sha256', 'fixture value');
        $expected = hash('sha256', "Client.php\0$client\nnested/Value.php\0$value\n");
        self::assertSame($expected, verifiedSourceDigest($this->root, $this->entryPoint));

        file_put_contents($this->root.'/src/nested/Value.php', 'edited fixture value');
        self::assertNotSame($expected, verifiedSourceDigest($this->root, $this->entryPoint));
    }

    public function testRefusesAnEntrypointOutsideTheInstalledTree(): void
    {
        $this->expectException(InvalidInstalledSources::class);
        $this->expectExceptionMessage('outside the installed package');
        verifiedSourceDigest($this->root, $this->root.'/foreign/Client.php');
    }

    public function testRefusesLinkedSourceFiles(): void
    {
        symlink($this->entryPoint, $this->root.'/src/Linked.php');
        $this->expectException(InvalidInstalledSources::class);
        $this->expectExceptionMessage('must be regular files');
        verifiedSourceDigest($this->root, $this->entryPoint);
    }
}
