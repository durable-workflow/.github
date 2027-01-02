<?php

declare(strict_types=1);

// The PHP worker of the cancellation matrix. A PHP worker takes one task at a
// time, and the driver holds some answers, so this starts several processes:
// three for workflow tasks and four for activities.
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
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\Replayer;
use DurableWorkflow\Worker\ScopedCancellationContext;
use DurableWorkflow\Worker\WorkflowContext;
use DurableWorkflow\Worker\WorkflowFactory;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\NonDeterministicWorkflow;
use DurableWorkflow\Exception\ServiceOperationFailed;
use DurableWorkflow\Exception\WorkflowCancelled;

ini_set('memory_limit', '1G'); // for the large values

require (getenv('SDK_AUTOLOAD') ?: __DIR__.'/vendor/autoload.php');
require __DIR__ . '/children.php';
require __DIR__ . '/handles.php';
require __DIR__ . '/overlaps.php';
require __DIR__ . '/programs.php';
require __DIR__ . '/awaits.php';
require __DIR__ . '/kept.php';
require __DIR__ . '/layers.php';
require __DIR__ . '/losers.php';
require __DIR__ . '/checkpoints.php';
require __DIR__ . '/conflicts.php';
require __DIR__ . '/nested.php';
require __DIR__ . '/outside.php';
require __DIR__ . '/starts.php';
require __DIR__ . '/steps.php';
require __DIR__ . '/messages.php';
require __DIR__ . '/reports.php';
require __DIR__ . '/unwritable.php';
require __DIR__ . '/misread.php';
require __DIR__ . '/values.php';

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
        if (! $input['last']) {
            $ctx->activity('matrix.cleanup', ['end', $this->seen], ['retry_policy' => ['max_attempts' => 5]]);
        }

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
                'workflow_id' => $context->workflowId, 'run_id' => $context->runId],
                localActivityExecutor: static fn () => throw new LogicException('A closed run must not run a local activity.'));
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
        $scope = $opened[$target === 'inner' ? 1 : 0] ?? null;
        if ($scope === null) {
            return 'early'; // the workflow cancels the scope itself when it opens it
        }
        $context->requestScopeCancellation($scope, 'stop');

        return 'asked';
    }

    private function cancelled(WorkflowContext $ctx, Closure $body): void
    {
        $this->guard($ctx, fn (): mixed => $ctx->cancellationScope(function (CancellationScope $scope) use ($ctx, $body): mixed {
            // An update that came with this task ran before the scope was there.
            if ($this->input['by'] === 'workflow' || $ctx->updates('cancel') !== []) {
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
        if ($this->input['last']) {
            return;
        }
        // Where a cancellation that came too late for the step is seen.
        $ctx->activity('matrix.step', ['after']);
        $this->seen[] = 'after';
    }

    private function step(WorkflowContext $ctx, string $kind): string
    {
        $long = $this->input['settles'] ? 8 : 600;
        switch ($kind) {
            case 'stopping_activity': // it sends no heartbeat, so it never learns that it was cancelled
                return $ctx->activity('matrix.step', ['step'], ['cancellation_policy' => 'wait_cancellation_completed', 'retry_policy' => ['max_attempts' => 1]]);
            case 'activity':
                return $ctx->activity('matrix.step', ['step']);
            case 'local_activity':
                return $ctx->localActivity('matrix.local', ['local']);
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

/** Follows a case of exits.py: a cancellation that leaves a scope. */
final class MatrixExit
{
    private const RETRY = ['retry_policy' => ['max_attempts' => 5]];

    private ?string $innermost = null;

    /** @param array<string, mixed> $case */
    #[Workflow('matrix.exit')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $ctx->activity('matrix.step', ['lead']);
        if ($case['cleans'] === 'saga') {
            $saga = $ctx->saga()->addCompensation('matrix.cleanup', ['1', []], self::RETRY)->addCompensation('matrix.cleanup', ['2', []], self::RETRY);

            return $saga->run(fn (): string => $this->main($ctx, $case));
        }
        try {
            return $this->main($ctx, $case);
        } catch (Throwable $error) {
            $caught = self::kind($error);
            if (! ($case['catches'] === 'any' || $case['catches'] === 'type' && $error instanceof WorkflowCancelled
                || $case['catches'] === 'scope_id' && $error instanceof WorkflowCancelled && ($error->context?->scopeId ?? null) === $this->innermost)) {
                throw $error;
            }
            echo "caught:{$caught}\n";
            if ($caught === 'replaced' && $error->getMessage() !== 'replaced') {
                echo 'error: ', $error->getMessage(), "\n";
            }
            $first = static fn (): mixed => $ctx->activity('matrix.cleanup', ['1', []], self::RETRY);
            $second = static fn (): mixed => $ctx->activity('matrix.cleanup', ['2', []], self::RETRY);
            $both = static function () use ($first, $second): void {
                $first();
                $second();
            };
            if ($case['cleans'] === 'again') {
                try {
                    $first();
                } catch (WorkflowCancelled) {
                    $first();
                }
                $second();
            } elseif ($case['cleans'] === 'shield') {
                $ctx->cancellationShield($both);
            } elseif ($case['cleans'] === 'plain') {
                $both();
            }

            return match ($case['ends']) {
                'returns' => 'returned',
                'wrapped' => throw new RuntimeException('wrapped', 0, $error),
                'replaced' => throw new RuntimeException('replaced'),
                default => throw $error,
            };
        }
    }

    /** @return list<string> */
    #[Query('trace')]
    public function trace(QueryContext $context): array
    {
        return ['replayed'];
    }

    #[Signal('go')]
    public function go(): void
    {
    }

    #[Update('cancel')]
    public function cancel(QueryContext $context, string $target): string
    {
        $opened = array_column(array_column($context->events('CancellationScopeOpened'), 'payload'), 'scope_id');
        $context->requestScopeCancellation($opened[0], 'stop');

        return 'asked';
    }

    /** @param array<string, mixed> $case */
    private function main(WorkflowContext $ctx, array $case): string
    {
        $body = fn (CancellationScope $scope): mixed => $case['place'] === 'inner' ? $this->outer($ctx, $scope, $case) : $this->inside($ctx, $scope, $case);
        match ($case['place']) {
            'root' => $this->wait($ctx, $case),
            'scope_in_shield' => $ctx->cancellationShield(static fn (): mixed => $ctx->cancellationScope($body)),
            default => $ctx->cancellationScope($body),
        };
        // The scope returned, so the run's cancellation arrives here.
        $ctx->activity('matrix.step', ['after']);

        return 'after';
    }

    /** @param array<string, mixed> $case */
    private function outer(WorkflowContext $ctx, CancellationScope $scope, array $case): void
    {
        $this->innermost = $scope->id;
        try {
            $ctx->cancellationScope(fn (CancellationScope $inner): mixed => $this->inside($ctx, $inner, $case));
        } catch (Throwable $error) {
            if ($case['leaves'] !== 'handled_outside') {
                throw $error;
            }
        }
    }

    /** The innermost scope: what the case does with the cancellation before it leaves. @param array<string, mixed> $case */
    private function inside(WorkflowContext $ctx, CancellationScope $scope, array $case): void
    {
        $this->innermost = $scope->id;
        $waiting = function () use ($ctx, $case): void {
            $this->wait($ctx, $case);
            if (str_contains($case['place'], 'shield')) {
                $ctx->activity('matrix.step', ['held']);
                echo "held\n";
            }
        };
        try {
            if ($case['place'] === 'shield_in_scope') {
                $ctx->cancellationShield($waiting);
                $ctx->activity('matrix.step', ['after']);
            } else {
                $waiting();
            }
        } catch (WorkflowCancelled $error) {
            if ($case['records']) {
                $ctx->sideEffect(static fn (): string => 'leaving');
            }
            match ($case['leaves']) {
                'handled' => null,
                'wrapped' => throw new RuntimeException('wrapped', 0, $error),
                'replaced' => throw new RuntimeException('replaced'),
                default => throw $error,
            };
        }
    }

    /** @param array<string, mixed> $case */
    private function wait(WorkflowContext $ctx, array $case): void
    {
        $long = $case['settles'] ? 8 : 600;
        match ($case['step']) {
            'activity' => $ctx->activity('matrix.step', ['step']),
            'timer' => $ctx->sleep($long),
            'child' => $ctx->childWorkflow('matrix.child'),
            'condition' => $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go'),
            'group' => $ctx->all([$ctx->deferActivity('matrix.step', ['member']), $ctx->deferTimer($long)]),
            'selection' => $ctx->select(['work' => $ctx->deferActivity('matrix.step', ['member']), 'timeout' => $ctx->deferTimer(600)]),
        };
    }

    private static function kind(Throwable $error): string
    {
        if ($error instanceof WorkflowCancelled) {
            return $error->context instanceof ScopedCancellationContext ? 'scope' : 'run';
        }

        return $error->getPrevious() instanceof WorkflowCancelled ? 'wrapped' : 'replaced';
    }
}

/** Follows a case of races-v1.json: a cancellation before, in or after a race or a group. */
final class MatrixRace
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.race')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $open = static fn (string $key): mixed => $ctx->deferCondition(static fn (): bool => $ctx->signals('go') !== [], $key);
        $child = static fn (): mixed => $ctx->deferChildWorkflow('matrix.child');
        $inScope = static function () use ($ctx): void {
            $ctx->cancellationScope(static function () use ($ctx): void {
                try {
                    $ctx->sleep(600);
                } catch (WorkflowCancelled) {
                    // The run's own cancellation arrives at the next step outside.
                }
            });
        };
        $waits = [
            'timer' => static fn (): mixed => $ctx->sleep(600),
            'activity' => static fn (): mixed => $ctx->activity('matrix.step', ['held']),
            'child' => static fn (): mixed => $ctx->childWorkflow('matrix.child'),
            'condition' => static fn (): mixed => $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'go'),
            'race' => static fn (): mixed => $ctx->select(['went' => $open('go'), 'timeout' => $ctx->deferTimer(600)]),
            'group' => static fn (): mixed => $ctx->all([$ctx->deferActivity('matrix.step', ['held']), $ctx->deferTimer(600)]),
            'in_scope' => static fn (): mixed => $ctx->cancellationScope(static fn (): mixed => $ctx->sleep(600)),
            'in_scope_plain' => static fn (): mixed => $ctx->cancellationScope(static fn (): mixed => $ctx->sleep(600)),
            'scope' => $inScope,
            'scopes' => function () use ($ctx, $inScope): void {
                $inScope();
                $this->giveUp($ctx, late: true);
            },
        ];
        if (isset($case['parent'])) {
            try {
                $ctx->childWorkflow('matrix.race', [['parent' => null] + $case], ['workflow_id' => $case['parent']]);
            } catch (ChildWorkflowFailed) {
                return 'the child ended';
            }

            return 'the child finished';
        }
        $read = static fn (): string => $ctx->messageStream('inbox')->receive(1)[0]->arguments[0]['label'];
        // Mistakes in the code of a workflow for locals-v1.json. The worker fails the task because of them.
        $faults = [
            'undeclared' => static fn (): mixed => $ctx->waitCondition(static fn (): bool => $ctx->signals('undeclared') !== [], 'undeclared'),
            'unawaited' => static fn (): mixed => $ctx->deferTimer(600),
            'unwritable' => static fn (): mixed => $ctx->activity('matrix.step', [static fn (): string => 'a function']),
            'unread' => static fn (): mixed => [$read(), $ctx->waitCondition(static fn (): bool => $ctx->signals('undeclared') !== [], 'undeclared')],
        ];
        $locals = static function () use ($ctx, $case): void {
            foreach (range(1, $case['count'] ?? 2) as $number) {
                $ctx->localActivity('matrix.held', [(string) $number]);
                if ($number === ($case['pause'] ?? 0)) {
                    $ctx->sleep(1);
                }
            }
        };
        $interrupted = function () use ($ctx, $case, $waits, $open, $child, $read, $faults, $locals): string {
            if (isset($case['reads'])) {
                $label = $read();
                if ($case['reads'] === 'last') {
                    return $label;
                }
            }
            isset($case['wait']) ? $waits[$case['wait']]() : match ($case['race']) {
                'condition' => $ctx->select(['went' => $open('go'), 'timeout' => $ctx->deferTimer(600)]),
                'child' => $ctx->select(['work' => $child(), 'timeout' => $ctx->deferTimer(600)]),
                'conditions' => $ctx->all([$open('left'), $open('right')]),
                'children' => $ctx->all([$child(), $child()]),
                'work' => $ctx->activity('matrix.work', [$case['label']]),
                'local' => $ctx->localActivity('matrix.held', ['1']),
                'local_odd' => $this->resultThatNoPayloadHolds($ctx, $case['attempts']),
                'local_condition', 'local_failing' => $this->localFirst($ctx, $case['race'] === 'local_failing'),
                'locals' => $locals(),
            };
            if (getenv('FAULT')) {
                $faults[getenv('FAULT')]();

                return 'returned';
            }
            if (isset($case['reads'])) {
                $ctx->continueAsNew([['reads' => 'last'] + $case]);
            }
            $ctx->activity(getenv('AFTER') ?: 'matrix.step', ['after']);

            return 'returned';
        };
        $kind = getenv('REPLAY_CLEANUP') ?: $case['cleanup'];
        if ($kind === 'uncaught') {
            return $interrupted();
        }
        if ($kind === 'saga' || $kind === 'saga_refused') {
            $saga = $ctx->saga();
            $kind === 'saga'
                ? $saga->addCompensation('matrix.cleanup', ['1', []], ['retry_policy' => ['max_attempts' => 5]])
                : $saga->addCompensation('matrix.refuse', ['tidy'], ['retry_policy' => ['max_attempts' => 1]]);

            return $saga->run($interrupted);
        }
        try {
            return $interrupted();
        } catch (WorkflowCancelled $cancelled) {
            if ($kind === 'continue') {
                $ctx->continueAsNew([$case]);
            }
            if ($kind === 'own_error') {
                throw new RuntimeException('the card is closed', previous: $cancelled);
            }
            $cleanUp = function () use ($ctx, $kind): void {
                $this->tidy($ctx, $kind);
                $ctx->activity('matrix.cleanup', ['1', []], ['retry_policy' => ['max_attempts' => 5]]);
            };
            ($case['wait'] ?? null) === 'in_scope' ? $ctx->cancellationShield($cleanUp) : $cleanUp();

            if (($case['ends'] ?? null) === 'own_error') {
                throw new RuntimeException('the card is closed', previous: $cancelled);
            }

            return $kind === 'returns' || ($case['ends'] ?? null) === 'returns' ? 'returned' : throw $cancelled;
        }
    }

    /** The step that the cleanup takes before its activity. */
    private function tidy(WorkflowContext $ctx, string $kind): void
    {
        $local = static fn (): mixed => $ctx->localActivity('matrix.local', ['tidy']);
        $met = match ($kind) {
            'nothing', 'returns' => null,
            'refused' => $ctx->activity('matrix.refuse', ['tidy'], ['retry_policy' => ['max_attempts' => 1]]),
            'child_refused' => $ctx->childWorkflow('matrix.refusing'),
            'activity' => $ctx->activity('matrix.step', ['tidy']),
            'local_activity' => $local(),
            'local_group' => $ctx->all([$local, $local]),
            'timer' => $ctx->sleep(1),
            'side_effect' => $ctx->sideEffect(static fn (): string => 'tidy'),
            'version' => $ctx->getVersion('tidy', 1, 1),
            'memo' => $ctx->upsertMemo(['matrix' => 'tidy']),
            'selection_timer' => $ctx->select(['work' => $ctx->deferActivity('matrix.step', ['tidy'], ['queue' => 'nobody']), 'timeout' => $ctx->deferTimer(1)]),
            'children' => $ctx->all([$ctx->deferChildWorkflow('matrix.child'), $ctx->deferChildWorkflow('matrix.child')]),
            // Nobody has this ID. History shows that the Server got the signal.
            'external_signal' => $ctx->signalExternalWorkflow('nobody', 'arrive'),
            'service_call' => self::callNobody($ctx),
            'scope_child' => $ctx->cancellationScope(static fn (): mixed => $ctx->childWorkflow('matrix.child')),
            'group' => $ctx->all([$ctx->deferActivity('matrix.step', ['tidy']), $ctx->deferTimer(3)]),
            'selection' => $ctx->select(['work' => $ctx->deferActivity('matrix.step', ['tidy']), 'timeout' => $ctx->deferTimer(600)]),
            'child' => $ctx->childWorkflow('matrix.child'),
            'scope' => $ctx->cancellationScope(static fn (): mixed => $ctx->activity('matrix.step', ['tidy'])),
            'condition' => $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'tidy'),
            'limit' => $ctx->waitCondition(static fn (): bool => false, 'tidy', 6),
            'give_up' => $this->giveUp($ctx),
            'give_up_in_shield' => $ctx->cancellationShield(fn (): mixed => $this->giveUp($ctx)),
        };
        if ($kind === 'limit' && $met) {
            throw new RuntimeException('a condition that is false was met');
        }
    }

    private static function callNobody(WorkflowContext $ctx): void
    {
        try {
            $ctx->serviceOperation('nowhere', 'matrix', 'tidy');
        } catch (ServiceOperationFailed) {
            // History shows that the Server got the call.
        }
    }

    private function giveUp(WorkflowContext $ctx, bool $late = false): bool
    {
        return $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $late): bool {
            try {
                if ($late) {
                    $ctx->waitCondition(static fn (): bool => true, 'late');
                }
                $scope->cancel('too slow');
                $ctx->sleep(600);
            } catch (WorkflowCancelled) {
                return true;
            }

            throw new RuntimeException("the wait in a cancelled scope wasn't interrupted");
        });
    }

    private function resultThatNoPayloadHolds(WorkflowContext $ctx, int $attempts): void
    {
        try {
            $ctx->localActivity('matrix.odd', ['odd'], ['retry_policy' => ['max_attempts' => $attempts]]);
        } catch (ActivityFailed $failed) {
            echo "failure {$failed->getMessage()}\n";

            return;
        }
        throw new RuntimeException('the workflow got a result that no payload can hold');
    }

    private function localFirst(WorkflowContext $ctx, bool $fails): bool
    {
        try {
            $ctx->localActivity('matrix.held', [$fails ? 'fails' : '1']);
        } catch (Throwable $error) {
            if (!$fails || $error instanceof WorkflowCancelled) {
                throw $error;
            }
        }

        return $ctx->waitCondition(static fn (): bool => $ctx->signals('go') !== [], 'held');
    }

    /** @return list<string> */
    #[Query('trace')]
    public function trace(QueryContext $context): array
    {
        return ['replayed'];
    }

    #[Signal('go')]
    public function go(): void
    {
    }
}

