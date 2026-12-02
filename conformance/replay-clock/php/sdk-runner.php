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
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\Replayer;
use DurableWorkflow\Worker\WorkflowContext;

const GROUPED_CHILD_SCHEMA = 'durable-workflow.replay-clock-grouped-child-conformance/v1';
const MIXED_GROUP_SCHEMA = 'durable-workflow.replay-clock-mixed-group-conformance/v1';
const SELECTION_SCHEMA = 'durable-workflow.replay-clock-selection-conformance/v1';
const CONDITION_SCHEMA = 'durable-workflow.replay-clock-condition-conformance/v1';
const RESOLUTION_SCHEMA = 'durable-workflow.replay-clock-condition-resolution-conformance/v1';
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

if ($schema === RESOLUTION_SCHEMA) {
    exit(resolutionMain($argv, $vectors, $read));
}

/**
 * The condition-resolution workflows this SDK can author (.github#525). The
 * PHP SDK has no concurrent workflow branch, so `timer-pass` and `two-waits`
 * are not applicable.
 *
 * @param array<string, mixed> $spec
 * @return array<string, Closure>
 */
function resolutionWorkflows(array $spec, Closure $read): array
{
    $activity = $spec['activity_type'];
    $key = $spec['condition_key'];
    $approve = $spec['approve_signal'];
    $echo = static fn (WorkflowContext $context, mixed $value, string $queue): mixed
        => $context->activity($activity, [$value], ['queue' => $queue]);
    $approved = static fn (WorkflowContext $context): Closure
        => static fn (): bool => $context->signals($approve) !== [];
    $signalWait = static fn (?int $timeout): Closure
        => static function (WorkflowContext $context, string $activities) use ($read, $echo, $approved, $key, $timeout): array {
            $echo($context, 'anchor', $activities);
            $before = $read($context);
            $satisfied = $context->waitCondition($approved($context), key: $key, timeout: $timeout);
            $after = $read($context);
            $repeated = $read($context) === $after;
            $echoed = $echo($context, $after, $activities);

            return ['before' => $before, 'satisfied' => $satisfied, 'after' => $after, 'echoed' => $echoed,
                'repeated_reads_equal' => $repeated];
        };

    return [
        'signal' => $signalWait(null),
        'timed-signal' => $signalWait($spec['timed_wait_timeout_seconds']),
        'fired-then-live' => static function (WorkflowContext $context, string $activities) use ($read, $echo, $approved, $key, $spec): array {
            $echo($context, 'anchor', $activities);
            $before = $read($context);
            $fired = $context->waitCondition(static fn (): bool => false, key: $spec['fired_condition_key'],
                timeout: $spec['fired_wait_timeout_seconds']);
            $afterFired = $read($context);
            $satisfied = $context->waitCondition($approved($context), key: $key);
            $after = $read($context);
            $repeated = $read($context) === $after;
            $echoed = $echo($context, $after, $activities);

            return ['before' => $before, 'fired_satisfied' => $fired, 'after_fired' => $afterFired,
                'satisfied' => $satisfied, 'after' => $after, 'echoed' => $echoed, 'repeated_reads_equal' => $repeated];
        },
        'bare' => static function (WorkflowContext $context, string $activities) use ($read, $echo, $approved, $key, $spec, $activity): array {
            $selection = $context->select([
                'anchor' => $context->deferActivity($activity, ['anchor'], ['queue' => $activities]),
                'loser' => $context->deferTimer($spec['loser_timer_seconds']),
            ]);
            $before = $read($context);
            $satisfied = $context->waitCondition($approved($context), key: $key);
            $after = $read($context);
            $repeated = $read($context) === $after;
            // The wake has nothing new to send: the loser timer is still running.
            $selection->handles['loser']->await();
            $echoed = $echo($context, $after, $activities);

            return ['winner' => $selection->key, 'before' => $before, 'satisfied' => $satisfied, 'after' => $after,
                'echoed' => $echoed, 'repeated_reads_equal' => $repeated];
        },
        'ordered-update' => static function (WorkflowContext $context, string $activities) use ($read, $echo, $key, $spec): array {
            $echo($context, 'anchor', $activities);
            $before = $read($context);
            $satisfied = $context->waitCondition(static fn (): bool => $context->updates($spec['update_name']) !== [],
                key: $key, timeout: $spec['ordered_timeout_seconds']);
            $after = $read($context);
            $repeated = $read($context) === $after;
            $echoed = $echo($context, $after, $activities);

            return ['before' => $before, 'satisfied' => $satisfied, 'after' => $after, 'echoed' => $echoed,
                'repeated_reads_equal' => $repeated];
        },
    ];
}

/**
 * Replay a history through Replayer and return the decoded workflow result.
 *
 * @param list<array<string, mixed>> $history
 * @param list<mixed> $input
 */
