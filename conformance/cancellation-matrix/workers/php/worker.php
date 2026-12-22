<?php

declare(strict_types=1);

// The PHP worker of the cancellation matrix. A PHP worker takes one task at a
// time, and the driver holds some answers, so this starts several processes:
// two for workflow tasks and four for activities.
//
// DW_SERVER_URL, DW_AUTH_TOKEN, TASK_QUEUE and CACHE_SIZE come from the
// environment. It prints "ready" once it runs, and stops on SIGTERM.
// PHP signals only record data, so only an update can cancel a scope from
// outside the workflow's own code.

use DurableWorkflow\Attribute\Query;
use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Client;
use DurableWorkflow\Codec\AvroPayloadCodec;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\CancellationScopeCapability;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\Replayer;
use DurableWorkflow\Worker\WorkflowContext;
use DurableWorkflow\Worker\WorkflowFactory;
use DurableWorkflow\Exception\WorkflowCancelled;

require (getenv('SDK_AUTOLOAD') ?: __DIR__.'/vendor/autoload.php');

final class MatrixCase
{
    /** @var list<string> */
    private array $seen = [];
    /** @var array<string, mixed> */
    private array $input = [];

    /** @param array<string, mixed> $input @return list<string> */
    #[Workflow('matrix.case')]
    public function run(WorkflowContext $ctx, array $input): array
    {
        $this->input = $input;
        $lead = function () use ($ctx, $input): void {
            if ($input['lead']) {
                $ctx->activity('matrix.step', ['lead']);
            }
            $this->seen[] = 'lead';
        };
        $work = fn (): mixed => $this->work($ctx);
        // The run is cancelled while everything happens in a scope.
        $inScope = static function () use ($lead, $work): void {
            $lead();
            $work();
        };
        if (! in_array($input['target'], ['run_in_scope', 'run_in_inner'], true)) {
            $lead();
        }
        match ($input['target']) {
            'run' => $this->guard($ctx, $work, true),
            'run_in_scope' => $this->guard($ctx, static fn (): mixed => $ctx->cancellationScope($inScope), true),
            'run_in_inner' => $this->guard($ctx, static fn (): mixed => $ctx->cancellationScope(static fn (): mixed => $ctx->cancellationScope($inScope)), true),
            'scope' => $this->cancelled($ctx, $work),
            'inner' => $ctx->cancellationScope(fn (): mixed => $this->cancelled($ctx, $work)),
            'outer' => $this->cancelled($ctx, static fn (): mixed => $ctx->cancellationScope($work)),
        };
        $ctx->activity('matrix.cleanup', ['end', $this->seen], ['retry_policy' => ['max_attempts' => 5]]);

        return $this->seen;
    }

    /** @return list<string> */
    #[Query('trace')]
    public function trace(QueryContext $context): array
    {
        // PHP answers a query from history without running the workflow, so
        // this replays the closed run from the start, with nothing cached.
        $codec = new AvroPayloadCodec();
        $history = array_values(array_filter($context->history, static fn (array $event): bool => ($event['event_type'] ?? null) !== 'WorkflowCompleted'));
        $flow = new self();
        $input = $codec->decodeEnvelope($context->task['workflow_arguments'] ?? null);
        try {
            $replay = (new Replayer($codec))->replay($flow->run(...), $history, $input, 'matrix', ['workflow_type' => 'matrix.case',
                'workflow_id' => $context->workflowId, 'run_id' => $context->runId], allowCancellationScopeAuthoring: true, replayCommittedCancellationScopes: true,
                cancellationScopes: CancellationScopeCapability::version1WithAbandon());
        } catch (WorkflowCancelled) {
            return $flow->seen; // the run closed as cancelled
        }
        $commands = array_map(static fn ($command): string => is_array($command) ? $command['type'] : $command->type, $replay->commands);
        if ($commands !== ['complete_workflow']) {
            throw new LogicException('The replay of the closed run ends with '.json_encode($commands));
        }

        return $flow->seen;
    }

    #[Signal('go')]
    public function go(): void
    {
    }

    #[Signal('arrive')]
    public function arrive(): void
    {
    }

