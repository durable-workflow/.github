<?php

declare(strict_types=1);

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\ScopedCancellationContext;
use DurableWorkflow\Worker\WorkflowContext;

/**
 * The interpreter of the programs of ../../messages.py. ../../message-programs.md describes them.
 *
 * PHP has no wait for a signal by its name: the history keeps the signals, and a condition waits for them.
 */
final class MatrixMessages
{
    private array $program;

    /** @var array<string, list<int>> */
    private array $read;

    /** @var array<string, int> how many signals the runs before this one read */
    private array $before;

    private bool $hasScopes;

    #[Workflow('matrix.messages')]
    public function run(WorkflowContext $ctx, string $text): string
    {
        $this->program = json_decode($text, true, flags: JSON_THROW_ON_ERROR) + ['opens' => 0, 'updates' => 0];
        $this->read = $this->program['read'] ?? ['a' => [], 'b' => [], 's' => [], 't' => []];
        $this->before = array_map(count(...), $this->read);
        // A local activity can't run in a scope, nor after one was opened.
        $this->hasScopes = str_contains($text, '"scope"') || str_contains($text, '"given_up') || str_contains($text, '"stoppable"');
        try {
            foreach ($this->program['steps'] as $index => $step) {
                // Signals that a run took and nobody read end with it.
                if ($step['op'] === 'again' && $this->left('a') + $this->left('b') === 0) {
                    $ctx->continueAsNew([json_encode([
                        'steps' => array_slice($this->program['steps'], $index + 1), 'read' => $this->read,
                        'opens' => $this->arrived($ctx, 'opens'), 'updates' => $this->arrived($ctx, 'updates'),
                    ] + $this->program, JSON_THROW_ON_ERROR)]);
                }
                $this->follow($ctx, [$step]);
            }

            return $this->rest($ctx, false);
        } catch (WorkflowCancelled $cancelled) {
            $ctx->cancellationShield(fn (): string => $this->rest($ctx, true));

            throw $cancelled;
        }
    }

    #[Signal('a')]
    public function a(int $value): void
    {
    }

    #[Signal('b')]
    public function b(int $value): void
    {
    }

    #[Signal('open')]
    public function open(int $value): void
    {
    }

    #[Update('add')]
    public function add(QueryContext $context, int $value): int
    {
        return $value;
    }

    #[Update('stop')]
    public function stop(QueryContext $context, int $ms): bool
    {
        usleep($ms * 1000);
        $scope = $context->cancellationScopeId();
        if ($scope !== null) {
            $context->requestScopeCancellation($scope, 'given up', 600);
        }

        return $scope !== null;
    }

    private function left(string $name): int
    {
        return $this->program['totals'][$name] - count($this->read[$name]);
    }

    private function arrived(WorkflowContext $ctx, string $what): int
    {
        return $this->program[$what] + count($what === 'opens' ? $ctx->signals('open') : $ctx->updates('add'));
    }

    private function there(WorkflowContext $ctx, string $name): bool
    {
        return count($ctx->signals($name)) > count($this->read[$name]) - $this->before[$name];
    }

    private function take(WorkflowContext $ctx, string $name): void
    {
        $this->read[$name][] = $ctx->signals($name)[count($this->read[$name]) - $this->before[$name]][0];
    }

    private function wait(WorkflowContext $ctx, string $name): void
    {
        $ctx->waitCondition(fn (): bool => $this->there($ctx, $name), "signal-{$name}");
        $this->take($ctx, $name);
    }

    private function receive(WorkflowContext $ctx, string $name, int $most): void
    {
        foreach ($ctx->messageStream($name)->receive($most) as $message) {
            $this->read[$name][] = $message->arguments[0];
        }
    }

    private function until(WorkflowContext $ctx, string $what, int $count, ?int $seconds = null): void
    {
        $ctx->waitCondition(fn (): bool => $this->arrived($ctx, $what) >= $count, "{$what}-{$count}", $seconds);
    }

    private function givenUp(WorkflowContext $ctx, callable $body, bool $byUpdate = false): void
    {
        try {
            $ctx->cancellationScope(static function (CancellationScope $scope) use ($body, $byUpdate): void {
                if (! $byUpdate) {
                    $scope->cancel('given up', 600);
                }
                $body();
            });
        } catch (WorkflowCancelled $cancelled) {
            if (! $cancelled->context instanceof ScopedCancellationContext) {
                throw $cancelled;
            }
        }
    }

    /** @param list<array<string, mixed>> $steps */
    private function follow(WorkflowContext $ctx, array $steps): void
    {
        foreach ($steps as $step) {
            $done = null;
            try {
                $this->step($ctx, $step);
                $done = $step;
            } catch (Throwable $error) {
                $done = $step;
                throw $error;
            } finally {
                // Fails if the worker drops the run while it waits here. No other run may notice.
                count($done);
            }
        }
    }

