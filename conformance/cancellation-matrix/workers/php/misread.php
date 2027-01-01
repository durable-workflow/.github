<?php

declare(strict_types=1);

// The workflow of ../../misread-v1.json: it reads a recorded value, in the first worker with the wrong type.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Worker\ActivityResultKind;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixMisread
{
    public const EXACT = 9007199254740993; // 2^53 + 1

    /** @param array{reads: string} $case */
    #[Workflow('matrix.misread')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $kind = getenv('READS') === 'wrong' ? ActivityResultKind::Text : ActivityResultKind::Long;
        try {
            if ($case['reads'] === 'stored') {
                return (string) strlen($ctx->activity('matrix.text'));
            }
            if ($case['reads'] === 'update') {
                $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go');
            }

            return (string) match ($case['reads']) {
                'activity' => $ctx->activity('matrix.number', resultKind: $kind),
                'child' => $ctx->childWorkflow('matrix.misread.child', resultKind: $kind),
                'update' => $ctx->updates('number', $kind)[0][0],
            };
        } catch (Exception) {
            return $ctx->activity('matrix.step', ['fallback']);
        }
    }

    #[Update('number')]
    public function number(QueryContext $context, int $value): string
    {
        return (string) $value;
    }

    #[Signal('go')]
    public function go(): void
    {
    }
}
