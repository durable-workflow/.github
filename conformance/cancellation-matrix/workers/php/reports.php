<?php

declare(strict_types=1);

// The workflow of ../../reports-v1.json: activities whose reports are large.

use DurableWorkflow\Attribute\Query;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityCodecError;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Model\WorkflowStreamAppendItem;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixReports
{
    /** @param array<string, mixed> $step */
    public static function heavy(ActivityContext $ctx, int $number, array $step): string
    {
        echo "report activity {$number}\n";
        for ($beat = 0; $beat < $step['beats']; ++$beat) {
            try {
                $ctx->heartbeat(['at' => str_repeat('x', 100_000)]);
            } catch (ActivityCodecError) {
            }
        }
        for ($tick = 0; $tick < $step['ticks']; ++$tick) {
            $ctx->heartbeat(['at' => $tick]);
        }

        return $step['fails'] ? throw ActivityFailure::nonRetryable('matrix.broken', 'it broke') : str_repeat('x', $step['bytes']);
    }

    /** @param array<string, mixed> $case */
    #[Workflow('matrix.reports')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $empty = ['plan' => [], 'waits' => 0, 'returns' => 0, 'beside' => 0];
        if ($case['waits']) {
            $ctx->sleep($case['waits']);
        }
        if ($case['beside']) {
            $ctx->select([$ctx->deferActivity('matrix.step', ['first']), $ctx->deferTimer($case['beside'])]);
        }
        foreach ($case['plan'] as $number => $step) {
            $step['text'] = str_repeat('x', $step['takes']);
            $large = str_repeat('x', $step['bytes']);
            $options = $step['within'] === 'policy' ? ['cancellation_policy' => 'wait_cancellation_completed'] : [];
            if ($step['retry']) {
                $options['retry_policy'] = ['max_attempts' => $step['retry']['attempts'], 'backoff_seconds' => $step['retry']['waits'], 'non_retryable_error_types' => $step['retry']['final']];
            }
            $activity = static fn (): mixed => $step['local'] ? $ctx->localActivity('matrix.heavy.local', [$number, $step], $options) : $ctx->activity('matrix.heavy', [$number, $step], $options);
            try {
                match (true) {
                    $step['step'] === 'side_effect' => $ctx->sideEffect(static fn (): string => $large),
                    $step['step'] === 'stream' => $ctx->appendWorkflowStream('output', [new WorkflowStreamAppendItem($large)]),
                    $step['step'] === 'timer' => $ctx->sleep(5),
                    $step['step'] === 'child' => $ctx->childWorkflow('matrix.reports', [['text' => $large] + $empty]),
                    $step['step'] === 'continue' => $ctx->continueAsNew([['text' => $large] + $empty]),
                    $step['within'] === 'scope' => $ctx->cancellationScope($activity),
                    $step['within'] === 'group' => $ctx->all($step['calls'] ? array_fill(0, $step['calls'], $activity) : [$activity, $ctx->deferTimer(1)]),
                    default => $activity(),
                };
            } catch (ActivityFailed $error) {
                echo "report caught {$number} {$error->failureType}\n";
            }
        }

        return 'done'.str_repeat('x', $case['returns']);
    }

    /** @param array<string, mixed> $wanted */
    #[Update('answer')]
    public function answer(QueryContext $context, array $wanted): string
    {
        return str_repeat('x', $wanted['bytes']);
    }

    /** @param array<string, mixed> $wanted */
    #[Query('told')]
    public function told(QueryContext $context, array $wanted): string
    {
        return str_repeat('x', $wanted['bytes']);
    }
}