    /** Cancels the first or second scope the run opened: the driver names the target. */
    #[Update('cancel')]
    public function cancel(QueryContext $context, string $target): string
    {
        $opened = array_column(array_column($context->events('CancellationScopeOpened'), 'payload'), 'scope_id');
        $context->requestScopeCancellation($opened[$target === 'inner' ? 1 : 0], 'stop');

        return 'asked';
    }

    private function cancelled(WorkflowContext $ctx, Closure $body): void
    {
        $this->guard($ctx, fn (): mixed => $ctx->cancellationScope(function (CancellationScope $scope) use ($body): mixed {
            if ($this->input['by'] === 'workflow') {
                $scope->cancel('stop');
            }

            return $body();
        }), false);
    }

    /** Runs the body, and the cleanup if it is cancelled. */
    private function guard(WorkflowContext $ctx, Closure $body, bool $rethrow): void
    {
        try {
            $body();
        } catch (WorkflowCancelled $cancelled) {
            $this->seen[] = 'cancelled';
            $cleanup = fn (): mixed => $this->cleanUp($ctx);
            $rethrow ? $ctx->cancellationShield($cleanup) : $cleanup();
            if ($rethrow) {
                throw $cancelled;
            }
        }
    }

    private function cleanUp(WorkflowContext $ctx): void
    {
        foreach ($this->input['cleanup'] as $index => $kind) {
            $label = 'cleanup:'.($index + 1);
            $arguments = [$label, $this->seen];
            $retry = ['retry_policy' => ['max_attempts' => 5]];
            match ($kind) {
                'activity' => $ctx->activity('matrix.cleanup', $arguments, $retry),
                'timer' => $ctx->sleep(1),
                default => $ctx->select(['work' => $ctx->deferActivity('matrix.cleanup', $arguments, $retry), 'timeout' => $ctx->deferTimer(600)]),
            };
            $this->seen[] = $label;
        }
    }

    private function work(WorkflowContext $ctx): void
    {
        match ($this->input['before']) {
            'side_effect' => $ctx->sideEffect(static fn (): string => 'before'),
            'version' => $ctx->getVersion('matrix-before', 1, 1),
            'memo' => $ctx->upsertMemo(['matrix' => 'before']),
            'search_attribute' => $ctx->upsertSearchAttributes(['MatrixBefore' => 'before'], ['MatrixBefore' => 'keyword']),
            default => null,
        };
        $this->seen[] = 'step:'.$this->step($ctx, $this->input['step']);
        // Where a cancellation that came too late for the step is seen.
        $ctx->activity('matrix.step', ['after']);
        $this->seen[] = 'after';
    }

