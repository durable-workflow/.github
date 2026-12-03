<?php

declare(strict_types=1);

// Replay the shared replay-clock vectors through the installed Workflow
// package's worker-protocol runner (WorkflowFiberRunner, used by external PHP
// workers). The embedded executor itself reads the run row's started_at, the
// column the carrier is built from; this runner receives it as replayClock.

require_once __DIR__.'/vendor/autoload.php';

use Composer\InstalledVersions;
use Workflow\V2\Support\WorkflowFiberContext;
use Workflow\V2\Support\WorkflowFiberRunner;
use Workflow\V2\Workflow;

const GROUPED_CHILD_SCHEMA = 'durable-workflow.replay-clock-grouped-child-conformance/v1';
const MIXED_GROUP_SCHEMA = 'durable-workflow.replay-clock-mixed-group-conformance/v1';
const SELECTION_SCHEMA = 'durable-workflow.replay-clock-selection-conformance/v1';
const CONDITION_SCHEMA = 'durable-workflow.replay-clock-condition-conformance/v1';
const SIGNAL_SCHEMA = 'durable-workflow.replay-clock-signal-conformance/v1';
const RESOLUTION_SCHEMA = 'durable-workflow.replay-clock-condition-resolution-conformance/v1';
const CONDITION_READS = ['after_selection', 'after_satisfied', 'after_native_timeout', 'after_core_timeout',
    'after_late_timeout', 'after_second_satisfied'];

final class ReplayClockConformanceWorkflow extends Workflow
{
    public static string $schema = '';

    public static string $activity = '';

    public static int $seconds = 0;

    public static string $deadline = '';

    public static string $childType = '';

    /** @var list<array{key: string, activity_type: string}> */
    public static array $members = [];

    /** @var list<array{key: string, timeout_seconds: int|null}>|int */
    public static array|int $waits = [];

    public static string $signalName = '';

