import { chmodSync, mkdirSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

type Kind = 'reports' | 'findings' | 'occurrences' | 'rollups';
type JournalRow = Record<string, unknown>;

const columns: Record<Kind, Record<string, string>> = {
  reports: {
    report_key: 'TEXT PRIMARY KEY', source_event_id: 'TEXT', report_date: 'TEXT', run_id: 'TEXT',
    generation_id: 'TEXT', content_sha256: 'TEXT', payload: 'TEXT', backfill: 'INTEGER',
    status: 'TEXT', note_id: 'TEXT', email_id: 'TEXT', email_hash: 'TEXT', email_sent_at: 'TEXT',
    processing_lease_until: 'TEXT', next_attempt_at: 'TEXT', attempts: 'INTEGER',
    errors: 'TEXT', processed_at: 'TEXT', received_at: 'TEXT',
    email_phase: 'TEXT', pending_email: 'TEXT', email_receipts: 'TEXT', mail_next_attempt_at: 'TEXT',
  },
  findings: {
    fingerprint: 'TEXT PRIMARY KEY', project_id: 'TEXT', board_id: 'TEXT', ticket_id: 'TEXT',
    ticket_key: 'TEXT', active: 'INTEGER', first_seen: 'TEXT', last_seen: 'TEXT',
    last_occurrence_id: 'TEXT', summary: 'TEXT', area: 'TEXT', failure_mode: 'TEXT',
    severity: 'TEXT', status: 'TEXT',
  },
  occurrences: {
    occurrence_id: 'TEXT PRIMARY KEY', fingerprint: 'TEXT', report_date: 'TEXT',
    project_id: 'TEXT', area: 'TEXT', failure_mode: 'TEXT', status: 'TEXT', severity: 'TEXT',
    summary: 'TEXT', evidence: 'TEXT', source_event_id: 'TEXT', ticket_key: 'TEXT',
    observed_at: 'TEXT', event_sent: 'INTEGER',
  },
  rollups: {
    period_key: 'TEXT PRIMARY KEY', kind: 'TEXT', start_date: 'TEXT', end_date: 'TEXT',
    source_signature: 'TEXT', content: 'TEXT', day_slices: 'TEXT', note_id: 'TEXT',
    updated_at: 'TEXT',
  },
};

const primaryKeys: Record<Kind, string> = {
  reports: 'report_key', findings: 'fingerprint',
  occurrences: 'occurrence_id', rollups: 'period_key',
};
const booleans = new Set(['backfill', 'active', 'event_sent']);

function checkKind(kind: string): Kind {
  if (!(kind in columns)) throw new Error(`Unknown journal table ${kind}`);
  return kind as Kind;
}

function rowFromSql(row: JournalRow | undefined): JournalRow | null {
  if (!row) return null;
  const result = { ...row };
  for (const field of booleans) {
    if (result[field] !== null && result[field] !== undefined) result[field] = result[field] === 1;
  }
  return result;
}

/** Durable, queryable journal state. All writes merge one keyed row in a SQLite transaction. */
export class JournalStore {
  private readonly db: DatabaseSync;

  constructor(path = join(homedir(), '.local', 'state', 'dev-journal', 'state.sqlite')) {
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
    this.db = new DatabaseSync(path);
    chmodSync(path, 0o600);
    this.db.exec('PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL;');
    this.mailTransaction(() => {
      for (const [kind, fields] of Object.entries(columns)) {
        this.db.exec(`CREATE TABLE IF NOT EXISTS ${kind} (${Object.entries(fields)
          .map(([name, type]) => `${name} ${type}`).join(', ')})`);
      }
      const reportColumns = new Set(this.db.prepare('PRAGMA table_info(reports)').all()
        .map((column) => column.name));
      for (const name of ['email_phase', 'pending_email', 'email_receipts']) {
        if (!reportColumns.has(name)) this.db.exec(`ALTER TABLE reports ADD COLUMN ${name} TEXT`);
      }
      if (!reportColumns.has('mail_next_attempt_at')) {
        this.db.exec("ALTER TABLE reports ADD COLUMN mail_next_attempt_at TEXT");
        // Existing frozen reservations inherited the old shared retry deadline.
        if (reportColumns.has('next_attempt_at')) {
          this.db.exec("UPDATE reports SET mail_next_attempt_at = next_attempt_at WHERE pending_email IS NOT NULL AND pending_email != ''");
        }
      }
      this.db.exec(`
        CREATE TABLE IF NOT EXISTS journal_write_context (suppress_legacy_due INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS reports_capture_legacy_retry_due
        AFTER UPDATE OF next_attempt_at ON reports
        WHEN NOT EXISTS (SELECT 1 FROM journal_write_context WHERE suppress_legacy_due = 1)
          AND NEW.pending_email IS NOT NULL AND NEW.pending_email != ''
          AND NEW.next_attempt_at IS NOT NULL AND NEW.next_attempt_at != ''
          AND (NEW.mail_next_attempt_at IS NULL OR NEW.mail_next_attempt_at = '' OR
            (julianday(NEW.mail_next_attempt_at) IS NOT NULL AND
              (julianday(NEW.next_attempt_at) IS NULL OR julianday(NEW.next_attempt_at) > julianday(NEW.mail_next_attempt_at))))
        BEGIN
          UPDATE reports SET mail_next_attempt_at = NEW.next_attempt_at WHERE report_key = NEW.report_key;
        END;
        CREATE TRIGGER IF NOT EXISTS reports_clear_settled_mail_due
        AFTER UPDATE OF pending_email ON reports
        WHEN (NEW.pending_email IS NULL OR NEW.pending_email = '') AND OLD.pending_email IS NOT NULL AND OLD.pending_email != ''
        BEGIN
          UPDATE reports SET mail_next_attempt_at = '' WHERE report_key = NEW.report_key;
        END;
      `);
      // Infer old receipts before processing can overwrite status; never remove history.
      this.db.exec(`UPDATE reports SET email_phase = CASE WHEN status = 'complete'
        THEN 'complete' ELSE 'partial' END
        WHERE email_id IS NOT NULL AND email_id != '' AND email_phase IS NULL`);
      this.db.exec(`
        CREATE TABLE IF NOT EXISTS episode_reservations (
          fingerprint TEXT PRIMARY KEY, evidence TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS comment_reservations (
          identity TEXT PRIMARY KEY, evidence TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS reports_by_date ON reports(report_date);
        CREATE INDEX IF NOT EXISTS occurrences_by_date ON occurrences(report_date);
        CREATE INDEX IF NOT EXISTS occurrences_by_fingerprint ON occurrences(fingerprint);
        CREATE INDEX IF NOT EXISTS findings_by_last_seen ON findings(last_seen);
        CREATE INDEX IF NOT EXISTS rollups_by_kind_start ON rollups(kind, start_date);
      `);
    });
  }

  rows(kindInput: string): JournalRow[] {
    const kind = checkKind(kindInput);
    return this.db.prepare(`SELECT * FROM ${kind}`).all().map((row) => rowFromSql(row) as JournalRow);
  }

  one(kindInput: string, field: string, value: string): JournalRow | null {
    const kind = checkKind(kindInput);
    if (!(field in columns[kind])) throw new Error(`Unknown ${kind} column ${field}`);
    return rowFromSql(this.db.prepare(`SELECT * FROM ${kind} WHERE ${field} = ?`).get(value));
  }

  /** Read-only lookup: an untrusted remote marker must never create a fence. */
  getCreateReservation(fingerprint: string): { fingerprint: string; evidence: string; created_at: string } | null {
    if (!fingerprint) throw new Error('Create reservation identity required');
    const row = this.db.prepare('SELECT fingerprint, evidence, created_at FROM episode_reservations WHERE fingerprint = ?').get(fingerprint);
    return row ? { fingerprint: String(row.fingerprint), evidence: String(row.evidence), created_at: String(row.created_at) } : null;
  }

  /** A reservation is never retried blindly after an uncertain remote create. */
  reserveEpisode(fingerprint: string, evidence: string): boolean {
    if (!fingerprint || !evidence) throw new Error('Episode identity and evidence required');
    return this.mailTransaction(() => {
      const result = this.db.prepare('INSERT OR IGNORE INTO episode_reservations (fingerprint, evidence, created_at) VALUES (?, ?, ?)')
        .run(fingerprint, evidence, new Date().toISOString());
      const row = this.db.prepare('SELECT evidence FROM episode_reservations WHERE fingerprint = ?').get(fingerprint);
      if (!row || row.evidence !== evidence) throw new Error('Episode reservation identity conflict');
      return result.changes === 1;
    });
  }

  getCommentReservation(identity: string): { identity: string; evidence: string } | null {
    if (!identity) throw new Error('Comment reservation identity required');
    const row = this.db.prepare('SELECT identity, evidence FROM comment_reservations WHERE identity = ?').get(identity);
    return row ? { identity: String(row.identity), evidence: String(row.evidence) } : null;
  }

  reserveComment(identity: string, evidence: string): boolean {
    if (!identity || !evidence) throw new Error('Comment identity and evidence required');
    return this.mailTransaction(() => {
      const result = this.db.prepare('INSERT OR IGNORE INTO comment_reservations (identity, evidence, created_at) VALUES (?, ?, ?)')
        .run(identity, evidence, new Date().toISOString());
      const row = this.getCommentReservation(identity);
      if (!row || row.evidence !== evidence) throw new Error('Comment reservation identity conflict');
      return result.changes === 1;
    });
  }

  /** Claim exactly the snapshot selected, before any asynchronous enrichment. */
  claimReport(snapshot: JournalRow, now: number): boolean {
    return this.mailTransaction(() => {
      const row = this.one('reports', 'report_key', String(snapshot.report_key));
      if (!row || JSON.stringify(row) !== JSON.stringify(snapshot)) return false;
      const retry = row.next_attempt_at ? Date.parse(String(row.next_attempt_at)) : 0;
      const lease = row.processing_lease_until ? Date.parse(String(row.processing_lease_until)) : 0;
      const done = row.status === 'complete' && (row.backfill || (row.email_id && row.email_phase === 'complete'));
      if (row.generation_id === 'missing' || row.pending_email || !Number.isFinite(retry) ||
          !Number.isFinite(lease) || retry > now || lease > now || done) return false;
      this.db.prepare("UPDATE reports SET status = 'processing', attempts = ?, processing_lease_until = ? WHERE report_key = ?")
        .run(Number(row.attempts || 0) + 1, new Date(now + 4 * 60 * 1000).toISOString(), String(row.report_key));
      return true;
    });
  }

  /** Promote only an untouched, unsent current-date backfill joined to the same live event. */
  promoteBackfill(reportKey: string, eventId: string, runId: string, hash: string): boolean {
    return this.mailTransaction(() => {
      const row = this.one('reports', 'report_key', reportKey);
      if (!row || !row.backfill || row.source_event_id !== eventId || row.run_id !== runId ||
          row.content_sha256 !== hash || row.status !== 'pending' || Number(row.attempts || 0) !== 0 ||
          row.processing_lease_until || row.next_attempt_at || row.mail_next_attempt_at || row.processed_at ||
          row.email_id || row.email_hash || row.email_phase || row.email_sent_at || row.pending_email ||
          (row.email_receipts && row.email_receipts !== '[]')) return false;
      this.db.prepare('UPDATE reports SET backfill = 0 WHERE report_key = ?').run(reportKey);
      return true;
    });
  }

  /** Serialize the decision and persisted bytes, not just the subsequent write. */
  reserveMail(reportKey: string, candidate: JournalRow | null): JournalRow | null {
    return this.mailTransaction(() => {
      const row = this.one('reports', 'report_key', reportKey);
      if (!row) throw new Error(`Missing mail report ${reportKey}`);
      if (row.pending_email) {
        const due = row.mail_next_attempt_at ? Date.parse(String(row.mail_next_attempt_at)) : 0;
        if (!Number.isFinite(due) || due > Date.now()) return null;
        return JSON.parse(String(row.pending_email)) as JournalRow;
      }
      if (!candidate) return null;
      const phase = candidate.email_phase;
      const identity = `dev-journal-v2:${reportKey}:${row.content_sha256 || ''}:${phase}`;
      if (!['partial', 'complete'].includes(String(phase)) || candidate.report_key !== reportKey ||
          candidate.mail_key !== identity || candidate.email_hash !== identity) {
        throw new Error('Invalid journal mail identity');
      }
      // Historical receipts consume partial; completion permanently closes both slots.
      if (row.email_id && (phase === 'partial' || row.email_phase === 'complete' ||
          row.email_hash === `dev-journal-v2:${reportKey}:${row.content_sha256 || ''}:complete`)) return null;
      this.db.prepare("UPDATE reports SET pending_email = ?, mail_next_attempt_at = '' WHERE report_key = ?")
        .run(JSON.stringify(candidate), reportKey);
      return candidate;
    });
  }

  /** Only the exact frozen reservation may settle or schedule its retry. */
  settleMail(mail: JournalRow, receiptId: string | null, reason = ''): boolean {
    return this.mailTransaction(() => {
      const row = this.one('reports', 'report_key', String(mail.report_key));
      if (!row) throw new Error(`Missing mail report ${mail.report_key}`);
      if (!row.pending_email || JSON.stringify(JSON.parse(String(row.pending_email))) !== JSON.stringify(mail)) {
        // Repeated acknowledgement of an already recorded provider receipt is a no-op success.
        const receipts = JSON.parse(String(row.email_receipts || '[]')) as JournalRow[];
        return Boolean(receiptId && receipts.some((item) => item.id === receiptId &&
          item.key === mail.mail_key && item.phase === mail.email_phase));
      }
      if (!receiptId) {
        const errors = [...new Set([...JSON.parse(String(row.errors || '[]')), reason])];
        const next = new Date(Date.now() + 10 * 60 * 1000).toISOString();
        const previous = row.mail_next_attempt_at ? Date.parse(String(row.mail_next_attempt_at)) : 0;
        const due = !Number.isFinite(previous) || previous > Date.parse(next) ? String(row.mail_next_attempt_at) : next;
        this.db.prepare('UPDATE reports SET errors = ?, mail_next_attempt_at = ? WHERE report_key = ?')
          .run(JSON.stringify(errors), due, String(mail.report_key));
        return true;
      }
      const receipts = JSON.parse(String(row.email_receipts || '[]')) as JournalRow[];
      // Preserve the pre-migration receipt before replacing the legacy summary fields.
      if (row.email_id && !receipts.some((item) => item.id === row.email_id)) {
        receipts.push({ id: row.email_id, key: row.email_hash, phase: row.email_phase, at: row.email_sent_at });
      }
      const at = new Date().toISOString();
      receipts.push({ id: receiptId, key: mail.mail_key, phase: mail.email_phase, at });
      this.db.prepare(`UPDATE reports SET email_id = ?, email_hash = ?, email_phase = ?,
        email_sent_at = ?, pending_email = '', mail_next_attempt_at = '', email_receipts = ? WHERE report_key = ?`)
        .run(receiptId, String(mail.email_hash), String(mail.email_phase), at,
          JSON.stringify(receipts), String(mail.report_key));
      return true;
    });
  }

  private mailTransaction<T>(operation: () => T): T {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const result = operation();
      this.db.exec('COMMIT');
      return result;
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  upsert(kindInput: string, field: string, value: string, data: JournalRow): JournalRow {
    const kind = checkKind(kindInput);
    if (field !== primaryKeys[kind]) throw new Error(`${kind} must be upserted by ${primaryKeys[kind]}`);
    if (!value || (data[field] !== undefined && data[field] !== value)) {
      throw new Error(`Invalid ${kind} key ${field}`);
    }
    const update = { ...data, [field]: value };
    const names = Object.keys(update);
    for (const name of names) {
      if (!(name in columns[kind])) throw new Error(`Unknown ${kind} column ${name}`);
    }
    const values: (string | number | bigint | null)[] = names.map((name) => {
      const item = update[name];
      if (item === undefined) throw new Error(`Undefined ${kind}.${name}`);
      if (booleans.has(name)) return item === null ? null : item ? 1 : 0;
      if (item === null || typeof item === 'string' || typeof item === 'number' ||
          typeof item === 'bigint') return item;
      throw new Error(`Unsupported ${kind}.${name} value`);
    });
    const assignments = names.filter((name) => name !== field)
      .map((name) => `${name} = excluded.${name}`).join(', ');
    const statement = `INSERT INTO ${kind} (${names.join(', ')}) VALUES (${names.map(() => '?').join(', ')}) ` +
      `ON CONFLICT(${field}) DO UPDATE SET ${assignments || `${field} = excluded.${field}`}`;
    this.db.exec('BEGIN IMMEDIATE');
    try {
      if (kind === 'reports' && this.one(kind, field, value)) {
        const protectedFields = ['email_id', 'email_hash', 'email_phase', 'email_sent_at', 'pending_email', 'email_receipts', 'mail_next_attempt_at'];
        if (names.some((name) => protectedFields.includes(name))) {
          throw new Error('Existing mail state requires reserveMail/settleMail');
        }
      }
      // Suppression is transaction-scoped: older writers cannot acquire the write lock
      // until it is removed, and rollback also removes it.
      this.db.prepare('INSERT INTO journal_write_context (suppress_legacy_due) VALUES (1)').run();
      this.db.prepare(statement).run(...values);
      this.db.exec('DELETE FROM journal_write_context');
      const row = this.one(kind, field, value);
      this.db.exec('COMMIT');
      if (!row) throw new Error(`${kind} ${value} disappeared after upsert`);
      return row;
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  close(): void { if (this.db.isOpen) this.db.close(); }
}

let singleton: JournalStore | undefined;
let singletonPath: string | undefined;
export function journalStore(): JournalStore {
  const path = process.env.DEV_JOURNAL_DB_PATH ||
    join(homedir(), '.local', 'state', 'dev-journal', 'state.sqlite');
  if (singletonPath !== path) {
    singleton?.close();
    singleton = new JournalStore(path);
    singletonPath = path;
  }
  return singleton!;
}