    private function step(WorkflowContext $ctx, string $kind): string
    {
        $long = $this->input['settles'] ? 8 : 600;
        switch ($kind) {
            case 'activity':
                return $ctx->activity('matrix.step', ['step']);
            case 'local_activity':
                return $ctx->localActivity('matrix.step', ['local']);
            case 'timer':
                $ctx->sleep($long);

                return 'fired';
            case 'child':
                return $ctx->childWorkflow('matrix.child');
            case 'condition':
                return var_export($ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go'), true);
            case 'condition_timeout':
                return var_export($ctx->waitCondition(static fn (): bool => false, 'never', $long), true);
            case 'condition_true':
                return var_export($ctx->waitCondition(static fn (): bool => true, 'already'), true);
            case 'signal':
                $ctx->waitCondition(static fn (): bool => $ctx->signals('arrive') !== [], 'arrive');

                return 'arrived';
            case 'group':
                $ctx->all([$ctx->deferActivity('matrix.step', ['member']), $ctx->deferTimer($long)]);

                return 'all';
            case 'group_failed':
                try {
                    $ctx->all([$ctx->deferActivity('matrix.failing', ['member'], ['retry_policy' => ['max_attempts' => 1]]), $ctx->deferTimer(600)]);

                    return 'all';
                } catch (WorkflowCancelled $cancelled) {
                    throw $cancelled;
                } catch (Throwable) {
                    return 'failed';
                }
            case 'selection':
                return (string) $ctx->select(['work' => $ctx->deferActivity('matrix.step', ['member']), 'timeout' => $ctx->deferTimer(600)])->key;
            case 'version':
                return (string) $ctx->getVersion('matrix-step', 1, 1);
            case 'side_effect':
                return $ctx->sideEffect(static fn (): string => 'noted');
            case 'memo':
                $ctx->upsertMemo(['matrix' => 'step']);

                return 'memo';
            case 'search_attribute':
                $ctx->upsertSearchAttributes(['MatrixStep' => 'step'], ['MatrixStep' => 'keyword']);

                return 'attribute';
            case 'open_scope':
                return $ctx->cancellationScope(static fn (): string => $ctx->activity('matrix.step', ['step']));
        }
        throw new LogicException("no step {$kind}");
    }
}

$serve = static function (bool $workflows): never {
    $client = new Client((string) getenv('DW_SERVER_URL'), controlToken: (string) getenv('DW_AUTH_TOKEN'), workerToken: getenv('DW_WORKER_TOKEN') ?: (string) getenv('DW_AUTH_TOKEN'), namespace: 'default');
    $log = static function (string $event, array $context): void {
        if (in_array($event, ['worker.handler_failed', 'worker.fatal_failure', 'worker.task_abandoned', 'worker.claim_aborted'], true)) {
            if (($context['exception'] ?? null) instanceof WorkflowCancelled) {
                return; // how a workflow closes its run as cancelled
            }
            $error = isset($context['exception']) ? $context['exception']->getMessage() : ($context['reason'] ?? '');
            // "task failed" is what the driver looks for when the same task fails again and again.
            echo $event === 'worker.claim_aborted' || str_contains($error, 'it fails') ? 'note ' : 'error task failed ', $event, ' ', substr($error, 0, 400), "\n";
        }
    };
    $worker = new Worker($client, (string) getenv('TASK_QUEUE'), enableCooperativeCancellation: true, parallelGroupPolicies: ['cancel_remaining'],
        stickyCacheCapacity: max(1, (int) getenv('CACHE_SIZE')), stickyCacheTtlSeconds: (int) getenv('CACHE_SIZE') > 0 ? 300 : 1, diagnosticListener: $log);
    if ($workflows) {
        $worker->register(new WorkflowFactory(static fn (): MatrixCase => new MatrixCase()));
        $worker->registerWorkflow('matrix.child', static fn (WorkflowContext $ctx): string => 'child');
    } else {
        $worker->registerActivity('matrix.step', static fn (ActivityContext $ctx, string $label): string => $label);
        $worker->registerActivity('matrix.cleanup', static fn (ActivityContext $ctx, string $label, array $trace): string => $label);
        $worker->registerActivity('matrix.failing', static fn (ActivityContext $ctx, string $label): string => throw new RuntimeException('it fails'));
    }
    try {
        $worker->run(2);
        exit(0);
    } catch (Throwable $error) {
        echo 'error the worker stopped: ', $error->getMessage(), "\n";
        exit(1);
    }
};

$children = [];
foreach ([true, true, false, false, false, false] as $workflows) {
    $pid = pcntl_fork();
    if ($pid === 0) {
        $serve($workflows);
    }
    $children[$pid] = true;
}
pcntl_async_signals(true);
$stopping = false;
pcntl_signal(SIGTERM, static function () use (&$children, &$stopping): void {
    $stopping = true;
    array_map(static fn (int $pid): bool => posix_kill($pid, SIGTERM), array_keys($children));
    // An activity whose answer the driver still holds would end only with its lease.
    pcntl_alarm(3);
}, false);
pcntl_signal(SIGALRM, static function () use (&$children): void {
    array_map(static fn (int $pid): bool => posix_kill($pid, SIGKILL), array_keys($children));
}, false);
echo "ready\n";
$code = 0;
while ($children !== []) {
    $pid = pcntl_wait($status);
    if ($pid > 0) {
        unset($children[$pid]);
        if (!$stopping && (!pcntl_wifexited($status) || pcntl_wexitstatus($status) !== 0)) {
            $code = 1;
        }
        if (!$stopping) {
            array_map(static fn (int $other): bool => posix_kill($other, SIGTERM), array_keys($children));
            $stopping = true;
        }
    }
}
exit($code);
