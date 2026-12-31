<?php

declare(strict_types=1);

// The workflow of ../../unwritable-v1.json: a value that no payload can hold.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Model\WorkflowStreamAppendItem;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixUnwritable
{
    /** What the case asks for, or a value that fits once the code is corrected. */
    public static function value(): mixed
    {
        return match (getenv('FAULT')) {
            'foreign' => static fn (): null => null,
            'nan' => NAN,
            'huge' => str_repeat('x', 3_000_000),
            'seventeen', 'thirty', 'deep' => array_reduce(range(1, ['seventeen' => 16, 'thirty' => 29, 'deep' => 1_100][getenv('FAULT')]), static fn (?array $inner): array => [$inner]),
            'wide' => array_fill(0, 1_100_000, null),
            default => 'fine',
        };
    }

    public static function beat(ActivityContext $ctx, string $place, bool $catches): string
    {
        if ($place === 'after') {
            echo "the local activity ran\n";

            return 'beat';
        }
        if (str_ends_with($place, 'failure')) {
            throw ActivityFailure::nonRetryable('matrix.broken', 'it broke', ['at' => self::value()]);
        }
        $good = ['at' => array_reduce(range(1, 15), static fn (string|array $inner): array => [$inner], 'good')];
        if ($place === 'heartbeat' && $ctx->lastHeartbeatDetails() === $good) {
            return 'beat';
        }
        $ctx->heartbeat($good);
        try {
            $ctx->heartbeat(['at' => self::value()]);
        } catch (Throwable $error) {
            echo 'the activity caught ', $error::class, ' ', substr($error->getMessage(), 0, 200), "\n";
            if (!$catches) {
                throw $error;
            }
            if ($place === 'local_heartbeat') {
                return 'beat';
            }
        }

        throw new RuntimeException('the next attempt reads the good details');
    }

    /** @param array<string, mixed> $case */
    #[Workflow('matrix.unwritable')]
    public function run(WorkflowContext $ctx, array $case): mixed
    {
        $ctx->sleep(1);
        $place = $case['place'];
        if ($place === 'result') {
            return self::value();
        }
        if ($place === 'heartbeat') {
            $ctx->activity('matrix.beats', [$place, $case['catches']]);
        }
        if ($place === 'local_heartbeat') {
            $ctx->localActivity('matrix.beats.local', [$place, $case['catches']]);
        }
        try {
            match ($place) {
                'heartbeat', 'local_heartbeat' => null,
                'failure' => $ctx->activity('matrix.beats', [$place, true]),
                'local_failure' => $ctx->localActivity('matrix.beats.local', [$place, true]),
                'argument' => $ctx->activity('matrix.step', [self::value()]),
                'side_effect' => $ctx->sideEffect(self::value(...)),
                'child' => $ctx->startChildWorkflow('matrix.child', [self::value()]),
                'stream' => $ctx->appendWorkflowStream('output', [new WorkflowStreamAppendItem(self::value())]),
                'memo' => $ctx->upsertMemo(['note' => self::value()]),
                'activity' => $ctx->activity('matrix.value'),
                'signal' => $ctx->signalExternalWorkflow('nobody', 'note', [self::value()]),
                'service' => $ctx->serviceOperation('nowhere', 'nothing', 'none', self::value()),
            };
        } catch (Throwable $error) {
            echo 'caught ', $error::class, ' ', substr($error->getMessage(), 0, 200), "\n";
            // Once the code is corrected, the signal and the service still have no receiver.
            if (!$case['catches'] && (getenv('FAULT') || !in_array($place, ['signal', 'service'], true))) {
                throw $error;
            }
        }
        if ($case['local']) {
            $ctx->localActivity('matrix.beats.local', ['after', false]);
        }
        $ctx->activity('matrix.step', ['after']);

        return 'done';
    }
}
