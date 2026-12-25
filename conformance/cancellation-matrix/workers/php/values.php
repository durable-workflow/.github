<?php

declare(strict_types=1);

use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Codec\AvroMapValue;
use DurableWorkflow\Exception\ActivityFailed;
use DurableWorkflow\Exception\ChildWorkflowFailed;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\CancellationScope;
use DurableWorkflow\Worker\QueryContext;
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
        $seen = $this->set($ctx, $case->place, self::given($case->value));
        $ctx->sleep(1);
        $ctx->waitCondition(static fn (): bool => $ctx->signals('done') !== [], 'done');
        if ($case->place === 'workflow_error') {
            throw new RuntimeException($case->value);
        }

        return json_encode(['value' => self::plain($seen)], JSON_THROW_ON_ERROR | JSON_PRESERVE_ZERO_FRACTION);
    }

    #[Signal('done')]
    public function done(mixed $value): void
    {
    }

    #[Signal('value')]
    public function arrive(mixed $value): void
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
                $ctx->waitCondition(static fn (): bool => $ctx->signals('value') !== [], 'value');

                return $ctx->signals('value')[0][0];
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
            case 'child_error':
                return self::message(static fn () => $ctx->childWorkflow('matrix.values.child', [$value, true]));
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
