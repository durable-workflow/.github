<?php

// The PHP worker for the worker resilience check. See ../../README.md for what
// each driver has to do.

declare(strict_types=1);

use DurableWorkflow\Client;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\WorkflowContext;

require_once __DIR__.'/vendor/autoload.php';

$log = static fn (string $line) => fwrite(STDOUT, $line."\n");

$worker = new Worker(
    new Client(getenv('SERVER_URL'), token: getenv('TOKEN')),
    getenv('TASK_QUEUE'),
    workerId: getenv('WORKER_ID'),
    diagnosticListener: static fn (string $event, array $fields) => $log($event.' '.json_encode($fields)),
    enableCooperativeCancellation: true,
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
            default:
                return 'done';
        }
    });
    $signal = static fn (array $input): mixed => null;
    $worker->declareSignal('resilience.run', 'go', $signal);
    $worker->declareSignal('resilience.run', 'halt', $signal);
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
}

$worker->run(...array_map(intval(...), array_filter([getenv('POLL_SECONDS')])));
