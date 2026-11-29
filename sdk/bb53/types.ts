export type BB53Envelope =
  | AgentAttentionRaised
  | AgentStateTransitioned
  | AudioFileClosed
  | AudioFileRecorded
  | AudioFileSent
  | AudioSessionEnded
  | AudioSessionStarted
  | AudioStatusUpdated
  | AudioTaskCompleted
  | AudioTaskFailed
  | AudioTaskRequested
  | AudioTaskSkipped
  | AudioTaskStart
  | AudioTaskStarted
  | CrankNudgeRefused
  | CrankNudgeSent
  | MemoryBankConsolidated
  | MemoryMentalModelRefreshed
  | MemoryQueryRecalled
  | MemoryRecordDeleted
  | MemoryRecordRetained
  | ProjectArtifactPublished
  | RepoCommitRecorded
  | RepoPushCompleted
  | ReportingMemoryAnalyzed
  | SystemEventDeadLettered
  | SystemServiceFailed
  | SystemServiceOomKilled
  | SystemServiceRestarted;
/**
 * One agent attention alert raised; not permission granted or an ASM state transition.
 */
export type AgentAttentionRaised = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.agent.attention.raised";
  kind: "event";
  domain: "agent";
  subject: "bloodbank.evt.agent.attention.raised";
  datacontenttype: "application/json";
  schemaref: "bloodbank.agent.attention.raised.v1";
  dataschema: "apicurio://holyfields/bloodbank.agent.attention.raised/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    attention_id: string;
    scope: string;
    reason_code: string;
    severity: "info" | "warning" | "error";
  };
  [k: string]: unknown;
};
/**
 * An actual edge returned by the authoritative ASM arbiter, including sweep-proposed stale/gone edges. Never a second fold of hook traffic.
 */
export type AgentStateTransitioned = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.agent.state.transitioned";
  kind: "event";
  domain: "agent";
  subject: "bloodbank.evt.agent.state.transitioned";
  datacontenttype: "application/json";
  schemaref: "bloodbank.agent.state.transitioned.v1";
  dataschema: "apicurio://holyfields/bloodbank.agent.state.transitioned/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    transition_id: string;
    scope: string;
    from_state:
      | "starting"
      | "working"
      | "tool_running"
      | "delegating"
      | "awaiting_human"
      | "failed"
      | "stale"
      | "gone"
      | "idle"
      | "unknown";
    to_state:
      | "starting"
      | "working"
      | "tool_running"
      | "delegating"
      | "awaiting_human"
      | "failed"
      | "stale"
      | "gone"
      | "idle"
      | "unknown";
    signal: string;
    observed_at: string;
  };
  [k: string]: unknown;
};
/**
 * The recording file writer closed the audio file.
 */
export type AudioFileClosed = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.file.closed";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.file.closed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.file.closed.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.file.closed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    file_id: string;
    session_id: string;
    sha256: string;
    media_type: string;
  };
  [k: string]: unknown;
};
/**
 * An audio recording was captured to a file.
 */
export type AudioFileRecorded = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.file.recorded";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.file.recorded";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.file.recorded.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.file.recorded/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    file_id: string;
    session_id: string;
    sha256: string;
    media_type: string;
  };
  [k: string]: unknown;
};
/**
 * An audio file was handed off to a named logical destination; not proof of playback.
 */
export type AudioFileSent = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.file.sent";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.file.sent";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.file.sent.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.file.sent/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    file_id: string;
    session_id: string;
    sha256: string;
    media_type: string;
    destination_alias: string;
  };
  [k: string]: unknown;
};
/**
 * One audio capture session ended.
 */
export type AudioSessionEnded = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.session.ended";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.session.ended";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.session.ended.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.session.ended/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    session_id: string;
    device_alias: string;
  };
  [k: string]: unknown;
};
/**
 * One audio capture session started.
 */
export type AudioSessionStarted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.session.started";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.session.started";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.session.started.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.session.started/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    session_id: string;
    device_alias: string;
  };
  [k: string]: unknown;
};
/**
 * An audio pipeline status snapshot, not an individual task completion.
 */