/** Follows a case of refunds-v1.json: a cleanup that takes a while. */
final class MatrixRefund
{
    #[Update('cancel')]
    public function cancel(QueryContext $context, string $target): string
    {
        $opened = array_column(array_column($context->events('CancellationScopeOpened'), 'payload'), 'scope_id');
        $context->requestScopeCancellation($opened[array_key_last($opened)], 'stop');

        return 'asked';
    }

    /** @param array<string, mixed> $case */
    #[Workflow('matrix.refund')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        $refunds = static fn () => $ctx->cancellationShield(static function () use ($ctx, $case): void {
            if ($case['timer']) {
                $ctx->sleep($case['timer']);
            }
            foreach ($case['seconds'] as $number => $seconds) {
                $refund = [(string) $number, $seconds];
                if ($case['beside']) {
                    $ctx->all([$ctx->deferActivity('matrix.refund', $refund), $ctx->deferTimer($case['beside'])]);
                    continue;
                }
                $case['local'] ? $ctx->localActivity('matrix.refund.local', $refund) : $ctx->activity('matrix.refund', $refund, $case['once'] ? ['retry_policy' => ['max_attempts' => 1]] : []);
            }
        });
        try {
            $body = static function (CancellationScope $scope) use ($ctx, $case, $refunds): void {
                if ($case['where'] === 'saga_waits') {
                    $saga = $ctx->saga();
                    foreach ($case['seconds'] as $number => $seconds) {
                        $saga->addCompensation('matrix.refund', [(string) $number, $seconds]);
                    }
                    $saga->run(static function () use ($ctx, $case, $scope): void {
                        if ($case['by'] === 'workflow') {
                            $ctx->sleep(2);
                            $scope->cancel('stop', $case['time'] ?: null);
                        }
                        $ctx->sleep(600);
                    });
                }
                if ($case['by'] === 'workflow') {
                    if ($case['silent']) {
                        $silent = $ctx->deferActivity('matrix.silent', [], ['queue' => $case['silent'], 'start_to_close_timeout' => 600,
                            'cancellation_policy' => 'wait_cancellation_completed', 'retry_policy' => ['max_attempts' => 1]]);
                        $ctx->select(['silent' => $silent, 'timer' => $ctx->deferTimer(3)]);
                    } else {
                        $ctx->sleep(2);
                    }
                    $scope->cancel('stop', $case['time'] ?: null);
                }
                if ($case['where'] === 'open') {
                    $refunds();
                }
                if ($case['where'] === 'saga') {
                    $saga = $ctx->saga();
                    foreach ($case['seconds'] as $number => $seconds) {
                        $saga->addCompensation('matrix.refund', [(string) $number, $seconds]);
                    }
                    try {
                        $saga->run(static fn (): mixed => $ctx->activity('matrix.refuse', ['step'], ['retry_policy' => ['max_attempts' => 1]]));
                    } catch (ActivityFailed) {
                        // The refunds are done, and the next step gets the cancellation.
                    }
                }
                try {
                    $ctx->sleep(600);
                } catch (WorkflowCancelled $request) {
                    if ($case['where'] === 'inside') {
                        $refunds();
                    }
                    throw $request;
                }
            };
            $ctx->cancellationScope($case['outer'] ? static fn (): mixed => $ctx->cancellationScope($body) : $body);
        } catch (WorkflowCancelled $request) {
            if ($case['where'] === 'after') {
                $refunds();
            }
            if ($case['by'] === 'client') {
                throw $request;
            }
        }

        return $ctx->activity('matrix.step', ['after']);
    }
}