    /** @param array<string, mixed> $step */
    private function step(WorkflowContext $ctx, array $step): void
    {
        ['op' => $op, 'name' => $name, 'seconds' => $seconds, 'count' => $count] = $step + ['name' => '', 'seconds' => 1, 'count' => 0];
        $condition = fn (string $what): mixed => $ctx->deferCondition(fn (): bool => $this->arrived($ctx, $what) >= $count, "{$what}-{$count}");
        $activity = static fn (): mixed => $ctx->deferActivity('matrix.step', ['step']);
        if (in_array($op, ['wait', 'stream', 'given_up', 'given_up_stream', 'stoppable'], true) && $this->left($name) === 0) {
            return;
        }
        switch ($op) {
            case 'wait':
                $this->wait($ctx, $name);
                break;
            case 'timed':
                if ($ctx->waitCondition(fn (): bool => $this->there($ctx, $name), "timed-{$name}", $seconds)) {
                    $this->take($ctx, $name);
                }
                break;
            case 'race':
            case 'any':
                if ($this->left('a') + $this->left('b') > 0) {
                    // The Server takes no race of two conditions.
                    [$first, $second] = $step['names'];
                    $ctx->waitCondition(fn (): bool => $this->there($ctx, $first) || $this->there($ctx, $second), "either-{$first}-{$second}");
                    $this->take($ctx, $this->there($ctx, $first) ? $first : $second);
                }
                break;
            case 'stream':
                $this->receive($ctx, $name, $step['max']);
                break;
            case 'given_up':
                $this->givenUp($ctx, fn () => $this->wait($ctx, $name));
                break;
            case 'stoppable':
                $this->givenUp($ctx, fn () => in_array($name, ['a', 'b'], true) ? $this->wait($ctx, $name) : $this->receive($ctx, $name, 1), true);
                break;
            case 'given_up_stream':
                $this->givenUp($ctx, fn () => $this->receive($ctx, $name, 1));
                break;
            case 'block':
                usleep($step['ms'] * 1000);
                break;
            case 'sleep':
                $ctx->sleep($seconds);
                break;
            case 'beating':
                $ctx->activity('matrix.beating', [$step['ms']]);
                break;
            case 'local':
                if (! $this->hasScopes) {
                    $ctx->localActivity('matrix.busy', [$step['ms']]);
                    break;
                }
                // no break
            case 'activity':
                $ctx->activity('matrix.step', ['step']);
                break;
            case 'side_effect':
                $ctx->sideEffect(static fn (): int => 1);
                break;
            case 'condition':
                $this->until($ctx, 'opens', $count, $seconds);
                break;
            case 'wait_update':
                $this->until($ctx, 'updates', $count, $seconds);
                break;
            case 'race_open':
                $ctx->select(['open' => $condition('opens'), 'late' => $ctx->deferTimer($seconds)]);
                break;
            case 'race_update':
                $ctx->select(['updates' => $condition('updates'), 'late' => $ctx->deferTimer($seconds)]);
                break;
            case 'race_timer':
                $won = $ctx->select(['never' => $ctx->deferCondition(static fn (): bool => false, 'never'), 'late' => $ctx->deferTimer($seconds)]);
                if ($won->index === 0) {
                    throw new LogicException("a condition that's never true won the race");
                }
                break;
            case 'race_activity':
                $ctx->select(['step' => $activity(), 'late' => $ctx->deferTimer(600)]);
                break;
            case 'group_open':
            case 'group_update':
                $what = $op === 'group_open' ? 'opens' : 'updates';
                $ctx->all([$ctx->deferCondition(fn (): bool => $this->arrived($ctx, $what) >= $count, "{$what}-{$count}", $seconds), $ctx->deferTimer(1)]);
                break;
            case 'group_activity':
            case 'group_timer':
                $ctx->all([$activity(), $ctx->deferTimer($seconds)]);
                break;
            case 'scope':
                $ctx->cancellationScope(fn () => $this->follow($ctx, $step['steps']));
                break;
            case 'shield':
                $ctx->cancellationShield(fn () => $this->follow($ctx, $step['steps']));
                break;
            case 'again': // The top level continues as new.
                break;
            default:
                throw new LogicException("unknown step {$op}");
        }
    }

    /** Reads what the steps left, and reports everything. */
    private function rest(WorkflowContext $ctx, bool $cancelled): string
    {
        foreach (['s', 't'] as $name) {
            while ($this->left($name) > 0) {
                $this->receive($ctx, $name, 2);
            }
        }
        foreach (['b', 'a'] as $name) {
            while ($this->left($name) > 0) {
                $this->wait($ctx, $name);
            }
        }
        if (! $cancelled) {
            $this->until($ctx, 'updates', $this->program['totals']['updates']);
        }
        $read = json_encode($this->read + ['updates' => $this->arrived($ctx, 'updates')], JSON_THROW_ON_ERROR);
        $ctx->activity('matrix.report', [$read]);

        return $read;
    }
}
