<?php

declare(strict_types=1);

// The workflow of ../../starts-v1.json: a step is still open when the workflow cancels the scope that it was started in.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixStarts
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.starts')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $step = null;
        $next = static fn (): mixed => $ctx->activity('matrix.refund', ['next', 0]);
        // An open activity or timer is the member of a race that doesn't win.
        $loser = static fn (mixed $member, mixed $quick): mixed => array_values($ctx->select([$member, $quick])->remaining())[0];
        $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $case, &$step, $loser): void {
            $step = match ($case['open']) {
                'activity' => $loser($ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']]), $ctx->deferTimer(1)),
                'child' => $ctx->startChildWorkflow('matrix.sleeper', [['seconds' => 600]], $case['policy'] === '' ? [] : ['cancellation_policy' => $case['policy']]),
                // The Server takes no race of timers alone.
                'timer' => $loser($ctx->deferTimer(600), $ctx->deferActivity('matrix.step', ['quick'])),
            };
            if ($case['open'] === 'child') {
                $ctx->sleep(1);
            }
            $scope->cancel('stop');
        });
        if ($case['shield']) {
            $ctx->cancellationShield(static fn (): mixed => $ctx->sleep($case['next'] === 'none' ? 4 : 1));
        }
        $child = null;
        match ($case['next']) {
            'activity' => $next(),
            'remote' => $ctx->activity('matrix.step', ['remote'], ['queue' => $case['idle']]),
            'local' => $ctx->localActivity('matrix.refund.local', ['next', 0]),
            'effect' => $ctx->sideEffect(static fn (): string => 'effect'),
            'condition' => $ctx->waitCondition(static fn (): bool => true, 'already'),
            'timer' => $ctx->sleep(1),
            'child' => $child = $ctx->startChildWorkflow('matrix.child'),
            'scope' => $ctx->cancellationScope($next),
            'none' => null,
        };
        $ended = 'left';
        if ($case['awaits']) {
            try {
                $step->await();
                $ended = 'ended';
            } catch (WorkflowCancelled|ActivityFailed|ChildWorkflowFailed) { // the last two if the step has been stopped by now
                $ended = 'stopped';
            }
        }
        $child?->await();
        if ($case['next'] !== 'none') {
            $ctx->activity('matrix.step', ['after']);
        }

        if (getenv('REPLAY')) {
            echo "result {$ended} {$case['next']}\n";
        }

        return [$ended, $case['next']];
    }
}
