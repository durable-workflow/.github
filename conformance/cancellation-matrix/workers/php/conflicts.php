<?php

declare(strict_types=1);

// The workflow of ../../conflicts-v1.json: something changes between a worker's reading of the history and its answer.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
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
        } elseif ($case['how'] === 'decided') {
            try {
                $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $case): void {
                    $scope->cancel('stop');
                    $wait = [static fn (): bool => $case['true'], 'decided', $case['true'] ? null : 0];
                    match ($case['race']) {
                        'alone' => $ctx->waitCondition(...$wait),
                        'first' => $ctx->select([$ctx->deferCondition(...$wait), $ctx->deferTimer(600)]),
                        'second' => $ctx->select([$ctx->deferTimer(600), $ctx->deferCondition(...$wait)]),
                    };
                });
                $said[] = 'went on';
            } catch (WorkflowCancelled) {
                $said[] = 'cancelled';
            }
        } elseif ($case['how'] === 'ready') {
            $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, &$said): void {
                $activity = $ctx->select([$ctx->deferActivity('matrix.step', ['quick']), $ctx->deferTimer(600)])->winner;
                $scope->cancel('stop');
                try {
                    $ctx->sleep(600);
                } catch (WorkflowCancelled) {
                    $said[] = 'cancelled';
                }
                $activity->await();
                $said[] = 'activity';
                foreach (['condition' => 'go', 'signal' => 'arrive'] as $what => $signal) {
                    $ctx->waitCondition(static fn (): bool => $ctx->signals($signal) !== [], $what);
                    $said[] = $what;
                }
                try {
                    $ctx->waitCondition(static fn (): bool => false, 'never');
                } catch (WorkflowCancelled) {
                    $said[] = 'cancelled';
                }
            });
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

    #[Signal('arrive')]
    public function arrive(): void
    {
    }

    #[Signal('go')]
    public function go(): void
    {
    }
}
