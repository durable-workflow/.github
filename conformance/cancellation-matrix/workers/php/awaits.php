<?php

declare(strict_types=1);

// The workflow of ../../awaits-v1.json: a step of a scope is awaited outside of it.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixAwait
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.await')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $refund = static fn (string $label): mixed => $ctx->cancellationShield(static fn (): mixed => $ctx->activity('matrix.refund', [$label, 1]));
        $step = null;
        $within = $case['within'];
        $shielded = str_ends_with($within, 'shield');
        $begin = static function (CancellationScope $scope) use ($ctx, $case, $within, $shielded, &$step): void {
            // The Server only takes a race of different kinds of steps.
            $child = static fn (): mixed => $ctx->startChildWorkflow('matrix.sleeper', [['seconds' => $case['seconds']]], ['cancellation_policy' => 'try_cancel']);
            $start = static fn (): mixed => match ($case['step']) {
                'child' => $case['within'] === 'own_shield' ? $ctx->cancellationShield($child) : $child(),
                'activity' => $ctx->select(['first' => $ctx->deferTimer(1), 'step' => $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']])])->handles['step'],
                'timer' => $ctx->select(['first' => $ctx->deferActivity('matrix.step', ['first']), 'step' => $ctx->deferTimer($case['seconds'])])->handles['step'],
            };
            if ($within === 'cleanup') {
                $scope->cancel('stop');
                try {
                    $ctx->sleep(600);
                } catch (WorkflowCancelled) {
                    $step = $ctx->cancellationShield($start);
                }

                return;
            }
            $step = $start();
            if ($shielded && $case['within'] !== 'run_shield') {
                $ctx->cancellationShield(static fn (): mixed => $ctx->sleep(4));
                $scope->cancel('stop');
            }
            if ($case['within'] === 'in_shield') {
                $ctx->cancellationShield(static fn (): mixed => $step->await());
            }
        };
        $finish = static function () use ($ctx, $case, $within, $shielded, $refund, &$step): string {
            try {
                if ($within === 'run_shield') {
                    $ctx->cancellationShield(static fn (): array => [$ctx->sleep(4), $step->await()]);
                } else {
                    $shielded ? $ctx->cancellationShield(static fn (): mixed => $step->await()) : $step->await();
                }
            } catch (WorkflowCancelled) {
                $refund('step');
            }
            if ($case['order'] === 'alone' || $case['order'] === 'run_first' && $within === '') {
                return 'done';
            }
            try {
                $ctx->sleep(600);
            } catch (WorkflowCancelled $cancelled) {
                $refund('run');
                throw $cancelled;
            }

            return 'never cancelled';
        };
        $body = static function () use ($ctx, $case, $within, $shielded, $begin, $finish): string {
            $ctx->cancellationScope($begin);
            if ($case['order'] === 'run_first' && ! $shielded) {
                $ctx->cancellationShield(static fn (): mixed => $ctx->sleep(4));
            }

            return $within === 'beside' ? $ctx->cancellationScope($finish) : $finish();
        };

        return str_starts_with($within, 'outer') ? $ctx->cancellationScope($body) : $body();
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $context->requestScopeCancellation($context->events('CancellationScopeOpened')[$which === 'second' ? 1 : 0]['payload']['scope_id'], 'stop');

        return 'asked';
    }
}