/** The replayer compares the steps, but not the end of the run. */
/** The worker sends another text for an empty message, and none of the zero bytes. The Server shortens a long one. */
function sameMessage(string $thrown, string $recorded): bool
{
    $thrown = trim(str_replace("\0", '', $thrown));

    return $thrown === '' || str_starts_with($thrown, mb_substr(trim(str_replace("\0", '', $recorded)), 0, 1000));
}

function endsAsRecorded(array $closing, ?array $last, ?Throwable $error, bool $cancelled): bool
{
    ['type' => $kind, 'payload' => $payload] = $closing;
    if (($payload['cancellation_cleanup']['outcome'] ?? null) === 'deadline_expired' || ($payload['timeout_cleanup']['outcome'] ?? null) === 'expired') {
        return true; // the Server closed the run, not the workflow
    }
    $codec = new AvroPayloadCodec();

    return match ($kind) {
        'WorkflowCompleted' => ($last['type'] ?? '') === 'complete_workflow' && $codec->decodeEnvelope($last['result']) == $codec->decodeEnvelope($payload['output']),
        'WorkflowContinuedAsNew' => ($last['type'] ?? '') === 'continue_as_new',
        'WorkflowTerminated' => $error === null, // the Server closed it, in the middle of a task
        'WorkflowFailed' => $error !== null && sameMessage($error->getMessage(), $payload['message']),
        // A run that was cancelled before, or whose time is over, ends as that, also if its workflow returns or continues as new.
        'WorkflowCancelled', 'WorkflowTimedOut' => $cancelled && ($error !== null || in_array($last['type'] ?? '', ['complete_workflow', 'continue_as_new'], true)),
    };
}

