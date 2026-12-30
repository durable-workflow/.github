<?php

declare(strict_types=1);

// The workflow of ../../steps.py: steps stand before a local activity or the opening of a scope in the same task.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ServiceOperationFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Model\WorkflowStreamAppendItem;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixSteps
{
    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    #[Workflow('matrix.steps')]
    public function run(WorkflowContext $ctx, array $case): array
    {
        if (isset($case['order'])) {
            $race = $ctx->select(['quick' => $ctx->deferActivity('matrix.step', ['quick']), 'timer' => $ctx->deferTimer(5)]);
            $case['order'] === 'service_call' ? self::callNobody($ctx) : $ctx->signalExternalWorkflow('nobody', 'arrive');
            $seen = (string) count($ctx->signals('go'));
            $race->remaining()['timer']->await();

            return [$seen];
        }
        if (isset($case['failed'])) {
            return self::goOnAfterTheFailure($ctx, $case);
        }
        if (isset($case['loser'])) {
            return self::awaitTheLoser($ctx, $case);
        }
        $said = $started = [];
        $leftOpen = static fn (): mixed => $ctx->select(['idle' => $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle'], 'start_to_close_timeout' => 600]), 'timer' => $ctx->deferTimer(1)]);
        $earlier = null;
        $ctx->cancellationScope(static function (CancellationScope $scope) use (&$earlier, $leftOpen): void {
            $earlier = $scope;
            $leftOpen();
        });
        $race = $leftOpen();
        if ($case['wakes'] === 'timer') {
            $ctx->sleep(1);
        } else {
            $open = static fn (): bool => $ctx->signals('go') !== [] || $ctx->updates('cancel') !== [];
            $case['against'] === 'child' ? $ctx->select(['go' => $ctx->deferCondition($open, 'go'), 'child' => $ctx->deferChildWorkflow('matrix.sleeper', [['seconds' => 3]])]) : $ctx->waitCondition($open, 'go', 3);
            $said[] = $open() ? 'met' : 'late';
        }
        foreach ($case['steps'] as $nth => $step) {
            match ($step) {
                'activity' => $ctx->activity('matrix.step', ['step']),
                'timer' => $ctx->sleep(1),
                'child' => $ctx->childWorkflow('matrix.child'),
                'child_start' => $started[] = $ctx->startChildWorkflow('matrix.child'),
                'external_signal' => $ctx->signalExternalWorkflow('nobody', 'arrive'),
                'service_call' => self::callNobody($ctx),
                'scope_cancel' => $case['wakes'] === 'update' ? null : $earlier->cancel('stop'),
                'loser_cancel' => $race->remaining()['idle']->cancel(),
                'memo' => $ctx->upsertMemo(['matrix' => $nth]),
                'search_attribute' => $ctx->upsertSearchAttributes(['MatrixStep' => (string) $nth], ['MatrixStep' => 'keyword']),
                'side_effect' => $ctx->sideEffect(static fn (): string => 'effect'),
                'version' => $ctx->getVersion("matrix-$nth", 1, 1),
                'stream' => $ctx->appendWorkflowStream('matrix', [new WorkflowStreamAppendItem($nth)]),
            };
            $said[] = $step;
        }
        $said[] = $case['next'] === 'local' ? $ctx->localActivity('matrix.held', ['once']) : $ctx->cancellationScope(static fn (): mixed => $ctx->activity('matrix.step', ['inner']));
        foreach ($started as $child) {
            $child->await();
        }
        $said[] = $ctx->activity('matrix.step', ['after']);

        return $said;
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $which): string
    {
        if ($which === 'scope') {
            $context->requestScopeCancellation($context->events('CancellationScopeOpened')[0]['payload']['scope_id'], 'stop');
        }

        return 'asked';
    }

    #[Signal('go')]
    public function go(): void
    {
    }

    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    private static function awaitTheLoser(WorkflowContext $ctx, array $case): array
    {
        [$scope, $race] = $ctx->cancellationScope(static fn (CancellationScope $scope): array => [$scope, $ctx->select([
            'go' => $ctx->deferTimer(1),
            'other' => $ctx->deferCondition(static fn (): bool => false, 'other'),
        ])]);
        $said = [$race->key];
        if ($case['cancels'] === 'own') {
            $scope->cancel('stop');
        }
        try {
            $race->remaining()['other']->await();
            $said[] = 'ended';
        } catch (WorkflowCancelled) {
            $said[] = 'stopped';
        }
        $ctx->sleep(3);
        $said[] = $ctx->activity('matrix.step', ['after']);

        return $said;
    }

    /**
     * @param array<string, mixed> $case
     *
     * @return list<string>
     */
    private static function goOnAfterTheFailure(WorkflowContext $ctx, array $case): array
    {
        try {
            try {
                $ctx->all([
                    $ctx->deferActivity('matrix.refuse', ['member'], ['retry_policy' => ['max_attempts' => 1]]),
                    $case['failed'] === 'local' ? static fn (): mixed => $ctx->localActivity('matrix.held', ['open']) : $ctx->deferActivity('matrix.step', ['open'], ['queue' => $case['idle'], 'start_to_close_timeout' => 600]),
                ]);
            } catch (ActivityFailed) {
            }

            return [$ctx->activity('matrix.step', ['after'])];
        } catch (WorkflowCancelled $cancelled) {
            $ctx->activity('matrix.cleanup', ['tidy', []]);
            throw $cancelled;
        }
    }

    private static function callNobody(WorkflowContext $ctx): void
    {
        try {
            $ctx->serviceOperation('nowhere', 'matrix', 'step');
        } catch (ServiceOperationFailed) {
        }
    }
}
