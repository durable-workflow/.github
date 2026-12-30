<?php

declare(strict_types=1);

// The workflow of ../../checkpoints-v1.json: one task records twice from the same step.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixCheckpoints
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.checkpoints')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $said = [];
        if ($case['by'] === 'own') {
            $ctx->sleep(1);
        }
        try {
            $case['by'] === 'refused' || $case['by'] === 'killed' && $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go') || $ctx->cancellationScope(static function (mixed $scope) use ($ctx, $case, &$said): void {
                if ($case['by'] === 'own') {
                    $scope->cancel('stop');
                }
                if (in_array($case['by'], ['signal', 'ended'], true)) {
                    $open = $ctx->select([$ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']]), $ctx->deferTimer(1)])->handles[0];
                    $ctx->cancellationScope(static fn (mixed $shield): bool => $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go'), shieldParent: true);
                    $said[] = 'met';
                    $open->await();
                    if ($case['by'] === 'ended') {
                        return;
                    }
                }
                if ($case['by'] === 'group') {
                    $ctx->all([$ctx->deferCondition(static fn (): bool => $ctx->signals('go') !== [], 'go'), $ctx->deferTimer(600)]);
                }
                $ctx->sleep(600);
            });
        } catch (WorkflowCancelled) {
            $said[] = 'cancelled';
        }
        match ($case['step']) {
            'effect' => $ctx->sideEffect(static fn (): string => 'effect'),
            'condition' => $ctx->waitCondition(static fn (): bool => true, 'already'),
            'none' => null,
            default => $ctx->localActivity('matrix.held', ['once']),
        };
        if ($case['by'] === 'refused') {
            $ctx->upsertSearchAttributes(['MatrixCount' => getenv('AFTER') ? 'many' : 3]);
        }
        $said[] = $case['step'];
        $said[] = $ctx->cancellationScope(static fn (mixed $scope): mixed => $ctx->activity('matrix.step', ['inner']), shieldParent: $case['then'] === 'shield');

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
