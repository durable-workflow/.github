<?php

declare(strict_types=1);

// Replay the shared replay-clock vectors through the installed PHP service SDK.
// Reads the vectors JSON from argv[1]; prints one JSON object mapping each case
// id to its observations. Times are UTC RFC 3339 with six fractional digits
// and Z; an unavailable read is null.

require_once __DIR__.'/vendor/autoload.php';

use Composer\InstalledVersions;
use DurableWorkflow\Client;
use DurableWorkflow\Codec\AvroPayloadCodec;
use DurableWorkflow\Exception\ReplayClockUnavailable;
use DurableWorkflow\Testing\InMemoryTransport;
use DurableWorkflow\Testing\WorkerTestHarness;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\WorkflowContext;

const GROUPED_CHILD_SCHEMA = 'durable-workflow.replay-clock-grouped-child-conformance/v1';
const MIXED_GROUP_SCHEMA = 'durable-workflow.replay-clock-mixed-group-conformance/v1';
const SELECTION_SCHEMA = 'durable-workflow.replay-clock-selection-conformance/v1';
const CONDITION_SCHEMA = 'durable-workflow.replay-clock-condition-conformance/v1';
const CONDITION_READS = ['after_selection', 'after_satisfied', 'after_native_timeout', 'after_core_timeout',
    'after_late_timeout', 'after_second_satisfied'];

$vectors = json_decode((string) file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR);
$schema = $vectors['schema'];
$spec = $vectors['workflow'];

$read = static function (WorkflowContext $context): ?string {
    try {
        return $context->replayNow()->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d\TH:i:s.u\Z');
    } catch (ReplayClockUnavailable) {
        return null;
    }
};

$client = new Client('http://durable-workflow.test', transport: new InMemoryTransport());
$worker = (new Worker($client, 'conformance', workerId: 'conformance'))
    ->registerWorkflow($spec['type'], static function (WorkflowContext $context) use ($read, $schema, $spec): array {
        if ($schema === CONDITION_SCHEMA) {
            $members = [];
            foreach ($spec['members'] as $member) {
                $members[$member['key']] = $context->deferActivity($member['activity_type']);
            }
            $selection = $context->select($members);
            $reads = [$read($context)];
            $results = [];
            foreach ($spec['waits'] as $wait) {
                $results[] = $context->waitCondition(static fn (): bool => false, key: $wait['key'],
                    timeout: $wait['timeout_seconds']);
                $reads[] = $read($context);
            }

            return ['winner' => $selection->key, 'results' => $results, ...array_combine(CONDITION_READS, $reads),
                'repeated_reads_equal' => $read($context) === $reads[array_key_last($reads)]];
        }
        if ($schema === SELECTION_SCHEMA) {
            $members = [];
            foreach ($spec['members'] as $member) {
                $members[$member['key']] = $context->deferActivity($member['activity_type']);
            }
            $selection = $context->select($members);
            $after = $read($context);

            return ['winner' => $selection->key, 'time' => $after, 'unchanged_prefix' => $read($context) === $after];
        }
        if ($schema === MIXED_GROUP_SCHEMA) {
            $results = $context->all([
                $context->deferActivity($spec['activity_type']),
                $context->deferTimer($spec['timer_seconds']),
            ]);
            $after = $read($context);

            return ['members' => count($results), 'time' => $after, 'unchanged_prefix' => $read($context) === $after];
        }
        $entry = $read($context);
        $repeated = $read($context) === $entry;
        if ($schema === GROUPED_CHILD_SCHEMA) {
            $childType = $spec['child_workflow_type'];
            $context->all([
                $context->deferChildWorkflow($childType, [0]),
                $context->deferChildWorkflow($childType, [1]),
            ]);
            $afterDistinct = $read($context);
            $repeatedDistinct = $read($context) === $afterDistinct;
            $context->all([
                $context->deferChildWorkflow($childType, [2]),
                $context->deferChildWorkflow($childType, [3]),
            ]);
            $afterTie = $read($context);
            $repeatedTie = $read($context) === $afterTie;

            return [
                'entry' => $entry,
                'repeated_reads_equal' => $repeated,
                'after_distinct_group' => $afterDistinct,
                'repeated_after_distinct_equal' => $repeatedDistinct,
                'after_tie_group' => $afterTie,
                'repeated_after_tie_equal' => $repeatedTie,
            ];
        }
        $context->activity($spec['activity_type'], []);
        $afterActivity = $read($context);
        if ($afterActivity === null) {
            throw new RuntimeException('The activity did not advance the replay clock');
        }
        $current = $afterActivity;
        $repeated = $repeated && $read($context) === $current;
        $timerReads = [];
        while ($current < $spec['deadline_at']) {
            $context->sleep($spec['timer_seconds']);
            $afterTimer = $read($context);
            if ($afterTimer === null || $afterTimer <= $current) {
                throw new RuntimeException('The timer did not advance the replay clock');
            }
            $current = $afterTimer;
            $repeated = $repeated && $read($context) === $current;
            $timerReads[] = $current;
        }

        return [
            'entry' => $entry,
            'repeated_reads_equal' => $repeated,
            'after_activity' => $afterActivity,
            'after_timer' => $current,
            'timer_reads' => $timerReads,
        ];
    });
$harness = new WorkerTestHarness($worker);
$codec = new AvroPayloadCodec();

$micros = static function (?string $text): ?int {
    if ($text === null) {
        return null;
    }
    $time = DateTimeImmutable::createFromFormat('Y-m-d\TH:i:s.u\Z', $text, new DateTimeZone('UTC'));

    return $time === false ? null : (int) $time->format('U') * 1_000_000 + (int) $time->format('u');
};

$observations = [];
foreach ($vectors['cases'] as $case) {
    $task = ['workflow_id' => $spec['workflow_id'], 'run_id' => $spec['run_id']];
    if (array_key_exists('replay_clock', $case)) {
        $task['replay_clock'] = $case['replay_clock'];
    }
    $result = $harness->runWorkflow($spec['type'], $spec['input'], $vectors['history'], $task);
    $last = $result->commands[array_key_last($result->commands)] ?? null;
    if (count($result->commands) !== 1 || ($last['type'] ?? null) !== 'complete_workflow') {
        fwrite(STDERR, "{$case['id']}: expected one complete_workflow command\n");
        exit(1);
    }
    $observed = $codec->decodeEnvelope($last['result']);
    if ($schema !== MIXED_GROUP_SCHEMA && $schema !== SELECTION_SCHEMA && $schema !== CONDITION_SCHEMA) {
        [$startKey, $endKey] = $schema === GROUPED_CHILD_SCHEMA
            ? ['after_distinct_group', 'after_tie_group']
            : ['after_activity', 'after_timer'];
        $start = $micros($observed[$startKey]);
        $end = $micros($observed[$endKey]);
        $observed['elapsed_microseconds'] = $start === null || $end === null ? null : $end - $start;
    }
    $observations[$case['id']] = $observed;
}

echo json_encode([
    'binding' => 'php',
    'sdk_version' => InstalledVersions::getPrettyVersion('durable-workflow/sdk'),
    'observations' => $observations,
], JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";
