<?php

declare(strict_types=1);

// The workflow of ../../outside-v1.json: it awaits a step in a cancelled scope that the step wasn't started in.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixOutside
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.outside')]
    public function run(WorkflowContext $ctx, array $case): void
    {
        $step = null;
        $said = [];
        $start = static function () use ($ctx, $case, &$step): void {
            $child = ['matrix.sleeper', [['seconds' => $case['seconds']]]];
            $step = match ($case['step']) {
                // The Server only takes a race of different kinds of steps.
                'activity' => $ctx->select(['step' => $ctx->deferActivity('matrix.work', ['work']), 'first' => $ctx->deferTimer(1)])->handles['step'],
                'timer' => $ctx->select(['step' => $ctx->deferTimer($case['seconds']), 'first' => $ctx->deferActivity('matrix.step', ['first'])])->handles['step'],
                'child' => $ctx->startChildWorkflow(...$child),
                'loser' => $ctx->select(['step' => $ctx->deferChildWorkflow(...$child), 'first' => $ctx->deferTimer(1)])->handles['step'],
            };
        };
        $see = static function () use (&$step, &$said): void {
            try {
                $step->await();
                $said[] = 'ended';
            } catch (WorkflowCancelled) {
                $said[] = 'cancelled';
            }
        };
        $shielded = static fn (Closure $body): mixed => $case['within'] === 'scope' ? $ctx->cancellationScope($body, shieldParent: true) : $ctx->cancellationShield($body);
        $cancelled = static fn (): mixed => $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $case, $start, $see): void {
            if ($case['from'] === 'scope') {
                $start();
            }
            if ($case['by'] === 'workflow') {
                $scope->cancel('stop');
            }
            $see();
            $ctx->cancellationShield($see);
        });
        $after = static function () use ($ctx, $see, &$said): void {
            $see();
            $ctx->activity('matrix.step', [implode(',', $said)]);
        };
        $pause = static fn (): mixed => $ctx->sleep(3);
        $body = static function () use ($ctx, $case, $start, $cancelled, $after, $pause): void {
            if ($case['from'] === 'run') {
                $start();
            }
            if ($case['run'] !== '') {
                $pause();
            }
            $case['from'] === 'around' ? $ctx->cancellationScope(static fn (): array => [$start(), $cancelled()]) : $cancelled();
            $after();
        };
        // A shielded scope that nobody cancels: what comes from outside waits until it has ended.
        $held = static function (?CancellationScope $scope = null) use ($ctx, $start, $pause, $after): void {
            $start();
            $scope?->cancel('stop');
            $ctx->cancellationScope(static fn (): array => [$pause(), $after()], shieldParent: true);
            $ctx->sleep(600);
        };
        if ($case['by'] === 'around') {
            try {
                $ctx->cancellationScope($held);
                throw new LogicException("The scope wasn't cancelled.");
            } catch (WorkflowCancelled) {
            }
        } elseif ($case['run'] === 'shielded') {
            $held();
        } elseif ($case['run'] === '') {
            $body();
        } elseif ($case['run'] === 'first') {
            $start();
            $shielded($pause);
            $cancelled();
            $shielded($after);
        } elseif ($case['run'] === 'held') {
            $shielded($body);
            $ctx->sleep(600);
        } else {
            try {
                $ctx->sleep(600);
            } catch (WorkflowCancelled $stopped) {
                $shielded($body);
                throw $stopped;
            }
        }
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $context->requestScopeCancellation($context->events('CancellationScopeOpened')[0]['payload']['scope_id'], 'stop');

        return 'asked';
    }
}