    /** @return array<string, mixed> */
    public function handle(): array
    {
        $read = static fn (): string => Workflow::now()->utc()->format('Y-m-d\TH:i:s.u\Z');
        $readGroupClock = static fn (): ?string => method_exists(WorkflowFiberContext::class, 'replayClockV1')
            ? WorkflowFiberContext::replayClockV1()?->utc()->format('Y-m-d\TH:i:s.u\Z')
            : null;
        if (self::$schema === SIGNAL_SCHEMA) {
            $members = [];
            foreach (self::$members as $member) {
                $activity = $member['activity_type'];
                $members[$member['key']] = static fn () => Workflow::activity($activity);
            }
            $selection = Workflow::select($members);
            $reads = [$readGroupClock()];
            $legacy = [$read()];
            $signals = [];
            for ($index = 0; $index < self::$waits; ++$index) {
                $signals[] = Workflow::awaitSignal(self::$signalName);
                $reads[] = $readGroupClock();
                $legacy[] = $read();
            }

            return [
                'winner' => $selection->key,
                'signals' => $signals,
                'after_selection' => $reads[0],
                'after_first_signal' => $reads[1],
                'after_second_signal' => $reads[2],
                'repeated_reads_equal' => $readGroupClock() === $reads[2],
                'legacy' => $legacy,
            ];
        }
        if (self::$schema === CONDITION_SCHEMA) {
            // Portable reads use the versioned clock; the legacy Workflow::now()
            // values are reported separately and stay unchanged.
            $members = [];
            foreach (self::$members as $member) {
                $activity = $member['activity_type'];
                $members[$member['key']] = static fn () => Workflow::activity($activity);
            }
            $selection = Workflow::select($members);
            $reads = [$readGroupClock()];
            $legacy = [$read()];
            $results = [];
            foreach (self::$waits as $wait) {
                $results[] = (bool) Workflow::await(static fn (): bool => false, $wait['timeout_seconds'], $wait['key']);
                $reads[] = $readGroupClock();
                $legacy[] = $read();
            }

            return [
                'winner' => $selection->key,
                'results' => $results,
                ...array_combine(CONDITION_READS, $reads),
                'repeated_reads_equal' => $readGroupClock() === $reads[array_key_last($reads)],
                'legacy' => $legacy,
            ];
        }
        if (self::$schema === SELECTION_SCHEMA) {
            $members = [];
            foreach (self::$members as $member) {
                $activity = $member['activity_type'];
                $members[$member['key']] = static fn () => Workflow::activity($activity);
            }
            $selection = Workflow::select($members);
            $after = $readGroupClock();

            return [
                'winner' => $selection->key,
                'time' => $after,
                'unchanged_prefix' => $readGroupClock() === $after,
                'legacy_time' => $read(),
            ];
        }
        if (self::$schema === MIXED_GROUP_SCHEMA) {
            $results = Workflow::all([
                static fn () => Workflow::activity(self::$activity),
                static fn () => Workflow::timer(self::$seconds),
            ]);
            $after = $readGroupClock();

            return [
                'members' => count($results),
                'time' => $after,
                'unchanged_prefix' => $readGroupClock() === $after,
                'legacy_time' => $read(),
            ];
        }
        $entry = $read();
        $repeated = $read() === $entry;
        if (self::$schema === GROUPED_CHILD_SCHEMA) {
            $childType = self::$childType;
            Workflow::all([
                static fn () => Workflow::child($childType, 0),
                static fn () => Workflow::child($childType, 1),
            ]);
            $afterDistinct = $readGroupClock();
            $repeatedDistinct = $readGroupClock() === $afterDistinct;
            $legacyAfterDistinct = $read();
            Workflow::all([
                static fn () => Workflow::child($childType, 2),
                static fn () => Workflow::child($childType, 3),
            ]);
            $afterTie = $readGroupClock();
            $repeatedTie = $readGroupClock() === $afterTie;

            return [
                'entry' => $entry,
                'repeated_reads_equal' => $repeated,
                'after_distinct_group' => $afterDistinct,
                'repeated_after_distinct_equal' => $repeatedDistinct,
                'after_tie_group' => $afterTie,
                'repeated_after_tie_equal' => $repeatedTie,
                'legacy_after_distinct_group' => $legacyAfterDistinct,
                'legacy_after_tie_group' => $read(),
            ];
        }
        Workflow::activity(self::$activity);
        $afterActivity = $read();
        $current = $afterActivity;
        $repeated = $repeated && $read() === $current;
        $timerReads = [];
        while ($current < self::$deadline) {
            Workflow::timer(self::$seconds);
            $afterTimer = $read();
            if ($afterTimer <= $current) {
                throw new RuntimeException('The timer did not advance the replay clock');
            }
            $current = $afterTimer;
            $repeated = $repeated && $read() === $current;
            $timerReads[] = $current;
        }

        return [
            'entry' => $entry,
            'repeated_reads_equal' => $repeated,
            'after_activity' => $afterActivity,
            'after_timer' => $current,
            'timer_reads' => $timerReads,
        ];
    }
}

/**
 * The condition-resolution scenarios (.github#525). The runner settles each
 * wait from its recorded outcome, so the predicates are never true here.
 */
final class ConditionResolutionConformanceWorkflow extends Workflow
{
    public static string $scenario = '';

    /** @var array<string, mixed> */
    public static array $spec = [];

    /** @return array<string, mixed> */
    public function handle(string $activities): array
    {
        $spec = self::$spec;
        $read = static fn (): ?string => WorkflowFiberContext::replayClockV1()?->utc()->format('Y-m-d\TH:i:s.u\Z');
        $activity = $spec['activity_type'];
        $result = [];
        $loser = null;
        if (self::$scenario === 'bare') {
            $selection = Workflow::select([
                'anchor' => static fn () => Workflow::activity($activity, 'anchor'),
                'loser' => static fn () => Workflow::timer($spec['loser_timer_seconds']),
            ]);
            $result['winner'] = $selection->key;
            $loser = $selection->handles['loser'];
        } else {
            Workflow::activity($activity, 'anchor');
        }
        $result['before'] = $read();
        if (self::$scenario === 'fired-then-live') {
            $result['fired_satisfied'] = (bool) Workflow::await(static fn (): bool => false,
                $spec['fired_wait_timeout_seconds'], $spec['fired_condition_key']);
            $result['after_fired'] = $read();
        }
        $timeout = match (self::$scenario) {
            'timed-signal' => $spec['timed_wait_timeout_seconds'],
            'ordered-update' => $spec['ordered_timeout_seconds'],
            default => null,
        };
        $result['satisfied'] = (bool) Workflow::await(static fn (): bool => false, $timeout, $spec['condition_key']);
        $after = $read();
        $result['after'] = $after;
        $result['repeated_reads_equal'] = $read() === $after;
        $loser?->await();
        $result['echoed'] = Workflow::activity($activity, $after);

        return $result;
    }
}

