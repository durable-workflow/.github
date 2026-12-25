<?php

declare(strict_types=1);

// The workflow of ../../overlaps-v1.json: a scope in a scope, and both are cancelled.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixOverlap
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.overlap')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $refund = static fn (string $label): mixed => $ctx->cancellationShield(static fn (): mixed => $ctx->activity('matrix.refund', [$label, 1]));
        $silent = ['matrix.silent', [], ['queue' => $case['silent'], 'start_to_close_timeout' => 600,
            'cancellation_policy' => 'wait_cancellation_completed', 'retry_policy' => ['max_attempts' => 1]]];
        try {
            $ctx->cancellationScope(static function (CancellationScope $outer) use ($ctx, $case, $refund, $silent): void {
                try {
                    $ctx->cancellationScope(static function (CancellationScope $inner) use ($ctx, $case, $outer, $silent): void {
                        if ($case['by'] !== 'workflow') {
                            $ctx->activity(...$silent);

                            return;
                        }
                        $ctx->select(['silent' => $ctx->deferActivity(...$silent), 'timer' => $ctx->deferTimer(2)]);
                        $inner->cancel('stop', $case['time'] ?: null);
                        $outer->cancel('stop');
                        $ctx->sleep(600);
                    });
                } catch (WorkflowCancelled) {
                    $refund('inner');
                }
                $ctx->sleep(600);
            });
        } catch (WorkflowCancelled $cancelled) {
            $refund('outer');
            if ($case['by'] === 'client') {
                throw $cancelled;
            }
        }

        return $ctx->activity('matrix.step', ['after']);
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $opened = array_column(array_column($context->events('CancellationScopeOpened'), 'payload'), 'scope_id');
        $context->requestScopeCancellation($opened[$which === 'outer' ? 0 : 1], 'stop');

        return 'asked';
    }
}
