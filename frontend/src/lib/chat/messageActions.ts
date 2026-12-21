import type { Channel } from './types';
import type { ApplicationCommand, CommandComposerValues } from './application-commands';
import { commandContainerKey } from './application-commands';

export const messageActions = Symbol('message actions');
export interface MessageActions {
  channels?: Channel[];
  openChannel?: (channel: Channel) => void;
  commands: ApplicationCommand[];
  start: (command: ApplicationCommand, values: CommandComposerValues) => void;
  pageAvailable?: (destination: string) => boolean;
  navigate?: (destination: string) => void;
  canModerate?: boolean;
}

// Resolve only unique, currently accessible targets. A message cannot supply a
// destination URL, invoke a command, or choose between ambiguous installations.
export function resolveReference(raw: string, actions: MessageActions) {
  if (raw.startsWith('#') && actions.openChannel) {
    const ref = raw.slice(1);
    const matches = actions.channels?.filter(
      (c) =>
        c.name &&
        c.type !== 4 &&
        (ref === c.id ||
          ref === c.id + '@' + c.origin_domain ||
          ref.toLowerCase() === c.name.toLowerCase())
    );
    if (matches?.length === 1)
      return { label: '#' + matches[0].name, run: () => actions.openChannel?.(matches[0]) };
  }
  if (raw.startsWith('/') && raw.includes(':')) {
    const [label, id] = raw.split(':');
    const [name, ...path] = label.slice(1).split(' ');
    const matches = actions.commands.filter(
      (c) => c.type === 'chat_input' && c.id === id && c.name === name
    );
    if (matches.length !== 1) return;
    const values: CommandComposerValues = {};
    let options = matches[0].options;
    for (const [index, part] of path.entries()) {
      const option = options?.find(
        (o) => o.name === part && (o.type === 'subcommand' || o.type === 'subcommand_group')
      );
      if (!option) return;
      values[commandContainerKey(path.slice(0, index))] = part;
      options = option.options;
    }
    return { label, run: () => actions.start(matches[0], values) };
  }
}
