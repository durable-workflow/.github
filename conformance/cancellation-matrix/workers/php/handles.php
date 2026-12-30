<?php

declare(strict_types=1);

// The workflow of ../../handles-v1.json: it waits for a handle, goes on, and is cancelled at the next step.

use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixHandle
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.handle')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $at = 'start';
        $sleeper = ['matrix.sleeper', [['seconds' => 3]]];
        $quick = static fn (): mixed => $ctx->deferActivity('matrix.step', ['quick']);
        $idle = ['matrix.step', ['idle'], ['queue' => $case['idle']]];
        // The result of a race's member that didn't win.
        $loser = static function (mixed $member, int $seconds) use ($ctx): void {
            foreach ($ctx->select([$member, $ctx->deferTimer($seconds)])->remaining() as $handle) {
                $handle->await();
            }
        };
        $started = static function () use ($ctx, $sleeper): void {
            $child = $ctx->startChildWorkflow(...$sleeper);
            $ctx->sleep(1);
            $child->await();
        };
        $cancelled = static function () use ($ctx, $idle): void {
            foreach ($ctx->select([$ctx->deferActivity(...$idle), $ctx->deferTimer(1)])->remaining() as $handle) {
                $handle->cancel();
            }
        };
        $version = static function () use ($ctx): void {
            $ctx->getVersion('again', 1, 1);
            $ctx->sleep(1);
            $ctx->getVersion('again', 1, 1);
        };
        $shield = static function (int $seconds) use ($ctx): void {
            $left = $ctx->select([$ctx->deferActivity('matrix.refund', ['1', $seconds]), $ctx->deferTimer(1)])->remaining();
            $ctx->cancellationShield(static function () use ($left): void {
                foreach ($left as $handle) {
                    $handle->await();
                }
            });
        };
        $body = static function () use ($ctx, $case, &$at, $sleeper, $quick, $idle, $loser, $started, $cancelled, $version, $shield): void {
            match ($case['handle']) {
                'started_child' => $started(),
                'activity' => $loser($ctx->deferActivity('matrix.refund', ['1', 3]), 1),
                'child' => $loser($ctx->deferChildWorkflow(...$sleeper), 1),
                'timer' => $loser($quick(), 3),
                'winner' => $ctx->select([$quick(), $ctx->deferTimer(600)])->winner->await(),
                'cancelled' => $cancelled(),
                'version' => $version(),
                'shield' => $shield(3),
                'open_shield' => $shield(6),
            };
            $at = 'next';
            match ($case['next']) {
                'timer' => $ctx->sleep(600),
                'activity' => $ctx->activity(...$idle),
                'race' => $ctx->select([$ctx->deferActivity(...$idle), $ctx->deferTimer(600)]),
                'child' => $ctx->childWorkflow('matrix.sleeper', [['seconds' => 600]]),
                'started_child' => $ctx->startChildWorkflow('matrix.sleeper', [['seconds' => 600]])->await(),
                'group' => $ctx->all([$ctx->deferActivity(...$idle), $ctx->deferTimer(600)]),
                'condition' => $ctx->waitCondition(static fn (): bool => false, 'never'),
                'handle' => $loser($ctx->deferActivity(...$idle), 1),
            };
        };
        try {
            $case['place'] === 'run' ? $body() : $ctx->cancellationScope($body);
        } catch (WorkflowCancelled $cancelled) {
            $ctx->activity('matrix.step', ["cleanup $at"]);
            $ctx->sleep(1);
            $ctx->activity('matrix.step', ["cleanup $at"]);
            if ($case['place'] !== 'scope') {
                throw $cancelled;
            }
        }
        $ctx->activity('matrix.step', ['after']);

        return 'went on';
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        $context->requestScopeCancellation($context->events('CancellationScopeOpened')[0]['payload']['scope_id'], 'stop');

        return 'asked';
    }
}