export type AudioStatusUpdated = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.status.updated";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.status.updated";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.status.updated.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.status.updated/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    pipeline_id: string;
    status: "idle" | "running" | "degraded" | "stopped";
  };
  [k: string]: unknown;
};
/**
 * One audio enrichment task attempt completed; not a transcription or harvest fact.
 */
export type AudioTaskCompleted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.completed";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.task.completed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.completed.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.completed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    attempt: number;
    pass_revision: number;
  };
  [k: string]: unknown;
};
/**
 * One audio enrichment task attempt failed; not a transcription or harvest fact.
 */
export type AudioTaskFailed = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.failed";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.task.failed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.failed.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.failed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    attempt: number;
    pass_revision: number;
    reason_code: string;
  };
  [k: string]: unknown;
};
/**
 * One audio enrichment task attempt requested; not a transcription or harvest fact.
 */
export type AudioTaskRequested = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.requested";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.task.requested";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.requested.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.requested/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    attempt: number;
    pass_revision: number;
  };
  [k: string]: unknown;
};
/**
 * One audio enrichment task attempt skipped; not a transcription or harvest fact.
 */
export type AudioTaskSkipped = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.skipped";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.task.skipped";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.skipped.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.skipped/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    attempt: number;
    pass_revision: number;
    reason_code: string;
  };
  [k: string]: unknown;
};
/**
 * Command to start one audio enrichment task; not a transcription.start command.
 */
export type AudioTaskStart = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.start";
  kind: "command";
  domain: "audio";
  subject: "bloodbank.cmd.audio.task.start";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.start.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.start/versions/1";
  causationid: string | null;
  command_id: string;
  idempotency_key: string;
  delivery: "single_consumer";
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    pass_revision: number;
  };
  [k: string]: unknown;
};
/**
 * One audio enrichment task attempt started; not a transcription or harvest fact.
 */
export type AudioTaskStarted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.audio.task.started";
  kind: "event";
  domain: "audio";
  subject: "bloodbank.evt.audio.task.started";
  datacontenttype: "application/json";
  schemaref: "bloodbank.audio.task.started.v1";
  dataschema: "apicurio://holyfields/bloodbank.audio.task.started/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    item_id: string;
    task_id: string;
    ep_slug: string;
    attempt: number;
    pass_revision: number;
  };
  [k: string]: unknown;
};
/**
 * One session nudge refused; sent means submitted, not answered.
 */
export type CrankNudgeRefused = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.crank.nudge.refused";
  kind: "event";
  domain: "crank";
  subject: "bloodbank.evt.crank.nudge.refused";
  datacontenttype: "application/json";
  schemaref: "bloodbank.crank.nudge.refused.v1";
  dataschema: "apicurio://holyfields/bloodbank.crank.nudge.refused/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    nudge_id: string;
    binding_id: string;
    reason_code: string;
  };
  [k: string]: unknown;
};
/**
 * One session nudge sent; sent means submitted, not answered.
 */
export type CrankNudgeSent = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.crank.nudge.sent";
  kind: "event";
  domain: "crank";
  subject: "bloodbank.evt.crank.nudge.sent";
  datacontenttype: "application/json";
  schemaref: "bloodbank.crank.nudge.sent.v1";
  dataschema: "apicurio://holyfields/bloodbank.crank.nudge.sent/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    nudge_id: string;
    binding_id: string;
  };
  [k: string]: unknown;
};
/**
 * A memory bank consolidation completed; count is records consolidated. No memory content or query text is published.
 */
export type MemoryBankConsolidated = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.memory.bank.consolidated";
  kind: "event";
  domain: "memory";
  subject: "bloodbank.evt.memory.bank.consolidated";
  datacontenttype: "application/json";
  schemaref: "bloodbank.memory.bank.consolidated.v1";
  dataschema: "apicurio://holyfields/bloodbank.memory.bank.consolidated/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    operation_id: string;
    bank_id: string;
    count: number;
  };
  [k: string]: unknown;
};
/**
 * A mental model refresh completed; count is models refreshed. No memory content or query text is published.
 */
