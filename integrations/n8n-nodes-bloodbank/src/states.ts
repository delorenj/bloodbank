/** Plane state names, learned from the deliveries themselves.
 *
 * A Plane webhook names the state a ticket landed in (`data.state` carries its
 * id, name and group) but gives the state it left as a bare id. Every ticket
 * that leaves a state was delivered in it first, so the name of an old state is
 * a fact this ingress has already seen: no API read, no credential, no guess.
 * An id nobody has named yet stays unknown and its name is published as null.
 */
export interface PlaneState {
  name: string;
  group?: string;
}

export type StateLookup = (id: string) => PlaneState | undefined;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const known = new Map<string, PlaneState>();

export const isStateId = (value: string): boolean => UUID.test(value);

export const knownState: StateLookup = (id) => known.get(id.toLowerCase());

export function clearKnownStates(): void {
  known.clear();
}

/** Remember one state object as Plane sent it. Anything without an id and a name is ignored. */
export function learnState(value: unknown): void {
  if (value === null || typeof value !== 'object') return;
  const { id, name, group } = value as Record<string, unknown>;
  if (typeof id !== 'string' || !isStateId(id) || typeof name !== 'string' || !name.trim()) return;
  known.set(id.toLowerCase(), {
    name: name.trim(),
    ...(typeof group === 'string' && group.trim() ? { group: group.trim() } : {}),
  });
}

/** Share the names with a store that outlives this process (n8n's workflow static data).
 *
 * What the store knows and this process does not is read in; what this process
 * knows and the store does not is written out. Nothing is written when they
 * agree, so a delivery that teaches nothing new costs no database write.
 */
export function syncKnownStates(store: Record<string, unknown>): void {
  const saved = (store.planeStates ?? {}) as Record<string, PlaneState>;
  for (const [id, state] of Object.entries(saved)) if (!known.has(id)) learnState({ id, ...state });
  const changed = [...known].some(([id, state]) => saved[id]?.name !== state.name || saved[id]?.group !== state.group);
  if (changed) store.planeStates = { ...saved, ...Object.fromEntries(known) };
}
