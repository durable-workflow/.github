// What an update's handler sees of the updates and signals before it (updates/README.md).

import { ApplicationFailure, defineQuery, defineSignal, defineUpdate, defineWorkflow } from '@durable-workflow/sdk';

type View = { looks: string[]; notes: number };
type Look = { id: string; expects?: View };

const note = defineSignal<[]>('views-note');
const finish = defineSignal<[]>('views-finish');
const look = defineUpdate<[Look], View>('look');
const checkedLook = defineUpdate<[Look], View>('checked-look');
const view = defineQuery<[], View>('view');

export const updateViewsWorkflow = defineWorkflow(
  'polyglot.typescript.update-views',
  async (ctx, _request: string) => {
    let finished = false;
    let notes = 0;
    const looks: string[] = [];
    const seen = (): View => ({ looks: [...looks], notes });
    const answer = (update: Look): View => {
      const before = seen();
      looks.push(update.id);
      return before;
    };

    ctx.setSignalHandler(note, () => {
      notes += 1;
    });
    ctx.setSignalHandler(finish, () => {
      finished = true;
    });
    ctx.setQueryHandler(view, seen);
    ctx.setUpdateHandler(look, answer);
    ctx.setUpdateHandler(checkedLook, answer, {
      validator: (update) => {
        const now = seen();
        if (update.expects?.notes !== now.notes || update.expects.looks.join() !== now.looks.join()) {
          throw new ApplicationFailure(`The validator sees ${JSON.stringify(now)}.`);
        }
      },
    });

    await ctx.condition('views-finish', () => finished);
    return looks.length;
  },
  { signals: [note, finish], queries: [view], updates: [look, checkedLook], updateValidators: [checkedLook] },
);