export type MemoryMentalModelRefreshed = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.memory.mental_model.refreshed";
  kind: "event";
  domain: "memory";
  subject: "bloodbank.evt.memory.mental_model.refreshed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.memory.mental_model.refreshed.v1";
  dataschema: "apicurio://holyfields/bloodbank.memory.mental_model.refreshed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    operation_id: string;
    bank_id: string;
    count: number;
  };
  [k: string]: unknown;
};
/**
 * A memory recall operation completed; count is returned records, not reads inferred from a report. No memory content or query text is published.
 */
export type MemoryQueryRecalled = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.memory.query.recalled";
  kind: "event";
  domain: "memory";
  subject: "bloodbank.evt.memory.query.recalled";
  datacontenttype: "application/json";
  schemaref: "bloodbank.memory.query.recalled.v1";
  dataschema: "apicurio://holyfields/bloodbank.memory.query.recalled/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    operation_id: string;
    bank_id: string;
    count: number;
  };
  [k: string]: unknown;
};
/**
 * A memory deletion operation completed; count is records deleted. No memory content or query text is published.
 */
export type MemoryRecordDeleted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.memory.record.deleted";
  kind: "event";
  domain: "memory";
  subject: "bloodbank.evt.memory.record.deleted";
  datacontenttype: "application/json";
  schemaref: "bloodbank.memory.record.deleted.v1";
  dataschema: "apicurio://holyfields/bloodbank.memory.record.deleted/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    operation_id: string;
    bank_id: string;
    count: number;
  };
  [k: string]: unknown;
};
/**
 * A memory retention operation completed; count is records retained. No memory content or query text is published.
 */
export type MemoryRecordRetained = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.memory.record.retained";
  kind: "event";
  domain: "memory";
  subject: "bloodbank.evt.memory.record.retained";
  datacontenttype: "application/json";
  schemaref: "bloodbank.memory.record.retained.v1";
  dataschema: "apicurio://holyfields/bloodbank.memory.record.retained/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    operation_id: string;
    bank_id: string;
    count: number;
  };
  [k: string]: unknown;
};
/**
 * One verified artifact publication receipt after storage verification, distinct from project.artifact.created content capture.
 */
export type ProjectArtifactPublished = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.project.artifact.published";
  kind: "event";
  domain: "project";
  subject: "bloodbank.evt.project.artifact.published";
  datacontenttype: "application/json";
  schemaref: "bloodbank.project.artifact.published.v1";
  dataschema: "apicurio://holyfields/bloodbank.project.artifact.published/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    project: {
      slug: string;
    };
    artifact_id: string;
    sha256: string;
    media_type: string;
    publication_id: string;
    destination_alias: string;
    verified: true;
  };
  [k: string]: unknown;
};
/**
 * One locally recorded commit, not proof of push or remote acceptance.
 */
export type RepoCommitRecorded = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.repo.commit.recorded";
  kind: "event";
  domain: "repo";
  subject: "bloodbank.evt.repo.commit.recorded";
  datacontenttype: "application/json";
  schemaref: "bloodbank.repo.commit.recorded.v1";
  dataschema: "apicurio://holyfields/bloodbank.repo.commit.recorded/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    repository: string;
    commit_sha: string;
  };
  [k: string]: unknown;
};
/**
 * One successful push operation acknowledged by the remote; not one event per commit.
 */
export type RepoPushCompleted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.repo.push.completed";
  kind: "event";
  domain: "repo";
  subject: "bloodbank.evt.repo.push.completed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.repo.push.completed.v1";
  dataschema: "apicurio://holyfields/bloodbank.repo.push.completed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    repository: string;
    push_id: string;
    remote_alias: string;
    ref: string;
  };
  [k: string]: unknown;
};
/**
 * A completed memory analysis report, distinct from a memory database operation.
 */
export type ReportingMemoryAnalyzed = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.reporting.memory.analyzed";
  kind: "event";
  domain: "reporting";
  subject: "bloodbank.evt.reporting.memory.analyzed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.reporting.memory.analyzed.v1";
  dataschema: "apicurio://holyfields/bloodbank.reporting.memory.analyzed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    analysis_id: string;
    bank_id: string;
    artifact_id: string;
  };
  [k: string]: unknown;
};
/**
 * One message durably rejected into a dead-letter destination. Does not assert a previously silent archive drop was stored.
 */
