// Structured logging: one JSON object per line on stdout, so `telnyx-edge logs ... --json`
// and any OTLP log export can filter by field (event, device_id, status) instead of by regex.

export type Level = "debug" | "info" | "warn" | "error";
const ORDER: Record<Level, number> = { debug: 10, info: 20, warn: 30, error: 40 };

export interface Logger {
  (level: Level, event: string, fields?: Record<string, unknown>): void;
}

export function makeLogger(minLevel: string | undefined, component: string): Logger {
  const min = ORDER[(minLevel as Level) ?? "info"] ?? ORDER.info;
  return (level, event, fields = {}) => {
    if (ORDER[level] < min) return;
    const line = JSON.stringify({ t: new Date().toISOString(), level, component, event, ...fields });
    if (level === "error") console.error(line);
    else console.log(line);
  };
}
