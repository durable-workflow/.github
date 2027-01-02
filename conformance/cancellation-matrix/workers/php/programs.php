<?php

declare(strict_types=1);

// The interpreter of the random programs: ../../random-programs.md has the format.

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\DurableOperationCancelled;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\ScopedCancellationContext;
use DurableWorkflow\Worker\WorkerSessionOptions;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixProgram
{
    private WorkflowContext $ctx;

    /** @var list<array{string, string}> what the workflow saw, and when */
    private array $seen = [];

    /** @var array<string, true> the places at which this process has waited */
    private static array $blocked = [];

    /** @var array<string, object> the handles of steps that the workflow awaits later */
    private array $kept = [];

    /** @var array<int, CancellationScope> the open scopes by their number in the program, from the outermost one on */
    private array $scopes = [];

    private int $cleaning = 0;

    /** The worker, which holds the sessions. */
    public static ?DurableWorkflow\Worker $worker = null;

    /** What a step with `sets` changes, and a condition with `flag` waits for. */
    private bool $flag = false;

    /** @param array<string, mixed> $program */
    #[Workflow('matrix.program')]
    public function run(WorkflowContext $ctx, array $program): array
    {
        $this->ctx = $ctx;
        $this->see(['op' => 'run'], 'started');
        try {
            $this->steps($program['steps']);
        } catch (WorkflowCancelled $cancelled) {
            if (!$ctx->isCancellationRequested()) {
                throw new LogicException('FAULT the cancellation of a scope left it');
            }
            $this->see(['op' => 'run'], 'interrupted');
            $this->clean($program['clean']);
            $this->clean([['op' => 'activity', 'id' => 'cleaned', 'ms' => 0, 'seen' => $this->seen]]);

            throw $cancelled;
        }

        return $this->seen;
    }

    #[Signal('go')]
    public function go(): void
    {
    }

    #[Update('note')]
    public function note(QueryContext $context): string
    {
        return 'noted';
    }

    #[Update('cancel')]
    public function cancelFromOutside(QueryContext $context, string ...$scopes): string
    {
        foreach ($scopes as $scope) {
            $context->requestScopeCancellation($scope, 'outside', 600);
        }

        return 'asked';
    }

    /** The workflow takes the cancellation here, and goes on without a shield. */
    private function caught(array $step): string
    {
        try {
            $this->steps($step['steps']);
        } catch (WorkflowCancelled) {
            return 'caught';
        }

        throw new LogicException('FAULT a call in a cancelled scope went on');
    }

    /** Nothing may interrupt a cleanup. */
    private function clean(array $steps): void
    {
        ++$this->cleaning;
        try {
            $this->steps($steps);
        } catch (WorkflowCancelled) {
            throw new LogicException('FAULT a cleanup was cancelled');
        } finally {
            --$this->cleaning;
        }
    }

    /** Notes what the workflow saw, and when. A replay has to come to the same. */
    private function see(array $step, string $text): void
    {
        $last = $this->seen === [] ? '' : $this->seen[array_key_last($this->seen)][0];
        try {
            $now = $this->ctx->replayNow()->format('Y-m-d\TH:i:s.u');
        } catch (\DurableWorkflow\Exception\ReplayClockUnavailable) {
            $now = $last ?: '2027-01-01T00:00:00.000000'; // 3.77.0 doesn't always have one.
        }
        if ($now < $last) {
            throw new LogicException("FAULT the clock went back from $last to $now");
        }
        $this->seen[] = [$now, implode(' ', [$step['op'], $step['id'] ?? $step['keep'] ?? '', $text])];
    }

    private function steps(array $steps): void
    {
        foreach ($steps as $step) {
            try {
                $this->see($step, self::text($this->step($step)));
                $this->flag = $this->flag || ($step['sets'] ?? false);
            } catch (ActivityFailed|ChildWorkflowFailed|DurableOperationCancelled $failed) {
                $this->see($step, self::why($failed));
            }
        }
    }

    /**
     * An export has the fields of an activity's failure in another order than a worker gets them, so they are sorted here. That can go when it's
     * fixed: https://github.com/durable-workflow/server/issues/2398
     */
    private static function text(mixed $value): string
    {
        $sorted = static function (mixed $part) use (&$sorted): mixed {
            if (!is_array($part)) {
                return $part;
            }
            if (isset($part['non_retryable'])) {
                ksort($part);
            }

            return array_map($sorted, $part);
        };

        return json_encode($sorted(json_decode(json_encode($value, JSON_THROW_ON_ERROR), true, flags: JSON_THROW_ON_ERROR)), JSON_THROW_ON_ERROR);
    }

    /** The kind of a failure, and which step it was. Of a group, it's the member that failed first. */
    private static function why(Throwable $failed): string
    {
        preg_match('/unlucky \d+|\d+ meant to fail/', $failed->getMessage(), $which);

        return implode(' ', [$failed::class, ...$which]);
    }

    private function step(array $step): mixed
    {
        return match ($step['op']) {
            'activity', 'child', 'timer', 'condition', 'group' => $this->plain($step),
            'race' => $this->race($step),
            'start' => $this->start($step),
            'join' => $this->join($step),
            'scope' => $this->scope($step),
            'shield' => $this->ctx->cancellationShield(fn (): mixed => $this->steps($step['steps'])),
            'caught' => $this->caught($step),
            'block' => $this->block($step),
            'effect' => $this->effect($step),
            'cancel' => $this->scopes[$step['id'] ?? array_key_last($this->scopes)]->cancel('inside', 600),
            'fail' => throw new RuntimeException(($step['id'] ?? '') . ' meant to fail' . self::odd($step)),
        };
    }

    // Steps that can also be a member of a group or a race.

    private function member(array $step): mixed
    {
        $ctx = $this->ctx;

        return match ($step['op']) {
            'activity' => $step['local'] ?? false ? fn (): mixed => $ctx->localActivity(...$this->call($step)) : $ctx->deferActivity(...$this->call($step)),
            'child' => $ctx->deferChildWorkflow('matrix.program', [$step], self::childOptions($step)),
            'timer' => $ctx->deferTimer($step['seconds']),
            'condition' => ($step['flag'] ?? false) ? $ctx->deferCondition(fn (): bool => $this->flag, "flag-{$step['id']}", $step['seconds'] ?? null) : $ctx->deferCondition(static fn (): bool => count($ctx->signals('go')) >= $step['signals'] && count($ctx->updates('note')) >= ($step['notes'] ?? 0), "signals-{$step['id']}", $step['seconds'] ?? null),
            'group' => fn (): array => $ctx->all(array_map($this->member(...), $step['members']), $step['policy'] ?? null),
        };
    }

    /** What the workflow passes to the call of an activity. */
    private function call(array $step): array
    {
        return [$step['local'] ?? false ? 'matrix.program.local' : 'matrix.program.work', [$step + ['seen' => array_slice($this->seen, -1)]], array_filter([
            'cancellation_policy' => $step['on_cancel'] ?? null, 'heartbeat_timeout' => $step['heartbeat'] ?? null, 'schedule_to_close_timeout' => $step['within'] ?? null, 'start_to_close_timeout' => $step['limit'] ?? null,
            'worker_session' => isset($step['session']) ? self::session($step, $this->ctx->runId)->toWire() : null,
            'retry_policy' => isset($step['attempts']) ? ['max_attempts' => $step['attempts'], 'backoff_seconds' => array_slice(isset($step['backoff']) ? [$step['backoff']] : [1, 2], 0, $step['attempts'] - 1)] : null,
        ])];
    }

    /** @param array<string, mixed> $step */
    private static function session(array $step, string $run): WorkerSessionOptions
    {
        return new WorkerSessionOptions($step['sid'] ?? $run, leaseSeconds: $step['session'], ttlSeconds: $step['ttl'] ?? 1800);
    }

    /** What the text of an error has, and JSON or PostgreSQL can't hold: a part of an emoji, as after a text was cut, or a NUL. */
    private static function odd(array $step): string
    {
        return ['half' => " \xF0\x9F", 'nul' => " \0"][$step['odd'] ?? ''] ?? '';
    }

    private static function childOptions(array $step): array
    {
        return array_filter(['cancellation_policy' => $step['on_cancel'] ?? null, 'parent_close_policy' => $step['on_close'] ?? null]);
    }

    private function plain(array $step): mixed
    {
        if (!($step['finally'] ?? false)) {
            return $this->await($step);
        }
        $done = null;
        try {
            $value = $this->await($step);
            $done = new ArrayObject();

            return $value;
        } catch (Throwable $error) {
            $done = new ArrayObject();

            throw $error;
        } finally {
            // Fails if the worker drops the run while it waits here. No other run may notice.
            $done->count();
        }
    }

    private function await(array $step): mixed
    {
        $member = $this->member($step);

        return $member instanceof Closure ? $member() : $this->ctx->all([$member])[0];
    }

    private function race(array $step): mixed
    {
        $first = $this->ctx->select(['x' => $this->member($step['members'][0]), 'y' => $this->member($step['members'][1])]);
        $this->see($step, "won by {$first->key}");
        if ($step['winner'] ?? false) {
            $this->see($step, 'the winner again ' . self::text($first->handles[$first->key]->await()));
        }
        $loser = $first->handles[$first->key === 'x' ? 'y' : 'x'] ?? null;
        if (isset($step['keep'])) {
            $this->kept[$step['keep']] = $loser;
        } elseif ($step['loser'] === 'await' && $loser !== null) {
            try {
                $this->see($step, 'lost ' . self::text($loser->await()));
            } catch (ActivityFailed|ChildWorkflowFailed|DurableOperationCancelled $failed) {
                $this->see($step, 'lost ' . self::why($failed));
            }
        } elseif ($step['loser'] === 'cancel' && $loser?->kind === 'timer') {
            $loser->cancel();
        }

        return $first->result();
    }

    /** Only a child can start on its own. Any other step is in a race, which something short wins. */
    private function start(array $step): string
    {
        $one = $step['step'];
        if ($one['op'] === 'child') {
            $this->kept[$step['keep']] = $this->ctx->startChildWorkflow('matrix.program', [$one], self::childOptions($one));

            return 'started';
        }
        // The Server takes no race of timers alone.
        $quick = $one['op'] === 'timer' ? $this->ctx->deferActivity('matrix.program.work', [['id' => "beside {$step['keep']}", 'ms' => 0]]) : $this->ctx->deferTimer(1);
        $this->kept[$step['keep']] = $this->ctx->select(['step' => $this->member($one), 'quick' => $quick])->handles['step'];

        return 'started';
    }

    private function join(array $step): mixed
    {
        $handle = $this->kept[$step['keep']] ?? null;
        if (!($step['again'] ?? false)) {
            unset($this->kept[$step['keep']]);
        }
        if ($handle === null) {
            return 'nothing';
        }
        try {
            return $handle->await();
        } catch (WorkflowCancelled $cancelled) {
            // The step was cancelled with its own scope, which the workflow has left.
            $scope = $cancelled->context instanceof ScopedCancellationContext ? $cancelled->context->scopeId : null;
            $open = array_map(static fn (CancellationScope $one): string => $one->id, $this->scopes);
            if ($this->cleaning === 0 && ($scope === null || in_array($scope, $open, true) || $this->ctx->isCancellationRequested())) {
                throw $cancelled;
            }

            return 'cancelled';
        }
    }

    /** The workflow's code takes long, but only once. A replay is quick, so what ended meanwhile comes before the next step in the history. */
    private function block(array $step): string
    {
        $here = "{$this->ctx->runId} {$step['id']}";
        if (!isset(self::$blocked[$here])) {
            self::$blocked[$here] = true;
            echo 'program '.json_encode(['what' => 'block', 'run' => $this->ctx->runId, 'id' => $step['id'], 'ms' => $step['ms']])."\n";
            usleep($step['ms'] * 1000);
        }

        return 'blocked';
    }

    /** Another value each time that it runs, so the workflow may see only the first one. */
    private function effect(array $step): string
    {
        $run = $this->ctx->runId;

        return $this->ctx->sideEffect(static function () use ($run, $step): string {
            echo 'program '.json_encode(['what' => 'effect', 'run' => $run, 'id' => $step['id']])."\n"; // in one piece, because several processes write here

            return bin2hex(random_bytes(8));
        });
    }

    private function scope(array $step): string
    {
        $ctx = $this->ctx;
        $before = $ctx->isCancellationRequested();
        $clean = fn () => $this->clean($step['clean'] ?? []);
        $cleanup = $step['bare'] ?? false ? $clean : static fn (): mixed => $ctx->cancellationShield($clean);
        $within = $step['within'] ?? false;
        try {
            $ctx->cancellationScope(function (CancellationScope $scope) use ($ctx, $step, $cleanup, $within): void {
                $this->scopes[$step['id']] = $scope;
                echo 'program '.json_encode(['what' => 'opened', 'run' => $ctx->runId, 'scope' => $step['id'], 'name' => $scope->id])."\n"; // in one piece, because several processes write here
                try {
                    $this->steps($step['steps']);
                } catch (WorkflowCancelled $cancelled) {
                    $this->see($step, 'interrupted');
                    if ($within) {
                        $cleanup();
                    }
                    throw $step['wrap'] ?? false ? new RuntimeException('wrapped', 0, $cancelled) : $cancelled;
                } finally {
                    unset($this->scopes[$step['id']]);
                }
            }, $step['shield'] ?? false);

            return 'left';
        } catch (WorkflowCancelled|RuntimeException $error) {
            $cancelled = $error instanceof WorkflowCancelled ? $error : $error->getPrevious();
            if (!$cancelled instanceof WorkflowCancelled) {
                throw $error;
            }
            if (!$within) {
                $cleanup();
            }
            // It can have come from further out. Then it goes on.
            return $ctx->isCancellationRequested() && !$before ? throw $cancelled : 'cancelled';
        }
    }

    /** @param array<string, mixed> $step */
    public static function work(ActivityContext $context, array $step): string
    {
        $say = static function (string $what, array $more = []) use ($context, $step): void {
            echo 'program '.json_encode(['what' => $what, 'run' => $context->runId, 'id' => $step['id'], 'attempt' => $context->attemptNumber, 'call' => $context->activityAttemptId, 'local' => $step['local'] ?? false] + $more)."\n"; // in one piece, because several processes write here
        };
        $say('start');
        $how = 'stopped';
        try {
            $end = hrtime(true) + $step['ms'] * 1_000_000;
            while (hrtime(true) < $end) {
                if (!($step['silent'] ?? false)) {
                    $context->heartbeat();
                }
                usleep((int) max(1, min(($step['every'] ?? 300) * 1000, ($end - hrtime(true)) / 1000)));
            }
            if ($context->attemptNumber <= ($step['fails'] ?? 0)) {
                $how = 'failed';
                if ($step['final'] ?? false) {
                    throw ActivityFailure::nonRetryable('matrix.final', "unlucky {$step['id']}");
                }

                throw new RuntimeException("unlucky {$step['id']}" . self::odd($step));
            }
            $how = 'returned';
            if ($step['closes'] ?? false) {
                self::$worker?->workerSession(self::session($step, $context->runId))->close();
            }

            return "did {$step['id']}";
        } finally {
            $say('end', ['how' => $how]);
        }
    }
}
