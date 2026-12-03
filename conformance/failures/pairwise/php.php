<?php

declare(strict_types=1);

use DurableWorkflow\Client;
use Composer\InstalledVersions;
use DurableWorkflow\Codec\AvroMapValue;
use DurableWorkflow\Codec\AvroPayloadCodec;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\WorkflowContext;

const WORKFLOW = 'conformance.failure.workflow';
const ACTIVITY = 'conformance.failure.activity';

require_once $argv[1];
require_once __DIR__.'/php_source.php';

final class InvalidFixtureObservation extends RuntimeException
{
}

if ($argv[2] === 'identity') {
    $manifest = dirname($argv[1]).'/composer/installed.json';
    $installed = json_decode(file_get_contents($manifest), true, flags: JSON_THROW_ON_ERROR);
    $package = array_column($installed['packages'], null, 'name')['durable-workflow/sdk'] ?? [];
    echo json_encode([
        'version' => InstalledVersions::getPrettyVersion('durable-workflow/sdk'),
        'reference' => InstalledVersions::getReference('durable-workflow/sdk'),
        'dist_reference' => $package['dist']['reference'] ?? null,
        'dist_type' => $package['dist']['type'] ?? null,
        'installation_source' => $package['installation-source'] ?? null,
        'archive_sha256' => hash_file('sha256', getenv('DW_MATRIX_PACKAGE_ARCHIVE')),
        'sources_sha256' => verifiedSourceDigest(
            InstalledVersions::getInstallPath('durable-workflow/sdk'),
            (new ReflectionClass(Client::class))->getFileName(),
        ),
    ], JSON_THROW_ON_ERROR), PHP_EOL;
    exit(0);
}

$endpoint = getenv('DW_REPLAY_ENDPOINT');
$token = file_get_contents(getenv('DW_REPLAY_TOKEN_FILE'));
$client = new Client($endpoint, token: $token);

if ($argv[2] === 'worker') {
    $worker = Worker::create($client, $argv[4]);
    if ($argv[3] === 'activity') {
        $worker->registerActivity(ACTIVITY, static function (ActivityContext $context, AvroMapValue $input): never {
            if ($context->activityType !== ACTIVITY || count($input) !== 0) {
                throw new InvalidFixtureObservation('expected the matrix activity and one empty map');
            }
            $inner = ActivityFailure::nonRetryable('ledger.period_closed', 'The ledger period is closed', 7);
            $wrapper = new RuntimeException('Failed to check ledger', previous: $inner);
            throw new ActivityFailure('billing.invoice_error', 'The invoice could not be posted', previous: $wrapper);
        });
    } elseif ($argv[3] === 'workflow') {
        $worker->registerWorkflow(WORKFLOW, static function (WorkflowContext $context, array $request): array {
            try {
                $context->activity(ACTIVITY, [AvroMapValue::fromPairs([])], [
                    'queue' => $request['activity_queue'],
                    'retry_policy' => ['max_attempts' => 2, 'backoff_seconds' => [0]],
                ]);
            } catch (ActivityFailed $failure) {
                return [
                    'exception_type' => $failure->failureType,
                    'message' => $failure->getMessage(),
                    'non_retryable' => $failure->nonRetryable,
                    'details_value' => (new AvroPayloadCodec())->decodeEnvelope($failure->failure['exception']['details'] ?? null),
                ];
            }
            throw new InvalidFixtureObservation('expected application failure');
        });
    } else {
        throw new InvalidArgumentException('unknown worker role');
    }
    $worker->run(1);
} elseif ($argv[2] === 'run') {
    [, , , $workflowQueue, $activityQueue, $workflowId] = $argv;
    $handle = $client->startWorkflow(WORKFLOW, $workflowId, $workflowQueue, [['activity_queue' => $activityQueue]]);
    $observed = $handle->resultOfSelectedRun(30, 0.2);
    echo json_encode([
        'workflow_id' => $handle->workflowId,
        'run_id' => $handle->selectedRunId,
        'observed' => $observed,
    ], JSON_THROW_ON_ERROR), PHP_EOL;
} else {
    throw new InvalidArgumentException('unknown adapter command');
}