if (getenv('REPLAY')) {
    $export = (string) file_get_contents((string) getenv('REPLAY'));
    $body = json_decode($export, true, 512, JSON_THROW_ON_ERROR)['replay_body'];
    $workflow = match ($body['workflow']['workflow_type']) {
        'matrix.case' => new MatrixCase(),
        'matrix.exit' => new MatrixExit(),
        'matrix.refund' => new MatrixRefund(),
        'matrix.race' => new MatrixRace(),
        'matrix.children' => new MatrixChildren(),
        'matrix.handle' => new MatrixHandle(),
        'matrix.overlap' => new MatrixOverlap(),
        'matrix.program' => new MatrixProgram(),
        'matrix.await' => new MatrixAwait(),
        'matrix.kept' => new MatrixKept(),
        'matrix.losers' => new MatrixLosers(),
        'matrix.checkpoints' => new MatrixCheckpoints(),
        'matrix.conflicts' => new MatrixConflicts(),
        'matrix.layers' => new MatrixLayers(),
        'matrix.nested' => new MatrixNested(),
        'matrix.outside' => new MatrixOutside(),
        'matrix.starts' => new MatrixStarts(),
        'matrix.steps' => new MatrixSteps(),
        'matrix.unwritable' => new MatrixUnwritable(),
        'matrix.misread' => new MatrixMisread(),
        'matrix.reports' => new MatrixReports(),
        'matrix.messages' => new MatrixMessages(),
        'matrix.values' => new MatrixValues(),
    };
    $error = $last = null;
    try {
        $replay = (new Replayer(new AvroPayloadCodec()))->replayPortableHistory($workflow->run(...), $export, 'matrix');
        $last = $replay->commands === [] ? null : $replay->commands[array_key_last($replay->commands)];
        $error = $replay->terminalFailure; // a step's failure that the workflow didn't handle
    } catch (NonDeterministicWorkflow $error) {
        exit("replay: {$error->getMessage()}\n");
    } catch (Throwable $error) {
    }
    $ends = array_filter($body['history_events'], static fn (array $event): bool => in_array($event['type'], ['WorkflowCancelled', 'WorkflowCompleted', 'WorkflowContinuedAsNew', 'WorkflowFailed', 'WorkflowTerminated', 'WorkflowTimedOut'], true));
    $closing = $ends[array_key_last($ends)];
    $cancelled = in_array('CooperativeCancellationRequested', array_column(array_slice($body['history_events'], 0, array_key_last($ends)), 'type'), true);
    echo 'replayed to ', $error === null ? json_encode($last) : $error::class . ': ' . $error->getMessage(), "\n";
    if (!endsAsRecorded($closing, $last, $error, $cancelled)) {
        exit("history ends with {$closing['type']}: " . json_encode($closing['payload']) . "\n");
    }
    exit("replay ok\n");
}

