<?php

declare(strict_types=1);

// The workflow of ../../checkpoints-v1.json: one task records twice from the same step.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

class MatrixCheckpoints
{
    private bool $outerOnly = false;

    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.checkpoints')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $said = [];
        $this->outerOnly = $case['by'] === 'each';
        if ($case['by'] === 'own') {
            $ctx->sleep(1);
        }
        try {
            in_array($case['by'], ['refused', 'undeclared'], true) || $case['by'] === 'killed' && $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go') || $ctx->cancellationScope(static function (mixed $scope) use ($ctx, $case, &$said): void {
                if (in_array($case['by'], ['asked', 'corrected'], true)) {
                    $ctx->sleep(3);
                    $scope->cancel('stop');

                    return;
                }
                if ($case['by'] === 'each') {
                    $ctx->cancellationScope(static function (mixed $inner) use ($ctx): void {
                        $ctx->sleep(3);
                        $inner->cancel('stop');
                    });
                }
                if ($case['by'] === 'both') {
                    $ctx->cancellationScope(static fn (): mixed => $ctx->sleep(600));
                }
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
            $case['by'] === 'each' || $said[] = 'cancelled';
        }
        $attributes = ! getenv('AFTER') ? ['MatrixCount' => 3] : match ($case['wrong']) {
            'length' => ['MatrixNote' => str_repeat('x', 2049)],
            'name' => ['Matrix.Count' => 3],
            default => ['MatrixCount' => 'many'],
        };
        if ($case['by'] === 'refused' && $case['early']) {
            $ctx->upsertSearchAttributes($attributes);
        }
        match ($case['step']) {
            'effect' => $ctx->sideEffect(static fn (): string => 'effect'),
            'condition' => $ctx->waitCondition(static fn (): bool => true, 'already'),
            'none' => null,
            'locals' => $ctx->all(array_map(static fn (string $label): Closure => static fn (): mixed => $ctx->localActivity('matrix.held', [$label]), ['once', 'again'])),
            'mixed' => $ctx->all([$ctx->deferTimer(1), static fn (): mixed => $ctx->localActivity('matrix.held', ['once'])]),
            default => $ctx->localActivity('matrix.held', ['once']),
        };
        if ($case['by'] === 'refused' && ! $case['early']) {
            $ctx->upsertSearchAttributes($attributes);
        }
        if ($case['by'] === 'undeclared') {
            $ctx->waitCondition(static fn (): bool => $ctx->signals('release') !== [], 'release');
        }
        $said[] = $case['step'];
        if ($case['by'] === 'corrected' && !getenv('AFTER')) {
            $said[] = $ctx->activity('matrix.step', ['inner']);

            return $said;
        }
        $said[] = $ctx->cancellationScope(static fn (mixed $scope): mixed => $ctx->activity('matrix.step', ['inner']), shieldParent: $case['then'] === 'shield');

        return $said;
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $scopes = $context->events('CancellationScopeOpened');
        foreach ($this->outerOnly ? [$scopes[0]] : array_reverse($scopes) as $opened) {
            if (!$opened['payload']['shield_parent']) {
                $context->requestScopeCancellation($opened['payload']['scope_id'], 'stop');
            }
        }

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

final class MatrixCheckpointsWithRelease extends MatrixCheckpoints
{
    #[Signal('release')]
    public function release(): void
    {
    }
}
