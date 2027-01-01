<?php

// The PHP worker for the worker resilience check. See ../../README.md for what
// each driver has to do.

declare(strict_types=1);

use DurableWorkflow\Client;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\WorkflowContext;

require_once __DIR__.'/vendor/autoload.php';

$log = static fn (string $line) => fwrite(STDOUT, $line."\n");

$client = new Client(getenv('SERVER_URL'), token: getenv('TOKEN'));

// Prints the sequence of each event that the client reads.
if (getenv('ROLE') === 'history') {
    $events = iterator_to_array($client->iterateWorkflowHistory(getenv('WORKFLOW_ID'), getenv('RUN_ID')), false);
    $log('history '.json_encode(array_column($events, 'sequence')));
    exit;
}

$worker = new Worker(
    $client,
    getenv('TASK_QUEUE'),
    workerId: getenv('WORKER_ID'),
    diagnosticListener: static fn (string $event, array $fields) => $log($event.' '.json_encode($fields)),
    refusedTokenTimeout: (float) (getenv('REFUSED_LIMIT_SECONDS') ?: 300),
    shutdownTimeoutSeconds: getenv('SHUTDOWN_SECONDS') ? (float) getenv('SHUTDOWN_SECONDS') : null,
);

$role = getenv('ROLE');
if ($role !== 'activity') {
    $worker->registerWorkflow('resilience.run', static function (WorkflowContext $context, array $plan): string {
        $work = static fn () => $context->activity('resilience.work', [$plan]);
        switch ($plan['mode']) {
            case 'activity':
                return $context->activity('resilience.work', [$plan], array_filter([
                    'queue' => getenv('ACTIVITY_QUEUE'),
                    'start_to_close_timeout' => $plan['start_to_close'],
                    'heartbeat_timeout' => $plan['heartbeat_timeout'],
                ]));
            case 'local':
                return $context->localActivity('resilience.work', [$plan]);
            case 'cleanup':
                try {
                    $context->sleep(3600);
                } catch (WorkflowCancelled $cancelled) {
                    $context->cancellationShield(static fn () => $context->activity(
                        'resilience.work', [$plan], array_filter(['queue' => getenv('ACTIVITY_QUEUE')])));
                    throw $cancelled;
                }

                return 'done';
            case 'signal-wait':
                $work();
                $context->waitCondition(static fn (): bool => $context->signals('go') !== [], 'go');

                return $work();
            case 'signal-race':
            case 'signal-race-first':
            case 'signal-race-twice':
                if ($plan['mode'] !== 'signal-race-first') {
                    $work();
                }
                for ($races = $plan['mode'] === 'signal-race-twice' ? 2 : 1; $races > 0; $races--) {
                    $context->select([
                        'late' => $context->deferTimer(60),
                        'halted' => $context->deferCondition(static fn (): bool => $context->signals('halt') !== [], 'halted'),
                    ]);
                }

                return $work();
            case 'signal-false-in-race':
                $context->select([
                    'late' => $context->deferTimer($plan['seconds']),
                    'halted' => $context->deferCondition(
                        static fn (): bool => $context->signals('halt') !== [], 'halted', $plan['start_to_close'] ?: null),
                ]);

                return 'done';
            case 'update-condition-in-race':
                $context->select([
                    'late' => $context->deferTimer(60),
                    'added' => $context->deferCondition(static fn (): bool => $context->updates('add') !== [], 'added'),
                ]);

                return 'done';
            case 'signal-count':
                $context->select([
                    'start' => $context->deferTimer(1),
                    'never' => $context->deferCondition(static fn (): bool => false, 'never'),
                ]);
                for ($steps = 10; $steps > 0; $steps--) {
                    $work();
                }
                $context->waitCondition(static fn (): bool => count($context->signals('go')) >= $plan['signals'], 'all');

                return 'done';
            case 'failure-before-step':
                $charge = $context->deferActivity('resilience.work', [$plan]);
                $context->activity('resilience.reserve', [$plan]);
                $context->all([$charge]);

                return 'done';
            case 'changed-side-effect':
                $items = $context->sideEffect(static fn (): array => ['book']);
                $items[] = 'pen';
                $context->sleep(5);

                return $items === ['book', 'pen'] ? 'done' : throw new RuntimeException('the list holds '.implode(', ', $items));
            case 'changed-argument':
                $items = ['book'];
                $echoed = $context->deferActivity('resilience.echo', [$items]);
                $items[] = 'pen';
                [$answer] = $context->all([$echoed]);
                $context->sleep(5);

                return $answer === ['book'] ? 'done' : throw new RuntimeException('the activity got '.implode(', ', $answer));
            default:
                return 'done';
        }
    });
    $signal = static fn (array $input): mixed => null;
    $worker->declareSignal('resilience.run', 'go', $signal);
    $worker->declareSignal('resilience.run', 'halt', $signal);
    $worker->registerQuery('resilience.run', 'state', static fn (QueryContext $context): string => 'done');
    $worker->registerUpdate('resilience.run', 'add', static fn (QueryContext $context, array $input): int => 1);

    // Counts its signals. Once all are there, it starts a timer that shows in history how many it has seen.
    $worker->registerWorkflow('resilience.count', static function (WorkflowContext $context, array $plan): string {
        $context->waitCondition(static fn (): bool => count($context->signals('go')) >= $plan['signals'], 'all');
        $context->sleep(1000 + count($context->signals('go')));

        return 'done';
    });
    $worker->declareSignal('resilience.count', 'go', $signal);
    $received = static fn (QueryContext $context): int => count(array_filter($context->events('SignalReceived'), static fn (array $event): bool =>
        $event['payload']['signal_name'] === 'go'));
    $worker->registerQuery('resilience.count', 'received', $received);
    $worker->registerUpdate('resilience.count', 'check', static fn (QueryContext $context, array $sent): int => $received($context));
    $worker->registerUpdateValidator('resilience.count', 'check', static function (QueryContext $context, array $sent) use ($received): void {
        if ($received($context) !== $sent['received']) {
            throw new DomainException('the validator sees '.$received($context).' signals');
        }
    });
}
if ($role !== 'workflow') {
    $worker->registerActivity('resilience.work', static function (ActivityContext $context, array $plan) use ($log): string {
        $log('activity starts');
        if ($plan['heartbeat']) {
            $context->heartbeat(['message' => 'working']);
        }
        for ($end = microtime(true) + $plan['seconds']; ($left = $end - microtime(true)) > 0;) {
            usleep((int) min(1e6 * $left, 1e6));
        }
        $log('activity ends');

        return 'done';
    });
    $worker->registerActivity('resilience.reserve', static fn (ActivityContext $context, array $plan): string =>
        throw ActivityFailure::nonRetryable('SoldOut', 'sold out'));
    $worker->registerActivity('resilience.echo', static fn (ActivityContext $context, array $items): array => $items);
}

$worker->run(...array_map(intval(...), array_filter([getenv('POLL_SECONDS')])));
