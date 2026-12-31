<?php

declare(strict_types=1);

use DurableWorkflow\Attribute\Query;
use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Codec\AvroMapValue;
use DurableWorkflow\Codec\AvroPayloadCodec;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\Replayer;
use DurableWorkflow\Worker\ScopedCancellationContext;
use DurableWorkflow\Worker\WorkflowContext;

/** The workflow of ../../values.py: it sets one value, and then waits while the worker is replaced. */
final class MatrixValues
{
    private const ATTRIBUTES = [
        'string' => ['MatrixText', 'string'], 'keyword' => ['MatrixKeyword', 'keyword'], 'keywords' => ['MatrixTags', 'keyword_list'], 'float' => ['MatrixRatio', 'float'],
    ];

    #[Workflow('matrix.values')]
    public function run(WorkflowContext $ctx, string $text): string
    {
        $case = json_decode($text, flags: JSON_THROW_ON_ERROR);
        $value = match (true) {
            isset($case->nested) => self::nested($case->nested, $case->levels),
            in_array($case->place, ['ending', 'race'], true) => $case->value,
            default => self::given($case->value),
        };
        $seen = $this->set($ctx, $case->place, $value);
        if (isset($case->nested)) {
            $seen = self::depth($seen);
        }
        $live = str_starts_with($case->place, 'local_') ? $ctx->sideEffect(static fn (): mixed => $seen) : null;
        $ctx->sleep(1);
        $ctx->waitCondition(static fn (): bool => $ctx->signals('done') !== [], 'done');
        if ($case->place === 'workflow_error') {
            throw new RuntimeException($case->value);
        }

        return json_encode(['value' => self::plain($seen), 'live' => $live], JSON_THROW_ON_ERROR | JSON_PRESERVE_ZERO_FRACTION);
    }

    /** @return list<string> */
    #[Query('trace')]
    public function trace(QueryContext $context, mixed $value): array
    {
        // PHP answers a query from history without running the workflow, so this replays the closed run.
        $codec = new AvroPayloadCodec();
        $input = $codec->decodeEnvelope($context->task['workflow_arguments'] ?? null);
        $end = array_values(array_filter($context->history, static fn (array $event): bool => ($event['event_type'] ?? null) === 'WorkflowFailed'))[0] ?? null;
        // A cancelled run and one whose time is over close like this, whatever the workflow does.
        $closed = in_array($context->history[array_key_last($context->history)]['event_type'] ?? null, ['WorkflowCancelled', 'WorkflowTimedOut'], true);
        try {
            $replay = (new Replayer($codec))->replay((new self())->run(...), $context->history, $input, 'matrix', ['workflow_type' => 'matrix.values',
                'workflow_id' => $context->workflowId, 'run_id' => $context->runId],
                localActivityExecutor: static fn () => throw new LogicException('A closed run must not run a local activity.'));
        } catch (WorkflowCancelled) {
            return ['replayed'];
        } catch (RuntimeException $error) {
            // The workflow's own error, if the run failed with it.
            return [($end !== null || $closed) && $error::class === RuntimeException::class ? 'replayed' : $error::class.': '.$error->getMessage()];
        }
        $commands = array_map(static fn ($command): string => is_array($command) ? $command['type'] : $command->type, $replay->commands);

        return $closed || $commands === ['complete_workflow'] ? ['replayed'] : ['The replay ends with '.json_encode($commands)];
    }

    #[Signal('done')]
    public function done(mixed $value): void
    {
    }

    #[Signal('value')]
    public function arrive(mixed $value): void
    {
    }

    #[Signal('fits_map')]
    public function fitsMap(array $value): void
    {
    }

    #[Signal('fits_list')]
    public function fitsList(array $value): void
    {
    }

    #[Signal('fits_optional')]
    public function fitsOptional(?string $value): void
    {
    }

    #[Signal('fits_float')]
    public function fitsFloat(float $value): void
    {
    }

    #[Update('value')]
    public function take(QueryContext $context, mixed $value): mixed
    {
        return $value;
    }

    #[Update('fail')]
    public function fail(QueryContext $context, mixed $value): mixed
    {
        throw new RuntimeException($value);
    }

    private static function nested(string $kind, int $levels): ?array
    {
        return array_reduce(range(1, $levels), static fn (?array $inner): array => $kind === 'maps' ? ['k' => $inner] : [$inner]);
    }

    private static function depth(mixed $value): int
    {
        for ($levels = 0; $value !== null; $levels++) {
            $value = $value['k'] ?? $value[0] ?? null;
        }

        return $levels;
    }

    /** A map of its own type, because an empty PHP array is a list. */
    private static function given(mixed $value): mixed
    {
        if (! $value instanceof stdClass) {
            return $value;
        }
        $pairs = [];
        foreach (get_object_vars($value) as $key => $entry) {
            $pairs[] = [(string) $key, $entry];
        }

        return AvroMapValue::fromPairs($pairs);
    }

    private static function plain(mixed $value): mixed
    {
        if (! $value instanceof AvroMapValue && ! (is_array($value) && ! array_is_list($value))) {
            return $value;
        }
        $map = new stdClass();
        foreach ($value as $key => $entry) {
            $map->{(string) $key} = $entry;
        }

        return $map;
    }

    private static function message(callable $step): ?string
    {
        try {
            $step();
        } catch (ActivityFailed|ChildWorkflowFailed $error) {
            return $error->getMessage();
        }

        return null;
    }