export type SystemEventDeadLettered = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.system.event.dead_lettered";
  kind: "event";
  domain: "system";
  subject: "bloodbank.evt.system.event.dead_lettered";
  datacontenttype: "application/json";
  schemaref: "bloodbank.system.event.dead_lettered.v1";
  dataschema: "apicurio://holyfields/bloodbank.system.event.dead_lettered/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    original_event_id: string;
    original_type: string;
    reason_code: string;
    dead_letter_id: string;
    destination_alias: string;
  };
  [k: string]: unknown;
};
/**
 * Distinct source failure observations. Coverage explicitly distinguishes failed executions from terminal failed-state notifications; NRestarts, log lines and envelopes are not counts.
 */
export type SystemServiceFailed = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.system.service.failed";
  kind: "event";
  domain: "system";
  subject: "bloodbank.evt.system.service.failed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.system.service.failed.v1";
  dataschema: "apicurio://holyfields/bloodbank.system.service.failed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    source: {
      host: string;
      boot_id: string;
      manager: "user";
      manager_uid: number | null;
    };
    batch_id: string;
    mode: "initial" | "summary";
    window: {
      start: string;
      end: string;
    };
    count: number;
    /**
     * @minItems 1
     * @maxItems 100
     */
    observations: [
      {
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        result: string | null;
        exit_code: "exited" | "killed" | "dumped" | null;
        exit_status: number | null;
        signal: string | null;
        nrestarts: number | null;
      },
      ...{
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        result: string | null;
        exit_code: "exited" | "killed" | "dumped" | null;
        exit_status: number | null;
        signal: string | null;
        nrestarts: number | null;
      }[]
    ];
    coverage: {
      basis:
        "failed_executions" | "terminal_failed_state_notifications" | "confirmed_kill_actions" | "observed_restarts";
      journal_gap: boolean;
      gap_reason: string | null;
      cursor_before: string | null;
      cursor_after: string;
      late_records: number;
      replay_horizon_seconds: 86400;
      dedup_retention_seconds: 604800;
    };
    /**
     * @maxItems 5
     */
    context: {
      code: "unit_failed" | "restart_observed" | "kernel_kill_confirmed" | "oomd_kill_confirmed";
      summary: string;
      redacted: true;
    }[];
  };
  [k: string]: unknown;
};
/**
 * Confirmed OOM kills: one kernel victim kill OR one oomd cgroup action, not pressure, attempts, duplicate log lines or inferred incident counts.
 */
export type SystemServiceOomKilled = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.system.service.oom_killed";
  kind: "event";
  domain: "system";
  subject: "bloodbank.evt.system.service.oom_killed";
  datacontenttype: "application/json";
  schemaref: "bloodbank.system.service.oom_killed.v1";
  dataschema: "apicurio://holyfields/bloodbank.system.service.oom_killed/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    source: {
      host: string;
      boot_id: string;
      manager: "user";
      manager_uid: number | null;
    };
    batch_id: string;
    mode: "initial" | "summary";
    window: {
      start: string;
      end: string;
    };
    count: number;
    /**
     * @minItems 1
     * @maxItems 100
     */
    observations: [
      {
        [k: string]: unknown;
      } & {
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        killer: "kernel" | "oomd";
        kill_unit: "kernel_victim" | "oomd_cgroup";
        confirmed: true;
        pid: number | null;
        rss_bytes: number | null;
      },
      ...({
        [k: string]: unknown;
      } & {
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        killer: "kernel" | "oomd";
        kill_unit: "kernel_victim" | "oomd_cgroup";
        confirmed: true;
        pid: number | null;
        rss_bytes: number | null;
      })[]
    ];
    coverage: {
      basis:
        "failed_executions" | "terminal_failed_state_notifications" | "confirmed_kill_actions" | "observed_restarts";
      journal_gap: boolean;
      gap_reason: string | null;
      cursor_before: string | null;
      cursor_after: string;
      late_records: number;
      replay_horizon_seconds: 86400;
      dedup_retention_seconds: 604800;
    };
    /**
     * @maxItems 5
     */
    context: {
      code: "unit_failed" | "restart_observed" | "kernel_kill_confirmed" | "oomd_kill_confirmed";
      summary: string;
      redacted: true;
    }[];
  };
  [k: string]: unknown;
};
/**
 * Distinct evidenced service restart completions, never a delta of NRestarts alone.
 */