$vectors = json_decode((string) file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR);
$schema = $vectors['schema'];
$spec = $vectors['workflow'];

if ($schema === RESOLUTION_SCHEMA) {
    ConditionResolutionConformanceWorkflow::$spec = $spec;
    $prefix = $vectors['binding_identity']['embedded-worker-protocol']['occurrence_prefix'];
    $observations = [];
    foreach ($vectors['cases'] as $case) {
        if (! in_array('embedded-worker-protocol', $case['bindings'], true)) {
            continue;
        }
        $history = $case['history'];
        foreach ($history as &$event) {
            if (array_key_exists('condition_wait_occurrence_ordinal', $event['payload'])) {
                $event['payload']['condition_wait_occurrence_id'] = $prefix.$event['payload']['condition_wait_occurrence_ordinal'];
                unset($event['payload']['condition_wait_occurrence_ordinal']);
            }
        }
        unset($event);
        ConditionResolutionConformanceWorkflow::$scenario = $case['workflow'];
        $step = WorkflowFiberRunner::forClass(
            ConditionResolutionConformanceWorkflow::class,
            $case['workflow_id'],
            $case['run_id'],
            $case['input'],
            $spec['payload_codec'],
            $history,
        )->step();
        if (! $step->completed || ! is_array($step->result)) {
            fwrite(STDERR, "{$case['id']}: the runner did not complete\n");
            exit(1);
        }
        $observations[$case['id']] = $step->result;
    }
    echo json_encode([
        'binding' => 'embedded-worker-protocol',
        'mode' => 'offline',
        'sdk_version' => InstalledVersions::getPrettyVersion('durable-workflow/workflow'),
        'observations' => $observations,
    ], JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";
    exit(0);
}
ReplayClockConformanceWorkflow::$schema = $schema;
ReplayClockConformanceWorkflow::$activity = $spec['activity_type'] ?? '';
ReplayClockConformanceWorkflow::$seconds = (int) ($spec['timer_seconds'] ?? 0);
ReplayClockConformanceWorkflow::$deadline = $spec['deadline_at'] ?? '';
ReplayClockConformanceWorkflow::$childType = $spec['child_workflow_type'] ?? '';
ReplayClockConformanceWorkflow::$members = $spec['members'] ?? [];
ReplayClockConformanceWorkflow::$waits = $spec['waits'] ?? [];
ReplayClockConformanceWorkflow::$signalName = $spec['signal_name'] ?? '';

$micros = static function (?string $text): ?int {
    if ($text === null) {
        return null;
    }
    $time = DateTimeImmutable::createFromFormat('Y-m-d\TH:i:s.u\Z', $text, new DateTimeZone('UTC'));

    return $time === false ? null : (int) $time->format('U') * 1_000_000 + (int) $time->format('u');
};

$observations = [];
foreach ($vectors['cases'] as $case) {
    $step = WorkflowFiberRunner::forClass(
        ReplayClockConformanceWorkflow::class,
        $spec['workflow_id'],
        $spec['run_id'],
        $spec['input'],
        $spec['payload_codec'],
        $vectors['history'],
        replayClock: $case['replay_clock'] ?? null,
    )->step();
    if (! $step->completed || ! is_array($step->result)) {
        fwrite(STDERR, "{$case['id']}: the runner did not complete\n");
        exit(1);
    }
    $observed = $step->result;
    if ($schema !== MIXED_GROUP_SCHEMA && $schema !== SELECTION_SCHEMA && $schema !== CONDITION_SCHEMA
        && $schema !== SIGNAL_SCHEMA) {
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
    'binding' => 'embedded-worker-protocol',
    'sdk_version' => InstalledVersions::getPrettyVersion('durable-workflow/workflow'),
    'observations' => $observations,
], JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";
