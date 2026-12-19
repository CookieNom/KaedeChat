<script lang="ts" module>
  import type { TrackerAttachment, TrackerComment } from '$lib/task-tracker/types';

  export interface TaskSnapshot {
    priority: string;
    assignee: string | null;
    due_at: string | null;
    completed_at: string | null;
    position: number;
    fields: {
      id: string;
      name: string;
      type: string;
      value: string | number | boolean | (string | TrackerAttachment | TrackerComment)[] | null;
    }[];
  }
</script>

<script lang="ts">
  let { snapshot, taskKey, lane }: { snapshot: TaskSnapshot; taskKey: string; lane: string } =
    $props();
</script>

<details>
  <summary>Fields when reported · {taskKey}</summary>
  <dl>
    <dt>Lane</dt>
    <dd>{lane} · Position {snapshot.position + 1}</dd>
    <dt>Priority</dt>
    <dd>{snapshot.priority}</dd>
    <dt>Assignee</dt>
    <dd>{snapshot.assignee ?? 'Unassigned'}</dd>
    <dt>Due</dt>
    <dd>{snapshot.due_at ? new Date(snapshot.due_at).toLocaleString() : 'No due date'}</dd>
    <dt>Completed</dt>
    <dd>{snapshot.completed_at ? new Date(snapshot.completed_at).toLocaleString() : 'No'}</dd>
    {#each snapshot.fields as field (field.id)}
      {#if field.type !== 'comments' || !field.value}
        <dt>{field.name}</dt>
        <dd>
          {#if Array.isArray(field.value)}
            {#each field.value as item, i (i)}
              {#if typeof item === 'string'}
                <div>{item}</div>
              {:else if 'name' in item}
                <div>#{i + 1} · {item.name} ({item.id ?? 'external link'})</div>
              {/if}
            {/each}
          {:else if typeof field.value === 'boolean'}
            {field.value ? 'Yes' : 'No'}
          {:else}
            {field.value ?? 'Empty'}
          {/if}
        </dd>
      {/if}
    {/each}
  </dl>
</details>

<style>
  details {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  summary {
    cursor: pointer;
    font-weight: 600;
    padding: 0.65rem 0;
  }
  dl {
    display: grid;
    grid-template-columns: minmax(0, 2fr) minmax(0, 3fr);
    gap: 0.65rem 1rem;
    margin: 0;
    padding: 0.85rem;
    border-radius: 8px;
    background: var(--surface-subtle);
  }
  dt {
    font-weight: 600;
  }
  dd {
    margin: 0;
    white-space: pre-wrap;
  }
</style>
