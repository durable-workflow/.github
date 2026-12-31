// The workflow of ../../unwritable-v1.json: a value that no payload can hold.

type Sdk = typeof import('@durable-workflow/sdk');

/** What the case asks for, or a value that fits once the code is corrected. */
function value(): unknown {
  switch (process.env['FAULT']) {
    case 'foreign':
      return () => null;
    case 'nan':
      return NaN;
    case 'huge':
      return 'x'.repeat(3_000_000);
    case 'seventeen':
    case 'thirty':
    case 'deep':
      return Array.from({ length: { seventeen: 16, thirty: 29, deep: 1_100 }[process.env['FAULT']] }).reduce((inner) => [inner], null);
    case 'wide':
      return new Array(1_100_000).fill(null);
  }
  return 'fine';
}

export function unwritable({ ApplicationFailure, defineActivity, defineServiceOperation, defineSignal, defineWorkflow, implementActivity }: Sdk) {
  const step = defineActivity<[label: unknown], string>('matrix.step');
  const give = defineActivity<[], unknown>('matrix.value');
  const beats = defineActivity<[place: string, catches: boolean], string>('matrix.beats');
  const note = defineSignal<[label: unknown]>('note');
  const nothing = defineServiceOperation('nowhere', 'nothing', 'none');

  const workflow = defineWorkflow('matrix.unwritable', async (ctx, { place, catches, local }: { place: string; catches: boolean; local: boolean }): Promise<unknown> => {
    await ctx.sleep(1);
    if (place === 'result') return value();
    if (place === 'heartbeat') await ctx.activity(beats, place, catches);
    if (place === 'local_heartbeat') await ctx.localActivity(beats, place, catches);
    try {
      if (place === 'failure') await ctx.activity(beats, place, true);
      if (place === 'local_failure') await ctx.localActivity(beats, place, true);
      if (place === 'argument') await ctx.activity(step, value());
      if (place === 'side_effect') await ctx.sideEffect(value);
      if (place === 'child') await ctx.child('matrix.child', { args: [value()] });
      if (place === 'stream') ctx.appendWorkflowStream('output', [{ payload: value() }]);
      if (place === 'memo') await ctx.upsertMemo({ note: value() } as never);
      if (place === 'activity') await ctx.activity(give);
      if (place === 'signal') await ctx.signalExternalWorkflow('nobody', note, value());
      if (place === 'service') await ctx.serviceOperation(nothing, { args: [value()] });
    } catch (error) {
      console.log('caught', String(error).slice(0, 200));
      // Once the code is corrected, the signal and the service still have no receiver.
      if (!catches && (process.env['FAULT'] || !['signal', 'service'].includes(place))) throw error;
    }
    if (local) await ctx.localActivity(beats, 'after', false);
    await ctx.activity(step, 'after');
    return 'done';
  });
  const beat = implementActivity(beats, async (context, place, catches) => {
    if (place === 'after') {
      console.log('the local activity ran');
      return 'beat';
    }
    if (place.endsWith('failure')) throw ApplicationFailure.nonRetryable('it broke', 'matrix.broken', { at: value() });
    const good = { at: Array.from({ length: 15 }).reduce((inner) => [inner], 'good') };
    if (place === 'heartbeat' && JSON.stringify(context.lastHeartbeatCheckpoint()?.details()) === JSON.stringify(good)) return 'beat';
    await context.heartbeat({ details: good as never });
    try {
      await context.heartbeat({ details: { at: value() } as never });
    } catch (error) {
      console.log('the activity caught', String(error).slice(0, 200));
      if (!catches) throw error;
      if (place === 'local_heartbeat') return 'beat';
    }
    throw new Error('the next attempt reads the good details');
  });
  return { workflow, activities: [beat, implementActivity(give, async () => value())] };
}