$serve = static function (bool $workflows, int $process): never {
    $client = new Client((string) getenv('DW_SERVER_URL'), controlToken: (string) getenv('DW_AUTH_TOKEN'), workerToken: getenv('DW_WORKER_TOKEN') ?: (string) getenv('DW_AUTH_TOKEN'), namespace: 'default');
    $log = static function (string $event, array $context): void {
        if (in_array($event, ['worker.activity_delivery_abandoned', 'worker.activity_delivery_expired', 'worker.activity_delivery_invalid'], true)) {
            // The worker got an activity and didn't start it.
            echo 'note ', $event, ' ', $context['reason'] ?? (isset($context['exception']) ? $context['exception']->getMessage() : ''), "\n";
        }
        if (in_array($event, ['worker.handler_failed', 'worker.fatal_failure', 'worker.task_abandoned', 'worker.claim_aborted'], true)) {
            if (($context['exception'] ?? null) instanceof WorkflowCancelled) {
                return; // how a workflow closes its run as cancelled
            }
            $error = isset($context['exception']) ? $context['exception']->getMessage() : ($context['reason'] ?? '');
            // "task failed" is what the driver looks for when the same task fails again and again.
            // While stored-v1.json has the storage away, each new try fails.
            echo $event === 'worker.claim_aborted' || preg_match('/it fails|the card is closed|^(wrapped|replaced)$|external_payload_unavailable|external payload upload failed/', $error) === 1 ? 'note ' : 'error task failed ', $event, ' ', substr($error, 0, 400), "\n";
        }
    };
    $worker = new Worker($client, (string) getenv('TASK_QUEUE'),
        workerId: getenv('WORKER_ID') ? getenv('WORKER_ID') . "-{$process}" : null,
        stickyCacheCapacity: max(1, (int) getenv('CACHE_SIZE')), stickyCacheTtlSeconds: (int) getenv('CACHE_SIZE') > 0 ? 300 : 1, diagnosticListener: $log,
        activityProcesses: (bool) getenv('PREPARED'));
    MatrixProgram::$worker = $worker;
    $refund = static function (ActivityContext $ctx, string $label, int $seconds): string {
        echo "refund {$label}\n";
        sleep($seconds);

        return $label;
    };
    if ($workflows) {
        $worker->registerActivity('matrix.refund.local', $refund);
        $worker->register(new WorkflowFactory(static fn (): MatrixCase => new MatrixCase()));
        $worker->register(new WorkflowFactory(static fn (): MatrixExit => new MatrixExit()));
        $worker->register(new WorkflowFactory(static fn (): MatrixRefund => new MatrixRefund()));
        $worker->register(new WorkflowFactory(static fn (): MatrixRace => new MatrixRace()));
        $worker->register(new WorkflowFactory(static fn (): MatrixChildren => new MatrixChildren()));
        $worker->register(new WorkflowFactory(static fn (): MatrixHandle => new MatrixHandle()));
        $worker->register(new WorkflowFactory(static fn (): MatrixOverlap => new MatrixOverlap()));
        $worker->register(new WorkflowFactory(static fn (): MatrixProgram => new MatrixProgram()));
        $worker->register(new WorkflowFactory(static fn (): MatrixKept => new MatrixKept()));
        $worker->register(new WorkflowFactory(static fn (): MatrixAwait => new MatrixAwait()));
        $worker->register(new WorkflowFactory(static fn (): MatrixLosers => new MatrixLosers()));
        $worker->register(new WorkflowFactory(static fn (): MatrixCheckpoints => getenv('AFTER') ? new MatrixCheckpoints() : new MatrixCheckpointsWithRelease()));
        $worker->register(new WorkflowFactory(static fn (): MatrixConflicts => new MatrixConflicts()));
        $worker->register(new WorkflowFactory(static fn (): MatrixLayers => new MatrixLayers()));
        $worker->register(new WorkflowFactory(static fn (): MatrixNested => new MatrixNested()));
        $worker->register(new WorkflowFactory(static fn (): MatrixOutside => new MatrixOutside()));
        $worker->register(new WorkflowFactory(static fn (): MatrixLate => new MatrixLate()));
        $worker->register(new WorkflowFactory(static fn (): MatrixStarts => new MatrixStarts()));
        $worker->register(new WorkflowFactory(static fn (): MatrixUnwritable => new MatrixUnwritable()));
        $worker->register(new WorkflowFactory(static fn (): MatrixMisread => new MatrixMisread()));
        $worker->registerWorkflow('matrix.misread.child', static fn (WorkflowContext $ctx): int => MatrixMisread::EXACT);
        $worker->register(new WorkflowFactory(static fn (): MatrixReports => new MatrixReports()));
        $worker->registerActivity('matrix.heavy.local', MatrixReports::heavy(...));
        $worker->registerActivity('matrix.beats.local', MatrixUnwritable::beat(...));
        $worker->register(new WorkflowFactory(static fn (): MatrixSteps => new MatrixSteps()));
        $worker->register(new WorkflowFactory(static fn (): MatrixSleeper => new MatrixSleeper()));
        $worker->register(new WorkflowFactory(static fn (): MatrixMessages => new MatrixMessages()));
        $worker->register(new WorkflowFactory(static fn (): MatrixValues => new MatrixValues()));
        $worker->registerWorkflow('matrix.values.child', static fn (WorkflowContext $ctx, mixed $value, bool $fails): mixed => $fails ? throw new RuntimeException($value) : $value);
        $worker->registerActivity('matrix.echo.local', static fn (ActivityContext $ctx, mixed $value): mixed => $value);
        $worker->registerActivity('matrix.fail.local', static fn (ActivityContext $ctx, string $message): mixed => throw new RuntimeException($message));
        $worker->registerActivity('matrix.fail.typed', static fn (ActivityContext $ctx, string $type): mixed => throw ActivityFailure::nonRetryable($type, 'it fails'));
        $worker->registerWorkflow('matrix.child', static fn (WorkflowContext $ctx): string => 'child');
        $worker->registerWorkflow('matrix.refusing', static fn (WorkflowContext $ctx): string => throw new RuntimeException('the card is closed'));
        $worker->registerActivity('matrix.odd', static function (ActivityContext $ctx, string $label): Closure {
            echo "local {$label}\n";

            return static fn (): string => 'a function';
        });
        // A name of its own: a workflow process with matrix.step would also take the ordinary activities, and wait for them.
        $worker->registerActivity('matrix.held', static function (ActivityContext $ctx, string $label): string {
            echo "local {$label}\n";
            for ($beat = 0; !file_exists((string) getenv('RELEASE')) && !file_exists(getenv('RELEASE') . "-{$label}"); $beat++) {
                if (getenv('BEATS') && $beat % 10 === 0) {
                    $ctx->heartbeat();
                }
                usleep(50_000);
                clearstatcache();
            }

            return $label === 'fails' ? throw new RuntimeException('it fails') : $label;
        });
        $worker->registerActivity('matrix.program.local', MatrixProgram::work(...));
        $worker->registerActivity('matrix.local', static fn (ActivityContext $ctx, string $label): string => $label);
        $worker->registerActivity('matrix.busy', static function (ActivityContext $ctx, int $ms): void {
            usleep($ms * 1000);
        });
    } else {
        $worker->registerActivity('matrix.program.work', MatrixProgram::work(...));
        $worker->registerActivity('matrix.beats', MatrixUnwritable::beat(...));
        $worker->registerActivity('matrix.heavy', MatrixReports::heavy(...));
        $worker->registerActivity('matrix.value', static fn (ActivityContext $ctx): mixed => MatrixUnwritable::value());
        $worker->registerActivity('matrix.number', static fn (ActivityContext $ctx): int => MatrixMisread::EXACT);
        $worker->registerActivity('matrix.text', static fn (ActivityContext $ctx): string => str_repeat('x', 5000));
        $worker->registerActivity('matrix.step', static fn (ActivityContext $ctx, string $label): string => $label);
        $worker->registerActivity('matrix.beating', static function (ActivityContext $ctx, int $ms): string {
            $ctx->heartbeat();
            for ($end = hrtime(true) + $ms * 1_000_000; hrtime(true) < $end;) {
                usleep(50_000); // SIGTERM ends one usleep, however long it is
            }

            return 'beating';
        });
        $worker->registerActivity('matrix.echo', static fn (ActivityContext $ctx, mixed $value): mixed => $value);
        $worker->registerActivity('matrix.fail', static fn (ActivityContext $ctx, string $message): mixed => throw new RuntimeException($message));
        $worker->registerActivity('matrix.report', static fn (ActivityContext $ctx, string $read): string => $read);
        $worker->registerActivity('matrix.cleanup', static fn (ActivityContext $ctx, string $label, array $trace): string => $label);
        $worker->registerActivity('matrix.refund', $refund);
        $worker->registerActivity('matrix.refuse', static fn (ActivityContext $ctx, string $label): string => throw new RuntimeException('the card is closed'));
        $worker->registerActivity('matrix.work', static function (ActivityContext $ctx, string $label): string {
            echo "work {$label}\n";
            sleep(5);

            return $label;
        });
        $worker->registerActivity('matrix.failing', static fn (ActivityContext $ctx, string $label): string => throw new RuntimeException('it fails'));
    }
    try {
        $worker->run((int) (getenv('POLL_SECONDS') ?: 2));
        exit(0);
    } catch (Throwable $error) {
        echo 'error the worker stopped: ', $error->getMessage(), "\n";
        exit(1);
    }
};

$children = [];
foreach ([true, true, true, false, false, false, false] as $process => $workflows) {
    $pid = pcntl_fork();
    if ($pid === 0) {
        $serve($workflows, $process);
    }
    $children[$pid] = true;
}
pcntl_async_signals(true);
$stopping = false;
pcntl_signal(SIGTERM, static function () use (&$children, &$stopping): void {
    $stopping = true;
    array_map(static fn (int $pid): bool => posix_kill($pid, SIGTERM), array_keys($children));
    // An activity whose answer the driver still holds would end only with its lease.
    if (getenv('SHUTDOWN') !== 'default') {
        pcntl_alarm((int) (getenv('SHUTDOWN') ?: 10));
    }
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
