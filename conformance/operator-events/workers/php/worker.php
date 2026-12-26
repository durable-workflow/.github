<?php

declare(strict_types=1);

// The PHP worker of the operator-event check: ordinary workflows, written as in the guides, with default settings.

use DurableWorkflow\Attribute\Activity;
use DurableWorkflow\Attribute\Signal;
use DurableWorkflow\Attribute\Update;
use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Client;
use DurableWorkflow\Exception\ActivityFailure;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker;
use DurableWorkflow\Worker\ActivityContext;
use DurableWorkflow\Worker\ParentClosePolicy;
use DurableWorkflow\Worker\QueryContext;
use DurableWorkflow\Worker\Saga;
use DurableWorkflow\Worker\WorkflowContext;

require_once __DIR__.'/vendor/autoload.php';

/** @param array{id: string, step: string, seconds: float|int} $step */
function note(array $step, string $phase): void
{
    file_put_contents((string) getenv('STEPS_FILE'), json_encode(
        ['t' => microtime(true), 'worker' => getenv('WORKER_NAME'), 'id' => $step['id'], 'step' => $step['step'], 'phase' => $phase],
    )."\n", FILE_APPEND);
}

final class Steps
{
    #[Activity('shop.step')]
    public function step(ActivityContext $context, array $step): string
    {
        note($step, 'start');
        // A signal ends usleep() early, and the work has to take its time.
        $end = microtime(true) + $step['seconds'];
        while (($left = $end - microtime(true)) > 0) {
            usleep((int) ($left * 1_000_000));
        }
        note($step, 'end');

        return $step['step'];
    }

    #[Activity('shop.check')]
    public function check(ActivityContext $context, array $step): string
    {
        return $this->step($context, $step);
    }

    /** Stops when the run is cancelled. */
    #[Activity('shop.quote')]
    public function quote(ActivityContext $context, array $step): string
    {
        note($step, 'start');
        $end = microtime(true) + $step['seconds'];
        while (microtime(true) < $end) {
            usleep(500_000);
            $context->heartbeat();
        }
        note($step, 'end');

        return $step['step'];
    }

    #[Activity('shop.charge')]
    public function charge(ActivityContext $context, array $step): string
    {
        $this->step($context, $step);

        throw ActivityFailure::nonRetryable('shop.card_refused', 'The card is refused.');
    }
}

/** @return list<array{id: string, step: string, seconds: float|int}> */
function work(array $plan, string $name, int $number): array
{
    return [['id' => $plan['id'], 'step' => $name, 'seconds' => $plan['seconds'][$number]]];
}

final class Order
{
    #[Workflow('shop.order')]
    public function run(WorkflowContext $context, array $plan): string
    {
        $context->activity('shop.step', work($plan, 'reserve', 0));
        $context->sleep($plan['timer']);
        $context->localActivity('shop.check', work($plan, 'check', 1));
        $context->activity('shop.step', work($plan, 'ship', 2));

        return 'shipped';
    }
}

final class Approval
{
    #[Workflow('shop.approval')]
    public function run(WorkflowContext $context, array $plan): string
    {
        $context->activity('shop.step', work($plan, 'reserve', 0));
        $context->waitCondition(static fn (): bool => $context->signals('approve') !== [], key: 'approved');
        [$approval] = $context->signals('approve')[0];
        $context->activity('shop.step', work($plan, 'ship', 1));

        return $approval['by'].' '.count($context->updates('add-note'));
    }

    #[Signal('approve')]
    public function approve(array $approval): void
    {
        // Declares the signal. It is never called.
    }

    #[Update('add-note')]
    public function addNote(QueryContext $context, array $note): string
    {
        return $note['text'];
    }
}

final class Parcel
{
    #[Workflow('shop.parcel')]
    public function run(WorkflowContext $context, array $plan): string
    {
        $context->activity('shop.step', work($plan, 'pack', 0));
        $context->sleep($plan['timer']);
        $context->activity('shop.step', work($plan, 'ship', 1));

        return 'parcel';
    }
}

final class Fulfil
{
    #[Workflow('shop.fulfil')]
    public function run(WorkflowContext $context, array $plan): string
    {
        $parcel = static fn (int $number): Closure => static fn () => $context->childWorkflow(
            'shop.parcel',
            [['id' => "{$plan['id']}-{$number}"] + $plan],
            ['workflow_id' => "{$plan['id']}-{$number}", 'queue' => $plan['queue'], 'parent_close_policy' => ParentClosePolicy::Terminate],
        );

        return implode(' ', $context->all([$parcel(1), $parcel(2)]));
    }
}

