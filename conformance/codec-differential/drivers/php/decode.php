<?php

// Runs the PHP SDK's Avro Value decoder over a corpus of payload blobs and
// prints each outcome in the differential harness format.

declare(strict_types=1);

require_once __DIR__ . '/vendor/autoload.php';

use DurableWorkflow\Codec\AvroBinaryValue;
use DurableWorkflow\Codec\AvroMapValue;
use DurableWorkflow\Codec\AvroPayloadCodec;

function canonical(mixed $value): array
{
    if ($value === null) {
        return ['null' => null];
    }
    if (is_bool($value)) {
        return ['boolean' => $value];
    }
    if (is_int($value)) {
        return ['long' => (string) $value];
    }
    if (is_float($value)) {
        return ['double' => bin2hex(pack('E', $value))];
    }
    if ($value instanceof AvroBinaryValue) {
        return ['bytes' => bin2hex($value->bytes)];
    }
    if (is_string($value)) {
        return ['string' => $value];
    }
    if ($value instanceof AvroMapValue) {
        return ['map' => array_map(
            static fn (array $pair): array => [$pair[0], canonical($pair[1])],
            $value->pairs,
        )];
    }
    if (is_array($value) && array_is_list($value)) {
        return ['array' => array_map(canonical(...), $value)];
    }
    if (is_array($value)) {
        $entries = [];
        foreach ($value as $key => $item) {
            $entries[] = [(string) $key, canonical($item)];
        }

        return ['map' => $entries];
    }
    throw new LogicException('unexpected decoded PHP value ' . get_debug_type($value));
}

if ($argc !== 1) {
    fwrite(STDERR, "usage: decode.php < CORPUS.json\n");
    exit(2);
}

$corpus = json_decode((string) stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
$codec = new AvroPayloadCodec();
$results = [];
$warnings = [];
// A PHP warning or notice raised while decoding is recorded with the case
// instead of being printed into the JSON output.
set_error_handler(static function (int $severity, string $message) use (&$warnings): bool {
    $warnings[] = $message;

    return true;
});
foreach ($corpus['cases'] as $case) {
    $warnings = [];
    try {
        $value = $codec->decode($case['blob']);
        $results[] = ['id' => $case['id'], 'accepted' => true, 'value' => canonical($value)];
    } catch (Throwable $error) {
        $message = $error->getMessage();
        $code = preg_match('/^([a-z][a-z0-9_]*)(?::|$)/', $message, $match) === 1 ? $match[1] : 'untyped_error';
        $results[] = [
            'id' => $case['id'],
            'accepted' => false,
            'code' => $code,
            'message' => get_class($error) . ': ' . $message,
        ];
    }
    if ($warnings !== []) {
        $results[array_key_last($results)]['warnings'] = $warnings;
    }
}

echo json_encode(
    ['sdk' => 'php', 'results' => $results],
    JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_PRESERVE_ZERO_FRACTION,
    // A Value can have 1,024 levels, each of them up to three in JSON.
    4096,
), "\n";
