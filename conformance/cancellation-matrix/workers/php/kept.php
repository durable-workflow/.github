<?php

declare(strict_types=1);

// The workflow of ../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixKept
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.kept')]
    public function run(WorkflowContext $ctx, array $case): void
    {
        $child = static fn (): mixed => $ctx->startChildWorkflow('matrix.sleeper', [['seconds' => 600]]);
        try {
            match ($case['first']) {
                'child' => $child(),
                'children' => [$child(), $child()],
                'loser' => $ctx->select([$ctx->deferChildWorkflow('matrix.sleeper', [['seconds' => 600]]), $ctx->deferTimer(1)]),
                'decided' => $ctx->select([$ctx->deferChildWorkflow('matrix.sleeper', [['seconds' => 600]]), $ctx->deferCondition(static fn (): bool => true, 'already')]),
                default => null,
            };
            if ($case['first'] === 'shield_child') {
                $ctx->cancellationShield(static function () use ($ctx, $child): mixed {
                    $ctx->sleep(3);
                    $started = $child();
                    $ctx->localActivity('matrix.held', ['kept']);

                    return $started;
                })->await();
            } elseif ($case['first'] !== 'abandon') {
                $ctx->localActivity('matrix.held', ['kept']);
                match ($case['between']) {
                    'again' => $ctx->localActivity('matrix.held', ['again']),
                    'fails' => $this->fails($ctx),
                    'value' => $ctx->sideEffect(static fn (): string => 'between'),
                    'marker' => $ctx->getVersion('between', 1, 1),
                    default => null,
                };
                match ($case['then']) {
                    'nested' => $ctx->cancellationScope(static fn (CancellationScope $outer): mixed => $ctx->cancellationScope(static fn (CancellationScope $inner): mixed => $ctx->activity('matrix.step', ['in the scope']))),
                    'scope' => $ctx->cancellationScope(static fn (CancellationScope $scope): mixed => $ctx->activity('matrix.step', ['in the scope'])),
                    'child' => $ctx->childWorkflow('matrix.sleeper', [['seconds' => 600]]),
                    default => null,
                };
            }
            $ctx->sleep(600);
        } catch (WorkflowCancelled $cancelled) {
            if ($case['first'] === 'abandon') {
                $ctx->activity('matrix.held', ['kept'], ['cancellation_policy' => 'abandon', 'schedule_to_close_timeout' => 300]);
            } else {
                $ctx->activity('matrix.step', ['tidy']);
            }
            throw $cancelled;
        }
    }

    private function fails(WorkflowContext $ctx): void
    {
        try {
            $ctx->localActivity('matrix.held', ['fails']);
        } catch (ActivityFailed) {
        }
    }
}