export type SystemServiceRestarted = GODCloudEventsBaseEnvelopeV1 & {
  type: "bloodbank.system.service.restarted";
  kind: "event";
  domain: "system";
  subject: "bloodbank.evt.system.service.restarted";
  datacontenttype: "application/json";
  schemaref: "bloodbank.system.service.restarted.v1";
  dataschema: "apicurio://holyfields/bloodbank.system.service.restarted/versions/1";
  causationid: string | null;
  ordering_key: string;
  data: {
    schema_version: 1;
    source: {
      host: string;
      boot_id: string;
      manager: "user";
      manager_uid: number | null;
    };
    batch_id: string;
    mode: "initial" | "summary";
    window: {
      start: string;
      end: string;
    };
    count: number;
    /**
     * @minItems 1
     * @maxItems 100
     */
    observations: [
      {
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        invocation_id: string | null;
        nrestarts: number | null;
      },
      ...{
        observation_id: string;
        source_record_id: string;
        cursor: string;
        occurred_at: string;
        unit: string | null;
        cgroup: string | null;
        incident_id: string | null;
        incident_evidence: string | null;
        invocation_id: string | null;
        nrestarts: number | null;
      }[]
    ];
    coverage: {
      basis:
        "failed_executions" | "terminal_failed_state_notifications" | "confirmed_kill_actions" | "observed_restarts";
      journal_gap: boolean;
      gap_reason: string | null;
      cursor_before: string | null;
      cursor_after: string;
      late_records: number;
      replay_horizon_seconds: 86400;
      dedup_retention_seconds: 604800;
    };
    /**
     * @maxItems 5
     */
    context: {
      code: "unit_failed" | "restart_observed" | "kernel_kill_confirmed" | "oomd_kill_confirmed";
      summary: string;
      redacted: true;
    }[];
  };
  [k: string]: unknown;
};

/**
 * CloudEvents 1.0 envelope with 33GOD extension fields. The 'type' regex and extension fields (kind, actor, ordering_key, command_id, idempotency_key, delivery) enforce the Bloodbank Event Naming Contract v1 — see bloodbank/docs/event-naming.md. Per ADR-0001, this is the wire-level shape for all v3 events published through Dapr + NATS JetStream. Legacy v2 events (RabbitMQ path) continue to use base_event.v1.json.
 */