    /** It waits where the case says until the run is cancelled or its time is over, cleans up and ends as the case says. */
    private function end(WorkflowContext $ctx, string $where, string $how, string $by): void
    {
        try {
            match ($where) {
                'root' => $ctx->sleep(600),
                'scope' => $ctx->cancellationScope(static fn (): mixed => $ctx->sleep(600)),
                'own_scope' => $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx): void {
                    $scope->cancel('too slow');
                    $ctx->sleep(600);
                }),
                'child' => $ctx->childWorkflow('matrix.values', [json_encode(['place' => 'ending', 'value' => ['where' => 'scope', 'how' => $how, 'by' => $by]], JSON_THROW_ON_ERROR)],
                    ['cancellation_policy' => 'wait_cancellation_completed']),
            };
        } catch (WorkflowCancelled $error) {
            if ($where === 'child') {
                throw $error;
            }
            $ctx->cancellationShield(static function () use ($ctx, $where, $how): void {
                // In `own_scope`, the run is cancelled meanwhile.
                $ctx->sleep($how === 'too_late' ? 600 : ($where === 'own_scope' ? 6 : 1));
                if ($how === 'gives_up') {
                    $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx): void {
                        $scope->cancel('the refund takes too long');
                        $ctx->sleep(600);
                    });
                }
            });
            if ($where === 'own_scope') {
                try {
                    $ctx->sleep(600);
                } catch (WorkflowCancelled) {
                    // The run's cancellation arrived.
                }
            }
            throw match ($how) {
                'throws' => new RuntimeException('the refund failed'),
                'wraps' => new RuntimeException('the order was withdrawn', previous: $error),
                default => $error,
            };
        }
    }

    private function set(WorkflowContext $ctx, string $place, mixed $value): mixed
    {
        switch ($place) {
            case 'string':
            case 'keyword':
            case 'keywords':
            case 'float':
                [$name, $type] = self::ATTRIBUTES[$place];
                $ctx->upsertSearchAttributes([$name => $value], [$name => $type]);

                return null;
            case 'memo':
                $ctx->upsertMemo(['value' => $value]);

                return null;
            case 'activity':
                return $ctx->activity('matrix.echo', [$value]);
            case 'local':
                return $ctx->localActivity('matrix.echo.local', [$value]);
            case 'side_effect':
                return $ctx->sideEffect(static fn (): mixed => $value);
            case 'child':
                return $ctx->childWorkflow('matrix.values.child', [$value, false]);
            case 'signal':
            case 'fits_map':
            case 'fits_list':
            case 'fits_optional':
            case 'fits_float':
                $name = $place === 'signal' ? 'value' : $place;
                $ctx->waitCondition(static fn (): bool => $ctx->signals($name) !== [], 'value');

                return $ctx->signals($name)[0][0];
            case 'message':
                return $ctx->messageStream('values')->receive(1)[0]->arguments[0];
            case 'update':
            case 'update_error':
                $name = $place === 'update' ? 'value' : 'fail';
                $ctx->waitCondition(static fn (): bool => $ctx->updates($name) !== [], 'value');

                return $ctx->updates($name)[0][0];
            case 'activity_error':
                return self::message(static fn () => $ctx->activity('matrix.fail', [$value], ['retry_policy' => ['max_attempts' => 1]]));
            case 'local_error':
                return self::message(static fn () => $ctx->localActivity('matrix.fail.local', [$value]));
            case 'clock':
                $time = static fn (): string => $ctx->replayNow()->format('Y-m-d\TH:i:s.uP');
                $ctx->activity('matrix.echo', ['first']);
                $before = $time();
                $true = $ctx->waitCondition(static fn (): bool => in_array(['go'], [...$ctx->signals('value'), ...$ctx->updates('value')], true), 'go', $value ?: null);
                $read = [$before, $time(), $true];

                return [$ctx->sideEffect(static fn (): array => $read), $read];
            case 'local_type':
                try {
                    $ctx->localActivity('matrix.fail.typed', [$value]);
                } catch (ActivityFailed $error) {
                    return $error->failureType;
                }

                return null;
            case 'child_error':
                return self::message(static fn () => $ctx->childWorkflow('matrix.values.child', [$value, true]));
            case 'race':
                $children = static fn (array $results, array $options = []): Closure => static fn (): mixed => $ctx->all(array_map(
                    static fn (string $result): Closure => static fn (): mixed => $ctx->childWorkflow('matrix.values.child', [$result, false], $options), $results));
                $condition = static fn (): mixed => $ctx->waitCondition(static fn (): bool => $ctx->signals('value') !== [], 'go');
                $open = match ($value->open) {
                    'timer' => static fn (): mixed => $ctx->sleep(600),
                    'condition' => $condition,
                    'group' => $children(['late', 'late'], ['queue' => 'matrix-nowhere']),
                };

                return $ctx->select([$open, $value->wins === true ? $condition : $children($value->wins)])->result();
            case 'scope_reason':
                try {
                    $ctx->cancellationScope(static function (CancellationScope $scope) use ($ctx, $value): void {
                        $scope->cancel($value);
                        $ctx->sleep(600);
                    });
                } catch (WorkflowCancelled $cancelled) {
                    if (! $cancelled->context instanceof ScopedCancellationContext) {
                        throw $cancelled;
                    }

                    return $cancelled->context->reason;
                }

                return null;
            case 'ending':
                $this->end($ctx, $value->where, $value->how, $value->by);

                return null;
            case 'cancel_reason':
                try {
                    $ctx->waitCondition(static fn (): bool => false, 'never');
                } catch (WorkflowCancelled $cancelled) {
                    $ctx->cancellationShield(static fn (): mixed => $ctx->activity('matrix.echo', ['cleanup']));

                    throw $cancelled;
                }
        }

        return null;
    }
}