final class Trip
{
    #[Workflow('shop.trip')]
    public function run(WorkflowContext $context, array $plan): string
    {
        return $context->saga()->run(static function (Saga $saga) use ($context, $plan): string {
            $context->activity('shop.step', work($plan, 'flight', 0));
            $saga->addCompensation('shop.step', work($plan, 'refund-flight', 1));
            $context->activity('shop.step', work($plan, 'hotel', 2));
            $saga->addCompensation('shop.step', work($plan, 'refund-hotel', 3));
            $context->activity('shop.charge', work($plan, 'charge', 4));

            return 'booked';
        });
    }
}

final class Cancelled
{
    #[Workflow('shop.cancelled')]
    public function run(WorkflowContext $context, array $plan): string
    {
        try {
            return $context->cancellationScope(static fn (): string => $context->activity('shop.step', work($plan, 'ship', 0)));
        } catch (WorkflowCancelled $request) {
            $context->cancellationShield(static fn () => $context->activity('shop.step', work($plan, 'refund', 1)));

            throw $request;
        }
    }
}

final class Quoted
{
    #[Workflow('shop.quoted')]
    public function run(WorkflowContext $context, array $plan): string
    {
        try {
            $context->localActivity('shop.quote', work($plan, 'quote', 0));

            return $context->activity('shop.step', work($plan, 'ship', 2));
        } catch (WorkflowCancelled $request) {
            $context->cancellationShield(static fn () => $context->activity('shop.step', work($plan, 'refund', 1)));

            throw $request;
        }
    }
}

/** Refunds with a long local activity. */
final class Tidied
{
    #[Workflow('shop.tidied')]
    public function run(WorkflowContext $context, array $plan): string
    {
        try {
            return $context->activity('shop.step', work($plan, 'ship', 0));
        } catch (WorkflowCancelled $request) {
            $context->cancellationShield(static fn () => $context->localActivity('shop.check', work($plan, 'refund', 1)));

            throw $request;
        }
    }
}

final class Change
{
    #[Workflow('shop.change')]
    public function run(WorkflowContext $context, array $plan): string
    {
        $result = 'kept';
        try {
            $context->cancellationScope(static fn (): string => $context->activity('shop.step', work($plan, 'old', 0)));
        } catch (WorkflowCancelled) {
            $context->cancellationShield(static fn () => $context->activity('shop.step', work($plan, 'refund', 1)));
            $result = 'changed';
        }
        $context->activity('shop.step', work($plan, 'ship', 2));

        return $result;
    }

    #[Update('change')]
    public function changeOrder(QueryContext $context, array $change): string
    {
        $scope = $context->cancellationScopeId(); // the scope that the workflow is waiting in
        if ($scope === null) {
            return 'too late';
        }
        $context->requestScopeCancellation($scope, 'the order has changed');

        return 'asked';
    }
}

/** Takes items until the customer closes the cart. After every third item it continues as new. */
final class Cart
{
    #[Workflow('shop.cart')]
    public function run(WorkflowContext $context, array $plan): string
    {
        try {
            $packed = $plan['packed'];
            if (! $plan['open']) {
                $context->activity('shop.step', work($plan, 'open', 0));
            }
            $items = static fn (): array => array_map(
                static fn (array $arguments): int => $arguments[0]['number'],
                [...$context->signals('item'), ...$context->updates('add')],
            );
            $closed = static fn (): bool => $context->signals('close') !== [];
            $done = [];
            while (true) {
                $context->waitCondition(static fn (): bool => $closed() || array_diff($items(), $done) !== [], key: 'item-'.count($done));
                $left = array_values(array_diff($items(), $done));
                if ($left === []) {
                    return implode(',', $packed);
                }
                $context->activity('shop.step', work($plan, "pack-{$left[0]}", 1));
                $packed[] = $done[] = $left[0];
                if (count($done) >= 3 && array_diff($items(), $done) === [] && ! $closed()) {
                    $context->continueAsNew([['open' => true, 'packed' => $packed] + $plan]);
                }
            }
        } catch (WorkflowCancelled $request) {
            $context->cancellationShield(static fn () => $context->activity('shop.step', work($plan, 'refund', 2)));

            throw $request;
        }
    }

    #[Signal('item')]
    public function item(array $item): void
    {
        // Declares the signal. It is never called.
    }

    #[Signal('close')]
    public function close(array $close): void
    {
        // Declares the signal. It is never called.
    }

    #[Update('add')]
    public function add(QueryContext $context, array $item): int
    {
        return $item['number'];
    }
}

$client = new Client((string) getenv('DURABLE_WORKFLOW_SERVER_URL'), token: (string) getenv('DURABLE_WORKFLOW_AUTH_TOKEN'));

Worker::create($client, (string) getenv('TASK_QUEUE'))
    ->register(Steps::class, Order::class, Approval::class, Parcel::class, Fulfil::class, Trip::class, Cancelled::class, Change::class, Quoted::class, Tidied::class, Cart::class)
    ->run();
