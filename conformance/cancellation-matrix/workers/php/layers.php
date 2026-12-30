<?php

declare(strict_types=1);

// The workflow of ../../layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixLayers
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.layers')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        $said = [];
        $once = ['retry_policy' => ['max_attempts' => 1]];
        $held = static function (string $label) use ($ctx, &$said, $once): void {
            $said[] = $ctx->localActivity('matrix.held', [$label], $once);
        };
        $tidy = static function () use ($ctx, $case, &$said, $held, $once): void {
            switch ($case['cleanup']) {
                case 'group':
                    array_push($said, ...array_values($ctx->all(array_map(static fn (string $label): Closure => static fn (): mixed => $ctx->localActivity('matrix.held', [$label], $once), ['1', '2']))));

                    return;
                case 'activity':
                    $said[] = $ctx->activity('matrix.step', ['1']);

                    return;
                case 'fails':
                    try {
                        $held('fails');
                    } catch (ActivityFailed) {
                        $said[] = 'failed';
                    }

                    return;
                default:
                    $held('1');
                    if ($case['cleanup'] === 'two') {
                        $held('2');
                    }
            }
        };
        $stopped = static function (Closure $wait, Closure $cleanup) use ($ctx, $case): void {
            try {
                $wait();
            } catch (WorkflowCancelled $cancelled) {
                $case['guard'] ? $ctx->cancellationShield($cleanup) : $ctx->cancellationScope(static fn (mixed $shield): mixed => $cleanup(), shieldParent: true);
                throw $cancelled;
            }
        };
        $inner = static function (CancellationScope $scope) use ($ctx, $case, $tidy, $stopped): void {
            $scope->cancel('stop');
            $stopped(static fn (): mixed => $case['waits'] === 'condition' ? $ctx->waitCondition(static fn (): bool => false, 'never') : $ctx->sleep(600), $tidy);
        };
        $middle = static function (CancellationScope $scope) use ($ctx, &$said, $inner, $held, $stopped): void {
            try {
                $ctx->cancellationScope($inner);
            } catch (WorkflowCancelled) {
                $said[] = 'inner';
            }
            $scope->cancel('stop');
            $stopped(static fn (): mixed => $ctx->sleep(600), static fn (): mixed => $held('middle'));
        };
        $held('before');
        if ($case['shape'] !== '') {
            try {
                if ($case['shape'] === 'alone') {
                    try {
                        $ctx->cancellationScope($inner);
                    } catch (WorkflowCancelled) {
                        $said[] = 'cancelled';
                    }
                } elseif ($case['guard']) {
                    $ctx->cancellationShield($tidy);
                } else {
                    $ctx->cancellationScope(static fn (mixed $shield): mixed => $tidy(), shieldParent: true);
                }
                $ctx->sleep(600);
            } catch (WorkflowCancelled $cancelled) {
                $ctx->cancellationShield(static fn (): mixed => $held('after'));
                throw $cancelled;
            }
        }
        try {
            $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $case, &$said, $inner, $middle, $held, $stopped): void {
                try {
                    $ctx->cancellationScope($case['cleanup'] === 'deep' ? $middle : $inner);
                } catch (WorkflowCancelled) {
                    $said[] = 'cancelled';
                }
                if ($case['by'] === 'workflow') {
                    $scope->cancel('stop');
                }
                $stopped(static fn (): mixed => $ctx->sleep(600), static fn (): mixed => $held('outer'));
            });
        } catch (WorkflowCancelled $cancelled) {
            if ($case['by'] === 'client') {
                $ctx->cancellationShield(static fn (): mixed => $held('after'));
                throw $cancelled;
            }
        }
        $held('after');

        return $said;
    }
}
