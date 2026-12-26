<?php

declare(strict_types=1);

// The workflows of ../../children-v1.json: one waits for a child and is cancelled, the other is the child.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixSleeper
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.sleeper')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        try {
            $ctx->sleep($case['seconds']);
        } catch (WorkflowCancelled $cancelled) {
            $ctx->cancellationShield(static fn (): mixed => $ctx->activity('matrix.step', ['tidy']));
            throw $cancelled;
        }

        return 'slept';
    }
}

final class MatrixChildren
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.children')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $child = ['matrix.sleeper', [['seconds' => $case['seconds']]], [
            ...($case['policy'] === '' ? [] : ['cancellation_policy' => $case['policy']]),
            ...($case['alone'] ? ['queue' => $case['idle']] : []),
        ]];
        $held = ['matrix.step', ['idle'], ['queue' => $case['idle'], 'heartbeat_timeout' => 5, 'cancellation_policy' => $case['policy']]];
        $refused = static fn (): mixed => $ctx->deferActivity('matrix.refuse', ['member'], ['retry_policy' => ['max_attempts' => 1]]);
        $any = static function () use ($ctx, $refused): mixed {
            foreach ($ctx->select([$refused(), $ctx->deferTimer(600)])->remaining() as $other) {
                return $other->await();
            }
        };
        $body = static fn (): mixed => match ($case['step']) {
            'settled' => $ctx->all([$refused(), $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']])], 'settle'),
            'any' => $any(),
            'child' => $ctx->childWorkflow(...$child),
            'held' => $ctx->activity(...$held),
            'group' => $ctx->all([$ctx->deferChildWorkflow(...$child), $ctx->deferChildWorkflow(...$child)]),
            'mixed' => $ctx->all(array_map(static fn (string $member): mixed => match ($member) {
                'child' => $ctx->deferChildWorkflow(...$child),
                'held' => $ctx->deferActivity(...$held),
                'timer' => $ctx->deferTimer(600),
                'activity' => $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']]),
            }, $case['members'])),
            'race' => $ctx->select(['child' => $ctx->deferChildWorkflow(...$child), 'timer' => $ctx->deferTimer(600)]),
            'fails' => $ctx->all([$ctx->deferChildWorkflow(...$child), $ctx->deferChildWorkflow('matrix.refusing')], 'cancel_remaining'),
            'started' => [$ctx->startChildWorkflow(...$child), $ctx->sleep(600)],
            'started_before' => $ctx->sleep(600),
        };
        // The scope's body ends, and the workflow waits outside.
        $ended = static function () use ($ctx, $case, $child): void {
            $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $case, $child): void {
                $ctx->startChildWorkflow(...$child);
                $ctx->sleep(1);
                if ($case['place'] === 'ended_itself') {
                    $scope->cancel('stop');
                }
            });
            $ctx->sleep(10);
        };
        try {
            if ($case['step'] === 'started_before') {
                $ctx->startChildWorkflow(...$child);
            }
            match ($case['place']) {
                'run' => $body(),
                'ended', 'ended_itself' => $ended(),
                default => $ctx->cancellationScope($body, $case['place'] === 'shielded'),
            };
        } catch (ChildWorkflowFailed $failed) {
            if ($case['step'] !== 'fails') {
                throw $failed;
            }
        } catch (WorkflowCancelled $cancelled) {
            if (in_array($case['step'], ['mixed', 'settled', 'any'], true) || $case['alone']) {
                $ctx->activity('matrix.step', ['cleanup']);
                $ctx->sleep(1);
                $ctx->activity('matrix.step', ['cleanup']);
            } else {
                $ctx->cancellationShield(static fn (): mixed => $ctx->activity('matrix.step', ['cleanup']));
            }
            if ($case['place'] !== 'scope') {
                throw $cancelled;
            }
        }
        $ctx->activity('matrix.step', ['after']);

        return 'went on';
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $target): string
    {
        $opened = array_column(array_column($context->events('CancellationScopeOpened'), 'payload'), 'scope_id');
        $context->requestScopeCancellation($opened[0], 'stop');

        return 'asked';
    }
}
