<?php

declare(strict_types=1);

// The workflow of ../../nested-v1.json: it awaits a scope's step in a scope inside it.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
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
        try {
            $ctx->cancellationScope(static function (mixed $scope) use ($ctx, $case, &$said): void {
                $open = $ctx->select([$ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']]), $ctx->deferTimer(2)])->handles[0];
                if ($case['cancels']) {
                    $scope->cancel('stop');
                }
                $ctx->cancellationScope(static function () use ($open, &$said): void {
                    try {
                        $open->await();
                        $said[] = 'ended';
                    } catch (WorkflowCancelled $error) {
                        $said[] = 'stopped';
                        throw $error;
                    }
                });
            });
            $said[] = 'left';
        } catch (WorkflowCancelled) {
            $said[] = 'cancelled';
        }
        $ctx->activity('matrix.step', ['after']);

        return $said;
    }
}
