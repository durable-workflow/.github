<?php

declare(strict_types=1);

// The workflow of ../../conflicts-v1.json: something changes between a worker's reading of the history and its answer.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixConflicts
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.conflicts')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $said = [];
        if ($case['how'] === 'answered') {
            try {
                $ctx->cancellationScope(static fn (mixed $scope): mixed => $ctx->activity('matrix.step', ['idle'], ['queue' => $case['idle'], 'start_to_close_timeout' => 600, 'cancellation_policy' => 'wait_cancellation_completed']));
            } catch (WorkflowCancelled) {
                $said[] = 'cancelled';
            }
        } else {
            $open = static fn (): bool => $ctx->signals('go') !== [];
            $case['how'] === 'late_race' ? $ctx->select(['go' => $ctx->deferCondition($open, 'go'), 'child' => $ctx->deferChildWorkflow('matrix.sleeper', [['seconds' => 4]])]) : $ctx->waitCondition($open, 'go', 4);
            $said[] = $open() ? 'met' : 'late';
            $said[] = $ctx->localActivity('matrix.held', ['once']);
        }
        $said[] = $ctx->activity('matrix.step', ['after']);

        return $said;
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $context->requestScopeCancellation($context->events('CancellationScopeOpened')[0]['payload']['scope_id'], 'stop');

        return 'asked';
    }

    #[Update('note')]
    public function note(QueryContext $context, string $text): string
    {
        return 'noted';
    }

    #[Signal('go')]
    public function go(): void
    {
    }
}
