// The workflow of ../../unwritable-v1.json: a value that no payload can hold.

type Sdk = typeof import('@durable-workflow/sdk');

/** What the case asks for, or a value that fits once the code is corrected. */
function value(): unknown {
  switch (process.env['FAULT']) {
    case 'foreign':
      return () => null;
    case 'deep':
      return Array.from({ length: 1_100 }).reduce((inner) => [inner], null);
    case 'wide':
      return new Array(1_100_000).fill(null);
  }
  return 'fine';
}

export function unwritable({ defineActivity, defineServiceOperation, defineSignal, defineWorkflow, implementActivity }: Sdk) {
  const step = defineActivity<[label: unknown], string>('matrix.step');
  const give = defineActivity<[], unknown>('matrix.value');
  const note = defineSignal<[label: unknown]>('note');
  const nothing = defineServiceOperation('nowhere', 'nothing', 'none');

  const workflow = defineWorkflow('matrix.unwritable', async (ctx, { place, catches }: { place: string; catches: boolean }): Promise<unknown> => {
    await ctx.sleep(1);
    if (place === 'result') return value();
    try {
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
    await ctx.activity(step, 'after');
    return 'done';
  });
  return { workflow, activity: implementActivity(give, async () => value()) };
}