function resolutionReplay(Closure $workflow, array $history, array $input, string $workflowId, string $runId): mixed
{
    $codec = new AvroPayloadCodec();
    $outcome = (new Replayer($codec))->replay($workflow, $history, $input, 'conformance',
        ['workflow_id' => $workflowId, 'run_id' => $runId]);
    $complete = array_values(array_filter($outcome->commands,
        static fn (array $command): bool => ($command['type'] ?? null) === 'complete_workflow'));
    if (count($outcome->commands) !== 1 || count($complete) !== 1) {
        throw new RuntimeException("{$workflowId}: expected one complete_workflow, got "
            .json_encode(array_column($outcome->commands, 'type')));
    }

    return $codec->decodeEnvelope($complete[0]['result']);
}

/**
 * Write this SDK's occurrence IDs (`<prefix><ordinal>`) into the shared history.
 *
 * @param list<array<string, mixed>> $history
 * @return list<array<string, mixed>>
 */
function resolutionIdentity(array $history, string $prefix): array
{
    foreach ($history as &$event) {
        if (array_key_exists('condition_wait_occurrence_ordinal', $event['payload'] ?? [])) {
            $event['payload']['condition_wait_occurrence_id'] = $prefix.$event['payload']['condition_wait_occurrence_ordinal'];
            unset($event['payload']['condition_wait_occurrence_ordinal']);
        }
    }
    unset($event);

    return $history;
}