export interface GODCloudEventsBaseEnvelopeV1 {
  /**
   * CloudEvents specification version. Always '1.0' for v3.
   */
  specversion: "1.0";
  /**
   * Unique identifier for this event. Consumers dedup on this. Set by producer; Dapr preserves.
   */
  id: string;
  /**
   * Event source as URI-reference. Convention: 'urn:33god:service:<service-name>' or 'urn:33god:cli:<tool-name>' for operator-issued events. Provider names ARE allowed here; the banned-token rule applies only to 'type'.
   */
  source: string;
  /**
   * Bloodbank Event Naming Contract v1 type. Shape: bloodbank.<domain>.<entity>.<action>. Exactly 4 dotted tokens; domain/entity/action come from the allowlists in bloodbank/docs/event-naming.md §6-§8. Provider/CLI/model names are BANNED here and live in 'actor' instead. The NATS subject is bloodbank.<kind>.<domain>.<entity>.<action> where <kind> in {evt, cmd, rpy}.
   */
  type: string;
  /**
   * Event subject. Convention: '<entity>/<id>' or a path like 'threads/<id>/turns/<id>/messages/<id>'. Optional at the CloudEvents layer; required by the Bloodbank contract so consumers can filter without parsing data.
   */
  subject?: string;
  /**
   * RFC3339 UTC timestamp when the event was produced. Preserved verbatim on replay.
   */
  time: string;
  /**
   * MIME type of the data field. 33GOD default is 'application/json'.
   */
  datacontenttype?: string;
  /**
   * Apicurio registry URI identifying the schema that validates data. Convention: 'apicurio://holyfields/<type>/versions/<n>'.
   */
  dataschema?: string;
  /**
   * Correlation ID for causal chains. All events in one logical workflow share the same correlationid.
   */
  correlationid: string;
  /**
   * ID of the event or command that directly caused this one. Null for root events. Together with correlationid forms a DAG of causation.
   */
  causationid?: string | null;
  /**
   * Canonical producer identity. Agent name, service ID, or 'operator:<name>' for human-issued events. Provider names allowed here; only 'type' is restricted.
   */
  producer: string;
  /**
   * The service that emitted this event. Matches the service registry entry name.
   */
  service: string;
  /**
   * The domain this event belongs to. MUST match segment 2 of 'type'.
   */
  domain: string;
  /**
   * Short schema reference, distinct from dataschema (which is the full URI). For Bloodbank events: '<type>.v<N>' (e.g. 'bloodbank.llm.response.received.v1').
   */
  schemaref?: string;
  /**
   * W3C Trace Context traceparent header. Zero-trace placeholder is '00-00000000000000000000000000000000-0000000000000000-00'.
   */
  traceparent?: string;
  /**
   * Bloodbank Event Naming Contract v1 §4 discriminator. MUST match the kind marker in the NATS subject (evt|cmd|rpy).
   */
  kind: "event" | "command" | "reply";
  /**
   * Who/what generated this fact, normalized for provider-agnostic consumption. See bloodbank/docs/event-naming.md §10. Provider/CLI/model identity lives here, NEVER in 'type'.
   */
  actor?: {
    /**
     * Actor archetype. Open-ended.
     */
    type: string;
    /**
     * Stable canonical identifier of the actor (e.g. 'bloodbank.agent.claude').
     */
    agent_id: string;
    /**
     * CLI binary name when actor.type == 'agent_cli'. Null otherwise.
     */
    cli?: string | null;
    /**
     * Model/CLI vendor.
     */
    provider?: string | null;
    /**
     * Specific model identifier, if known.
     */
    model?: string | null;
    [k: string]: unknown;
  };
  /**
   * Stable ordering bucket for events on the same logical entity. Convention: 'thread:<id>' | 'turn:<id>' | 'invocation:<id>' | 'cli_session:<id>' | 'process:<id>'. Required for kind=event; not used for commands/replies.
   */
  ordering_key?: string;
  /**
   * RFC 4122 UUID
   */
  command_id?: string;
  /**
   * Stable key for the message effect. Required for kind=command; portfolio event schemas also require it for retry-safe projection and terminal-receipt handling. Commands dedupe on (idempotency_key, command_id).
   */
  idempotency_key?: string;
  /**
   * Command delivery semantics. v1 supports single_consumer only. Required for kind=command.
   */
  delivery?: "single_consumer";
  /**
   * Present only when the event originates from an ephemeral runtime context — currently: a git worktree (e.g. repo/.worktrees/<branch>), which fleet policy treats as a short-lived staging area deleted on merge. Carries the session's identifying data so consumers can persist breadcrumbs before the context (worktree, session file, transcript, CLI session history keyed on its path) dies. Absent means a durable context. Optional on every message kind.
   */
  ephemeral?: {
    /**
     * The ephemeral git worktree the event was published from.
     */
    worktree: {
      /**
       * Absolute path of the worktree root.
       */
      path: string;
      /**
       * Branch checked out in the worktree.
       */
      branch?: string | null;
      /**
       * Repository name of the main checkout (basename of the common git dir's parent) — the durable identity this worktree belongs to.
       */
      repo?: string | null;
      /**
       * Absolute path of the main checkout.
       */
      main_checkout?: string | null;
      [k: string]: unknown;
    };
    /**
     * Identifying data for the agent session running in the ephemeral context. harness_session_id and transcript_path survive here even after the harness's own session files are gone.
     */
    session?: {
      harness?: string | null;
      /**
       * Harness-native session/thread id when the CLI provides one. Distinct from the publisher-internal correlationid.
       */
      harness_session_id?: string | null;
      /**
       * Harness transcript path at publish time; dangles after the session dies — consumers should copy what they need.
       */
      transcript_path?: string | null;
      turn_number?: number | null;
      [k: string]: unknown;
    };
    [k: string]: unknown;
  };
  /**
   * Domain-specific event payload. Validated separately by the domain schema identified by dataschema / schemaref.
   */
  data: {
    [k: string]: unknown;
  };
  [k: string]: unknown;
}
