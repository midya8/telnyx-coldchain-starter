// Per-container caches for the function. Kept out of index.ts so tests can reset them
// without the entry module exporting anything besides the handler and the actor class.

export const containerCache: { rt?: unknown; masterKeys?: Record<string, string> } = {};

export function resetContainerCache(): void {
  containerCache.rt = undefined;
  containerCache.masterKeys = undefined;
}
