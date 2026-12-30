<?php

declare(strict_types=1);

// The workflow of ../../nested-v1.json: it awaits a step in a scope inside the one that it was started in.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixNested
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.nested')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $said = [];
        $start = static fn (): mixed => $ctx->select([
            $case['open'] === 'child' ? $ctx->deferChildWorkflow('matrix.sleeper', [['seconds' => $case['seconds']]]) : $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['then'] === 'behind' ? 'nobody' : $case['idle']]),
            $ctx->deferTimer(2),
        ])->handles[0];
        $wait = static function (mixed $step) use (&$said): void {
            try {
                $step->await();
                $said[] = 'ended';
            } catch (WorkflowCancelled $error) {
                $said[] = 'stopped';
                throw $error;
            }
        };
        $note = static function (string $name, \Closure $step) use (&$said): void {
            try {
                $step();
                $said[] = "{$name} done";
            } catch (WorkflowCancelled) {
                $said[] = "{$name} cancelled";
            }
        };
        $early = $case['start'] === 'root' ? $start() : null;
        try {
            $ctx->cancellationScope(static function (mixed $scope) use ($ctx, $case, $start, $wait, $early, $note): void {
                if ($early !== null) {
                    $wait($early);

                    return;
                }
                $step = $start();
                if ($case['cancels']) {
                    $scope->cancel('stop');
                }
                if ($case['then'] === '') {
                    $ctx->cancellationScope(static fn (): mixed => $wait($step));

                    return;
                }
                $ctx->cancellationScope(static function () use ($ctx, $case, $step, $wait, $note): void {
                    if ($case['then'] === 'inner') {
                        try {
                            $wait($step);
                        } catch (WorkflowCancelled) {
                        }
                    }
                    $note('inner', static fn (): mixed => $ctx->activity('matrix.step', ['inner'], $case['then'] === 'behind' ? ['queue' => $case['idle']] : []));
                }, shieldParent: $case['shield']);
                if ($case['then'] === 'behind') {
                    $note('behind', static fn (): mixed => $ctx->activity('matrix.step', ['behind']));
                }
            });
            $said[] = 'left';
        } catch (WorkflowCancelled) {
            $said[] = 'cancelled';
        }
        $ctx->activity('matrix.step', ['after']);

        return $said;
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $context->requestScopeCancellation($context->events('CancellationScopeOpened')[0]['payload']['scope_id'], 'stop');

        return 'asked';
    }
}
