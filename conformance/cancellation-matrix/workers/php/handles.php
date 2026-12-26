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
        $body = static function () use ($ctx, $case, &$at, $sleeper, $quick, $idle, $loser, $started): void {
            match ($case['handle']) {
                'started_child' => $started(),
                'activity' => $loser($ctx->deferActivity('matrix.refund', ['1', 3]), 1),
                'child' => $loser($ctx->deferChildWorkflow(...$sleeper), 1),
                'timer' => $loser($quick(), 3),
                'winner' => $ctx->select([$quick(), $ctx->deferTimer(600)])->winner->await(),
            };
            $at = 'next';
            match ($case['next']) {
                'timer' => $ctx->sleep(600),
                'activity' => $ctx->activity(...$idle),
                'race' => $ctx->select([$ctx->deferActivity(...$idle), $ctx->deferTimer(600)]),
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
