<?php

declare(strict_types=1);

// The workflows of ../../losers-v1.json: one cancels a member of a race that has been decided, and the other is the child in it.

use DurableWorkflow\Attribute\Workflow;
use DurableWorkflow\Exception\WorkflowCancelled;
use DurableWorkflow\Worker\WorkflowContext;

final class MatrixLate
{
    /** @param array{seconds: int, fails: bool} $case */
    #[Workflow('matrix.late')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        if ($case['seconds'] > 0) {
            $ctx->sleep($case['seconds']);
        }
        if ($case['fails']) {
            throw new RuntimeException('late');
        }

        return 'late';
    }
}

final class MatrixLosers
{
    /** @param array<string, mixed> $case */
    #[Workflow('matrix.losers')]
    public function run(WorkflowContext $ctx, array $case): string
    {
        if ($case['by'] === 'failed_group') {
            $child = static fn (int $seconds, bool $fails): mixed => $ctx->deferChildWorkflow('matrix.late', [['seconds' => $seconds, 'fails' => $fails]]);
            $scope = null;
            try {
                $ctx->cancellationScope(static function (mixed $at) use ($ctx, $case, $child, &$scope): void {
                    $scope = $at;
                    try {
                        $ctx->all($case['open'] === 'child' ? [$child(1, true), $child(60, false)] : [
                            $ctx->deferActivity('matrix.refuse', ['member'], ['retry_policy' => ['max_attempts' => 1]]),
                            $ctx->deferActivity('matrix.step', ['idle'], ['queue' => $case['idle']]),
                        ]);
                    } catch (RuntimeException $error) {
                        echo 'failed ', $error->getMessage(), "\n";
                    }
                    if (! $case['leaves']) {
                        $at->cancel('stop');
                        $ctx->sleep(1);
                    }
                });
                $scope->cancel('stop');
            } catch (WorkflowCancelled) {
            }
            $ctx->sleep(4);
            $ctx->activity('matrix.step', ['after']);

            return 'stopped';
        }
        // A child that nobody awaits stops with its scope only with this policy.
        $options = $case['by'] === 'scope' ? ['cancellation_policy' => 'try_cancel'] : [];
        $late = static fn (int $seconds): array => ['matrix.late', [['seconds' => abs($seconds), 'fails' => $seconds < 0]], $options];
        $member = static fn (array $form): mixed => match ($form['kind']) {
            'group' => static fn (): array => $ctx->all(array_map(static fn (int $seconds): Closure => static fn (): mixed => $ctx->childWorkflow(...$late($seconds)), $form['group'])),
            'child' => $ctx->deferChildWorkflow(...$late($form['seconds'])),
            'timer' => $ctx->deferTimer($form['seconds']),
            'condition' => $form['seconds'] > 0
                ? $ctx->deferCondition(static fn (): bool => false, 'never', $form['seconds'])
                : $ctx->deferCondition(static fn (): bool => false, 'never'),
        };
        $race = static fn (): mixed => $ctx->select(array_map($member, $case['members']));
        $said = 'taken';
        if ($case['by'] === 'scope') {
            $scope = null;
            $ended = $ctx->cancellationScope(static function (mixed $at) use ($race, &$scope): mixed {
                $scope = $at;

                return $race();
            });
            $ctx->sleep(4);
            $scope->cancel('stop');
        } else {
            $ended = $race();
            if ($case['by'] === 'run') {
                return json_encode($ended->handles[$case['cancels']]->await());
            }
            $ctx->sleep(4);
            try {
                $ended->handles[$case['cancels']]->cancel();
            } catch (Throwable $error) {
                if ($case['by'] === 'uncaught') {
                    throw $error;
                }
                echo 'refused ', $error->getMessage(), "\n";
                $said = 'refused';
            }
        }
        $ctx->sleep(1);
        $ctx->activity('matrix.step', ['after']);

        return "{$ended->key} $said";
    }
}
