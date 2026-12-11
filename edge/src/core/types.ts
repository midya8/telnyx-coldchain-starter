// Shared types for the ingest function and the Device actor.
// Kept free of runtime imports so every module in core/ is unit-testable in plain Node.

export const RATS = ["LTE", "LTE-M", "NB-IoT", "GSM", "WCDMA", "NR", "unknown"] as const;
export type Rat = (typeof RATS)[number];

/** One validated reading, exactly as defined in schema/telemetry.v1.schema.json. */
export interface Reading {
  seq: number;
  ts: number;
  /** Absent when the device has no temperature probe (the iPhone build); null when the read failed. */
  temp_c?: number | null;
  rsrp_dbm: number | null;
  rsrq_db?: number | null;
  sinr_db?: number | null;
  rssi_dbm?: number | null;
  rat?: Rat | null;
  cell_id?: string | null;
  /** GPS fix at capture (WGS84 degrees), only when fresh. lat and lon always come together. */
  lat?: number;
  lon?: number;
  /** Horizontal accuracy of the fix, metres. */
  pos_acc_m?: number;
  /** Peak acceleration (gravity removed) since the previous reading, g. */
  accel_peak_g?: number;
}

/** The batch envelope, with readings still unvalidated (each is checked on its own). */
export interface Envelope {
  v: 1;
  device_id: string;
  seq_epoch: number;
  sent_at: number;
  boot_id?: string;
  fw?: string;
  queue_depth?: number;
  cmd_acks?: string[];
  readings: unknown[];
}

export interface RejectedReading {
  /** null when the reading was too broken to carry a usable seq. */
  seq: number | null;
  index: number;
  error: string;
}

export type ReadingStatus = "accepted" | "late" | "duplicate" | "stale" | "rejected";

export interface AlertConfig {
  /** Alert when temperature stays above this many degrees C. */
  temp_high_c: number;
  /** Alert when temperature stays below this many degrees C. */
  temp_low_c: number;
  /** Consecutive out-of-range readings needed to raise an alert. */
  consecutive: number;
  /** Consecutive in-range readings needed to clear it. */
  clear_consecutive: number;
  /** Readings within this margin inside a threshold do not count toward clearing. */
  hysteresis_c: number;
  /** Consecutive failed sensor reads (temp_c = null) before a sensor_fault alert. */
  sensor_fault_after: number;
  /** A device with no accepted POST for this long is marked offline. */
  offline_after_s: number;
  /** A reading whose accel_peak_g reaches this many g is recorded as a shock event. */
  shock_g: number;
}

export type AlertStateName = "ok" | "too_warm" | "too_cold" | "sensor_fault";

export interface Command {
  id: string;
  type: "set_interval";
  interval_s: number;
  created_at: number;
  expires_at: number;
}

/** What the ingest function hands to Device.ingest() after auth and validation. */
export interface IngestBatch {
  device_id: string;
  kid: string;
  seq_epoch: number;
  sent_at: number;
  received_at: number;
  boot_id?: string;
  fw?: string;
  queue_depth?: number;
  cmd_acks?: string[];
  sim_card_id?: string;
  readings: Reading[];
  rejected: RejectedReading[];
  config: AlertConfig;
}

export interface ReadingResult {
  seq: number | null;
  status: ReadingStatus;
  error?: string;
}

export interface Transition {
  at: number;
  kind: "alert" | "connectivity" | "seq_epoch" | "boot" | "event";
  from: string;
  to: string;
  detail?: string;
}

export interface IngestOutcome {
  results: ReadingResult[];
  counts: Record<ReadingStatus, number>;
  alert: AlertStateName;
  transitions: Transition[];
  commands: Command[];
  /** Server receive time minus device sent_at: device clock skew plus one-way network delay. */
  skew_ms: number;
}

export interface DeviceRecord {
  device_id: string;
  sim_card_id?: string;
  label?: string;
  /** Accepted key ids, newest first. Format "<master version>.<generation>". */
  kids: string[];
  revoked?: boolean;
  created_at: number;
  updated_at: number;
}

export type SimStatusValue =
  | "registering"
  | "enabling"
  | "enabled"
  | "disabling"
  | "disabled"
  | "data_limit_exceeded"
  | "setting_standby"
  | "standby"
  | "unknown";

/** The slice of a Telnyx SIM card (plus its latest connectivity session) the diagnosis needs. */
export interface SimSnapshot {
  sim_card_id: string;
  status: SimStatusValue;
  status_reason?: string;
  live_data_session?: "connected" | "disconnected" | "unknown";
  consumed_bytes?: number;
  limit_bytes?: number;
  current_imei?: string;
  last_session?: {
    rat?: string;
    cell_id?: string;
    last_seen?: string;
    start_time?: string;
    stop_time?: string;
  };
  fetched_at: number;
  source: "telnyx" | "mock";
}
