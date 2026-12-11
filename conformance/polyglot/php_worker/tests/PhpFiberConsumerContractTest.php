<?php

declare(strict_types=1);

namespace Conformance\Polyglot\Tests;

use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class PhpFiberConsumerContractTest extends TestCase
{
    private const string GENERATOR_TYPE_PATTERN = '/(?<![A-Za-z0-9_\\\\])\\\\?Generator\b/i';

    #[DataProvider('serviceModePhpSourceProvider')]
    public function test_service_mode_workflows_reject_generator_syntax(string $path): void
    {
        $source = (string) file_get_contents($path);
        $relativePath = basename(dirname($path)).'/'.basename($path);

        $this->assertDoesNotMatchRegularExpression(
            self::GENERATOR_TYPE_PATTERN,
            $source,
            "{$relativePath} must use ordinary Fiber workflow return values.",
        );
        $this->assertDoesNotMatchRegularExpression(
            '/\byield(?:\s+from)?\s+\$[A-Za-z_][A-Za-z0-9_]*->/',
            $source,
            "{$relativePath} must call WorkflowContext operations directly.",
        );
    }

    #[DataProvider('builtinGeneratorTypeProvider')]
    public function test_generator_guard_covers_builtin_type_spellings(string $returnType): void
    {
        $this->assertMatchesRegularExpression(
            self::GENERATOR_TYPE_PATTERN,
            "function workflow(): {$returnType} {}",
        );
    }

    /** @return array<string, array{string}> */
    public static function builtinGeneratorTypeProvider(): array
    {
        return [
            'unqualified' => ['Generator'],
            'fully qualified' => ['\\Generator'],
            'case-insensitive unqualified' => ['gEnErAtOr'],
            'case-insensitive fully qualified' => ['\\gEnErAtOr'],
        ];
    }

    /** @return iterable<string, array{string}> */
    public static function serviceModePhpSourceProvider(): iterable
    {
        $root = getenv('POLYGLOT_ROOT');
        $root = is_string($root) && $root !== '' ? $root : dirname(__DIR__, 2);

        yield 'php_worker/worker.php' => [$root.'/php_worker/worker.php'];
    }
}