/** @param array<string, mixed> $vectors */
function resolutionMain(array $argv, array $vectors, Closure $read): int
{
    $spec = $vectors['workflow'];
    $workflows = resolutionWorkflows($spec, $read);
    if (($argv[2] ?? null) === '--worker') {
        return resolutionWorker($argv, $spec, $workflows);
    }
    $observations = [];
    if (($argv[2] ?? null) === '--live' && isset($argv[4])) {
        $mode = 'live';
        $observations = resolutionLive($argv, $vectors, $workflows);
    } else {
        $mode = 'offline';
        $prefix = $vectors['binding_identity']['php']['occurrence_prefix'];
        foreach ($vectors['cases'] as $case) {
            if (!in_array('php', $case['bindings'], true)) {
                continue;
            }
            $observations[$case['id']] = resolutionReplay($workflows[$case['workflow']],
                resolutionIdentity($case['history'], $prefix), $case['input'], $case['workflow_id'], $case['run_id']);
        }
    }
    echo json_encode(['binding' => 'php', 'mode' => $mode,
        'sdk_version' => InstalledVersions::getPrettyVersion('durable-workflow/sdk'),
        'observations' => $observations], JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";

    return 0;
}

/**
 * One Worker process. It reports `registered` on stdout once registered and
 * shuts down through run()'s managed cleanup when its stop file appears.
 *
 * @param array<string, mixed> $spec
 * @param array<string, Closure> $workflows
 */
function resolutionWorker(array $argv, array $spec, array $workflows): int
{
    [, , , $url, $role, $queue, $workerId, $stopFile] = $argv;
    $token = getenv('DURABLE_WORKFLOW_AUTH_TOKEN') ?: 'test-token';
    $worker = null;
    $clock = static function () use (&$worker, $stopFile): float {
        if ($worker instanceof Worker && is_file($stopFile)) {
            $worker->requestShutdown();
        }

        return microtime(true);
    };
    $worker = new Worker(new Client($url, namespace: 'default', token: $token), $queue, workerId: $workerId,
        clock: $clock, diagnosticListener: static function (string $event): void {
            if ($event === 'worker.registered') {
                fwrite(STDOUT, "registered\n");
                fflush(STDOUT);
            }
        });
    if ($role === 'activities') {
        $worker->registerActivity($spec['activity_type'], static fn (ActivityContext $context, mixed $value): mixed => $value);
    } else {
        $type = $spec['types'][$role];
        $worker->registerWorkflow($type, $workflows[$role]);
        if ($role === 'ordered-update') {
            $worker->registerUpdate($type, $spec['update_name'],
                static fn (QueryContext $context, bool $accepted): bool => $accepted);
        } else {
            $worker->declareSignal($type, $spec['approve_signal']);
            $worker->declareSignal($type, $spec['noise_signal']);
        }
    }
    $worker->run(1);

    return 0;
}

/**
 * Run each live scenario on Native: first execution, cold replacement, offline replay of the export.
 *
 * @param array<string, mixed> $vectors
 * @param array<string, Closure> $workflows
 * @return array<string, mixed>
 */
function resolutionLive(array $argv, array $vectors, array $workflows): array
{
    [, $vectorsPath, , $url, $profile] = $argv;
    $spec = $vectors['workflow'];
    $token = getenv('DURABLE_WORKFLOW_AUTH_TOKEN') ?: 'test-token';
    $client = new Client($url, namespace: 'default', token: $token);
    $scratch = getenv('HOME') ?: sys_get_temp_dir();
    $history = static function (string $workflowId, string $runId) use ($client): array {
        $events = [];
        $page = null;
        do {
            $response = $client->workflowHistory($workflowId, $runId, 500, $page);
            foreach ($response['events'] ?? $response['history_events'] ?? [] as $event) {
                $events[] = $event;
            }
            $page = $response['next_page_token'] ?? null;
        } while (is_string($page) && $page !== '');

        return $events;
    };
    $awaitEvents = static function (string $workflowId, string $runId, string $type, int $count) use ($history): void {
        $deadline = microtime(true) + 90;
        while (true) {
            $seen = count(array_filter($history($workflowId, $runId),
                static fn (array $event): bool => ($event['event_type'] ?? $event['type'] ?? null) === $type));
            if ($seen >= $count) {
                return;
            }
            if (microtime(true) > $deadline) {
                throw new RuntimeException("{$workflowId}: fewer than {$count} {$type} events");
            }
            usleep(100_000);
        }
    };
    $start = static function (string $role, string $queue, string $workerId) use ($vectorsPath, $url, $scratch): array {
        $stop = "{$scratch}/stop-{$workerId}";
        $process = proc_open([PHP_BINARY, __FILE__, $vectorsPath, '--worker', $url, $role, $queue, $workerId, $stop],
            [0 => ['file', '/dev/null', 'r'], 1 => ['pipe', 'w'], 2 => STDERR], $pipes);
        if (!is_resource($process)) {
            throw new RuntimeException("{$workerId}: could not start the worker process");
        }
        $read = [$pipes[1]];
        $write = $except = null;
        $line = stream_select($read, $write, $except, 30) === 1 ? fgets($pipes[1]) : false;
        if ($line === false || trim($line) !== 'registered') {
            proc_terminate($process, 9);
            throw new RuntimeException("{$workerId} did not register: ".trim((string) $line));
        }

        return [$process, $pipes[1], $stop, $workerId];
    };
    $stopAll = static function (array ...$workers): void {
        foreach ($workers as [, , $stop]) {
            touch($stop);
        }
        foreach ($workers as [$process, $pipe, , $workerId]) {
            $deadline = microtime(true) + 30;
            while (proc_get_status($process)['running'] && microtime(true) < $deadline) {
                usleep(50_000);
            }
            $clean = !proc_get_status($process)['running'];
            if (!$clean) {
                proc_terminate($process, 9);
            }
            fclose($pipe);
            proc_close($process);
            if (!$clean) {
                throw new RuntimeException("{$workerId} did not stop within 30 seconds");
            }
        }
    };

    $observations = [];
    foreach ($vectors['live']['scenarios'] as $scenario) {
        if (!in_array('php', $scenario['bindings'], true) || $scenario['native_profile'] !== $profile) {
            continue;
        }
        $role = $scenario['workflow'];
        $queue = 'cr-php-'.$scenario['id'].'-'.bin2hex(random_bytes(4));
        $activities = "{$queue}-activities";
        // First execution runs until every scenario wait is open, then stops.
        $first = [$start($role, $queue, "{$queue}-first"), $start('activities', $activities, "{$queue}-activities-first")];
        $handle = $client->startWorkflow($spec['types'][$role], "{$queue}-run", $queue, [$activities]);
        $workflowId = $handle->workflowId;
        $runId = (string) $handle->selectedRunId;
        $awaitEvents($workflowId, $runId, 'ConditionWaitOpened', $scenario['opened_waits']);
        $stopAll(...$first);
        // A fresh Worker takes the resuming task and runs past the wait.
        $replacement = $start($role, $queue, "{$queue}-replacement");
        foreach ($scenario['steps'] as $step) {
            match ($step['kind']) {
                'signal' => $handle->signal($step['name']),
                'update' => $handle->update($step['name'], $step['arguments'], 'accepted'),
                default => $awaitEvents($workflowId, $runId, $step['event_type'], $step['count']),
            };
        }
        $awaitEvents($workflowId, $runId, 'ActivityScheduled', $scenario['scheduled_activities']);
        $stopAll($replacement);
        // A cold Worker replays the passed wait and completes the run.
        $cold = [$start($role, $queue, "{$queue}-cold"), $start('activities', $activities, "{$queue}-activities-cold")];
        try {
            $result = $handle->result(120, 0.2);
        } finally {
            $stopAll(...$cold);
        }
        // Replay the exported history, as an operator would.
        $export = $client->exportWorkflowHistory($workflowId, $runId);
        $events = $export['history_events'] ?? $export['events'] ?? null;
        if (!is_array($events)) {
            throw new RuntimeException("{$workflowId}: the export carries no history events");
        }
        $observations[$scenario['id']] = [
            'workflow_id' => $workflowId,
            'run_id' => $runId,
            'result' => $result,
            'offline_result' => resolutionReplay($workflows[$role], $events, [$activities], $workflowId, $runId),
            'history' => $events,
        ];
    }

    return $observations;
}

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
