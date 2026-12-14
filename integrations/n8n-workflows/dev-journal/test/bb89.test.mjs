import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';
import { JournalStore } from '../../../n8n-nodes-bloodbank/src/nodes/DevJournal/JournalStore.ts';
import { journalPrograms } from '../../../n8n-nodes-bloodbank/src/nodes/DevJournal/programs.generated.ts';

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const RealDate = Date;
class FixedDate extends RealDate {
  constructor(...args) { super(...(args.length ? args : ['2026-12-14T12:00:00Z'])); }
  static now() { return new RealDate('2026-12-14T12:00:00Z').getTime(); }
}
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), 'bb89-'));
  const a = new JournalStore(join(dir, 'journal.sqlite'));
  const b = new JournalStore(join(dir, 'journal.sqlite'));
  t.after(() => { a.close(); b.close(); rmSync(dir, { recursive: true, force: true }); });
  const helpers = (store) => ({
    journalRows: (...args) => store.rows(...args), journalOne: (...args) => store.one(...args),
    journalUpsert: (...args) => store.upsert(...args), journalReserveMail: (...args) => store.reserveMail(...args),
    journalClaimReport: (...args) => store.claimReport(...args),
    journalPromoteBackfill: (...args) => store.promoteBackfill(...args),
    journalSettleMail: (...args) => store.settleMail(...args),
    httpRequest: async (request) => request.url.includes('/v1/registry') ?
      { projects: { infra: { ticket_provider: { type: 'plane', state: 'linked', workspace: '33god', board_id: 'infra-board', identifier: 'INFR' } } } } :
      { note_id: 'fake-note' },
    httpRequestWithAuthentication: async () => { throw Error('unexpected fake Plane call'); },
  });
  return { a, b, helpers, path: join(dir, 'journal.sqlite') };
}
const run = (operation, helpers, input = {}, ctx = {}) => new AsyncFunction('helpers', '$input', 'ctx', 'Date', journalPrograms[operation])(
  helpers, { first: () => ({ json: input }), all: () => [{ json: input }] }, ctx, FixedDate);
const event = (date = '2026-12-13', generation = 'real-1') => ({ id: 'event-1',
  type: 'bloodbank.reporting.report.completed', producer: 'delonet-daily-report',
  data: { report_date: date, run_id: 'run-1', content: { generation_id: generation,
    content_sha256: 'a'.repeat(64), markdown: '# Real verified snapshot', collector_facts: [],
    report: { report_date: date, run_id: 'run-1', sections: [] } } } });
const row = (s, key) => s.one('reports', 'report_key', key);

test('missing notice, late same-generation ingress and real processing remain distinct', async (t) => {
  const { a, helpers } = fixture(t), h = helpers(a);
  const notice = (await run('deadlineMail', h))[0].json;
  assert.match(notice.email.text, /extraction has not been attempted; the issue count is unknown/);
  assert.match(notice.email.text, /does not retry snapshot publication/);
  assert.doesNotMatch(notice.email.text, /0 issue\(s\)|will retry incomplete/);
  assert.deepEqual(await run('selectReport', h), [{ json: { mail_retry: notice } }]);
  await run('recordEmail', h, { id: 'fake-receipt' }, { mail: notice });
  assert.deepEqual(await run('selectReport', h), []);
  assert.deepEqual(await run('deadlineMail', h), []);
  assert.equal(row(a, '2026-12-13:missing').attempts, 0);
  const input = event();
  const first = await run('ingest', h, input);
  assert.equal(first[0].json.receipt.generation_id, 'real-1');
  assert.equal((await run('ingest', h, input))[0].json.already_received, true);
  for (const mutate of [e => { e.id = 'other'; }, e => { e.data.content.content_sha256 = 'b'.repeat(64); }]) {
    const e = structuredClone(input); mutate(e);
    await assert.rejects(run('ingest', h, e), /Immutable report generation changed/);
  }
  await assert.rejects(run('ingest', h, event('2026-12-13', 'missing')), /Invalid portable/);
  const selected = (await run('selectReport', h))[0].json;
  assert.equal(selected.report_key, '2026-12-13:real-1');
  assert.match(selected.llm_request.messages[1].content, /Real verified snapshot/);
  const response = { choices: [{ message: { content: JSON.stringify({ findings: [], non_issues: [] }) } }] };
  const processed = (await run('processReport', h, response, { selected }))[0].json;
  assert.equal(processed.report_key, selected.report_key);
  assert.equal(processed.status, 'complete');
  const completion = (await run('prepareEmail', h, processed))[0].json;
  assert.match(completion.email.subject, /^Updated:/);
  assert.equal(row(a, '2026-12-13:missing').attempts, 0);
});

test('wrong-date and historical backfill do not stand in for the due date or mutate a held row', async (t) => {
  const { a, helpers } = fixture(t), h = helpers(a), old = event('2026-12-12');
  await run('ingest', h, { ...old.data, source_event_id: old.id, backfill: true, content_sha256: old.data.content.content_sha256 });
  const oldBefore = row(a, '2026-12-12:real-1');
  await run('ingest', h, old);
  assert.deepEqual(row(a, '2026-12-12:real-1'), oldBefore);
  const historical = event(); historical.data.content.generation_id = 'held';
  const data = { ...historical.data, source_event_id: historical.id, backfill: true,
    content_sha256: historical.data.content.content_sha256 };
  await run('ingest', h, data);
  a.upsert('reports', 'report_key', '2026-12-13:held', { status: 'complete',
    next_attempt_at: '2099-01-01T00:00:00.000Z', processing_lease_until: '2099-01-02T00:00:00.000Z' });
  const before = row(a, '2026-12-13:held');
  const notice = (await run('deadlineMail', h))[0].json;
  assert.equal(notice.report_key, '2026-12-13:missing');
  assert.match(notice.email.text, /verified snapshot is stored as backfill/);
  assert.doesNotMatch(notice.email.text, /snapshot has not reached/);
  await run('ingest', h, historical);
  assert.deepEqual(row(a, '2026-12-13:held'), before);
});

test('pending mail retries on processor only when due, preserving frozen bytes and lease across lanes', async (t) => {
  const { a, b, helpers, path } = fixture(t), h = helpers(a), other = helpers(b);
  const mail = (await run('deadlineMail', h))[0].json;
  const fail = await run('recordEmail', h, { error: 'fake ambiguous timeout' }, { mail });
  assert.equal(fail[0].json.delivered, false);
  let before = row(a, mail.report_key);
  assert.equal(before.pending_email, JSON.stringify(mail));
  assert.deepEqual(await run('selectReport', other), []);
  assert.deepEqual(await run('deadlineMail', other), []);
  assert.deepEqual(row(a, mail.report_key), before);
  a.upsert('reports', 'report_key', mail.report_key, { processing_lease_until: '2099-01-01T00:00:00.000Z' });
  const sql = new DatabaseSync(path);
  sql.prepare('UPDATE reports SET mail_next_attempt_at = ? WHERE report_key = ?').run('2000-01-01T00:00:00.000Z', mail.report_key);
  sql.close();
  before = row(a, mail.report_key);
  const [selected, deadline] = await Promise.all([run('selectReport', h), run('deadlineMail', other)]);
  assert.deepEqual(selected[0].json.mail_retry, mail);
  assert.deepEqual(deadline[0].json, mail);
  assert.deepEqual(row(a, mail.report_key), before);
  await run('recordEmail', h, { id: 'fake-provider-ack' }, { mail });
  const settled = row(a, mail.report_key);
  assert.deepEqual(await run('selectReport', other), []);
  assert.deepEqual(await run('deadlineMail', other), []);
  assert.equal(row(a, mail.report_key).processing_lease_until, before.processing_lease_until);
  assert.deepEqual(row(a, mail.report_key), settled);
});

test('deadline date selection at 07:00, year rollover and DST; off-hour limitations remain visible', async (t) => {
  const cases = [
    ['2026-12-14T10:59:59Z', '2026-12-13', '2026-12-12'],
    ['2026-12-14T11:00:00Z', '2026-12-13', '2026-12-13'],
    ['2026-12-14T12:00:00Z', '2026-12-13', '2026-12-13'],
    ['2027-01-01T12:00:00Z', '2026-12-31', '2026-12-31'],
    ['2026-03-08T10:00:00Z', '2026-03-07', '2026-03-07'],
    ['2026-03-08T11:00:00Z', '2026-03-07', '2026-03-07'],
    ['2026-11-01T11:00:00Z', '2026-10-31', '2026-10-31'],
    ['2026-11-01T12:00:00Z', '2026-10-31', '2026-10-31'],
    ['2026-11-02T04:30:00Z', '2026-11-01', '2026-10-31'],
  ];
  for (const [timestamp, selected, closed] of cases) {
    const { a, helpers } = fixture(t);
    const instant = RealDate.parse(timestamp);
    const D = class extends RealDate {
      constructor(...args) { super(...(args.length ? args : [instant])); }
      static now() { return instant; }
    };
    const output = await new AsyncFunction('helpers', '$input', 'ctx', 'Date', journalPrograms.deadlineMail)(
      helpers(a), { first: () => ({ json: {} }), all: () => [] }, {}, D);
    assert.equal(output[0].json.report_date, selected, timestamp);
    if (selected !== closed) assert.ok(timestamp === '2026-12-14T10:59:59Z' || timestamp === '2026-11-02T04:30:00Z');
  }
});

test('untouched same-generation current live duplicate promotes atomically without changing other fields', async (t) => {
  const { a, helpers } = fixture(t), h = helpers(a), live = event();
  const backfill = { ...live.data, source_event_id: live.id, backfill: true, content_sha256: live.data.content.content_sha256 };
  await run('ingest', h, backfill);
  const before = row(a, '2026-12-13:real-1');
  assert.equal((await run('ingest', h, live))[0].json.already_received, true);
  assert.deepEqual(row(a, before.report_key), { ...before, backfill: false });
  const selected = (await run('selectReport', h))[0].json;
  assert.equal(selected.report_key, before.report_key);
  const response = { choices: [{ message: { content: JSON.stringify({ findings: [], non_issues: [] }) } }] };
  const processed = (await run('processReport', h, response, { selected }))[0].json;
  assert.equal(processed.backfill, false);
  assert.equal((await run('prepareEmail', h, processed))[0].json.report_key, before.report_key);
});

test('settled, ambiguous and leased backfills stay held on live duplicate', async (t) => {
  for (const hold of ['complete', 'lease', 'due', 'sent', 'ambiguous']) {
    const { a, helpers } = fixture(t), h = helpers(a), live = event();
    await run('ingest', h, { ...live.data, source_event_id: live.id, backfill: true, content_sha256: live.data.content.content_sha256 });
    const key = '2026-12-13:real-1';
    if (hold === 'complete') a.upsert('reports', 'report_key', key, { status: 'complete' });
    if (hold === 'lease') a.upsert('reports', 'report_key', key, { processing_lease_until: '2099-01-01T00:00:00.000Z' });
    if (hold === 'due') a.upsert('reports', 'report_key', key, { next_attempt_at: '2099-01-01T00:00:00.000Z' });
    if (hold === 'sent' || hold === 'ambiguous') {
      const identity = `dev-journal-v2:${key}:${'a'.repeat(64)}:partial`;
      const mail = { report_key: key, email_phase: 'partial', mail_key: identity, email_hash: identity, email: { text: 'frozen' } };
      a.reserveMail(key, mail);
      a.settleMail(mail, hold === 'sent' ? 'receipt' : null, 'timeout');
    }
    const before = row(a, key);
    await run('ingest', h, live);
    assert.deepEqual(row(a, key), before, hold);
    const notice = (await run('deadlineMail', h))[0].json;
    assert.match(notice.email.text, /snapshot is stored as backfill/);
    assert.doesNotMatch(notice.email.text, /snapshot has not reached/);
  }
});

for (const result of ['complete', 'partial']) test(`in-flight ${result} extraction cannot overwrite independent mail due`, async (t) => {
  const { a, b, helpers, path } = fixture(t), first = helpers(a), second = helpers(b);
  await run('ingest', first, event());
  const selected = (await run('selectReport', first))[0].json;
  const claimed = row(a, selected.report_key);
  const mail = (await run('deadlineMail', second))[0].json;
  await run('recordEmail', second, { error: 'ambiguous timeout' }, { mail });
  const pending = row(b, selected.report_key);
  assert.ok(Date.parse(pending.mail_next_attempt_at) > Date.now());
  assert.equal(pending.processing_lease_until, claimed.processing_lease_until);
  const input = result === 'complete' ? { choices: [{ message: { content: JSON.stringify({ findings: [], non_issues: [] }) } }] } : { error: 'fake extractor unavailable' };
  assert.equal((await run('processReport', first, input, { selected }))[0].json.status, result);
  const after = row(b, selected.report_key);
  assert.equal(after.mail_next_attempt_at, pending.mail_next_attempt_at);
  assert.equal(after.pending_email, pending.pending_email);
  assert.equal(after.processing_lease_until, '');
  assert.equal(result === 'complete' ? after.next_attempt_at === '' : Boolean(after.next_attempt_at), true);
  assert.deepEqual(await run('selectReport', second), []);
  const sql = new DatabaseSync(path);
  sql.prepare('UPDATE reports SET mail_next_attempt_at = ? WHERE report_key = ?').run('2000-01-01T00:00:00.000Z', selected.report_key);
  sql.close();
  assert.deepEqual((await run('selectReport', second))[0].json.mail_retry, mail);
});

test('legacy pending mail migrates shared due once without changing bytes, receipt or lease', (t) => {
  const { a, b, path } = fixture(t);
  const key = '2026-12-13:legacy';
  a.upsert('reports', 'report_key', key, { report_key: key, content_sha256: 'abc', status: 'pending',
    next_attempt_at: '2099-01-01T00:00:00.000Z', processing_lease_until: '2099-01-02T00:00:00.000Z', errors: '[]' });
  const identity = `dev-journal-v2:${key}:abc:partial`;
  const mail = { report_key: key, email_phase: 'partial', email_hash: identity, mail_key: identity, email: { text: 'frozen legacy' } };
  a.reserveMail(key, mail);
  a.close(); b.close();
  const db = new DatabaseSync(path);
  db.exec("UPDATE reports SET email_id = 'prior-receipt', email_hash = 'prior-hash', email_phase = 'partial', email_receipts = '[{\"id\":\"prior-receipt\"}]'");
  db.exec('DROP TRIGGER reports_capture_legacy_retry_due; DROP TRIGGER reports_clear_settled_mail_due; ALTER TABLE reports DROP COLUMN mail_next_attempt_at'); db.close();
  const migrated = new JournalStore(path);
  try {
    const before = row(migrated, key);
    assert.equal(before.mail_next_attempt_at, '2099-01-01T00:00:00.000Z');
    assert.equal(before.processing_lease_until, '2099-01-02T00:00:00.000Z');
    assert.equal(before.pending_email, JSON.stringify(mail));
    assert.equal(before.email_id, 'prior-receipt');
    assert.equal(before.email_receipts, '[{"id":"prior-receipt"}]');
    assert.equal(migrated.reserveMail(key, null), null);
    migrated.upsert('reports', 'report_key', key, { next_attempt_at: '' });
    assert.equal(row(migrated, key).mail_next_attempt_at, before.mail_next_attempt_at);
  } finally { migrated.close(); }
});

test('mixed base and candidate settlements fence legacy deadlines across migration and extraction', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'bb89-base-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const source = execFileSync('git', ['show', 'dec91b3e8914dcd69c2fa1ba98318027ccd95d4c:integrations/n8n-nodes-bloodbank/src/nodes/DevJournal/JournalStore.ts'], { cwd: root, encoding: 'utf8' });
  const file = join(dir, 'base.mts'); writeFileSync(file, source);
  const { JournalStore: BaseStore } = await import(new URL(`file://${file}`).href);
  for (const order of ['base-first', 'candidate-first']) {
    const path = join(dir, `${order}.sqlite`), old = new BaseStore(path), key = `2026-12-13:${order}`;
    old.upsert('reports', 'report_key', key, { report_key: key, content_sha256: 'abc', status: 'processing', next_attempt_at: '', processing_lease_until: '2099-01-01T00:00:00.000Z', errors: '[]' });
    const id = `dev-journal-v2:${key}:abc:partial`;
    const mail = { report_key: key, email_phase: 'partial', mail_key: id, email_hash: id, email: { text: 'frozen' } };
    old.reserveMail(key, mail);
    if (order === 'base-first') old.settleMail(mail, null, 'ambiguous');
    const current = new JournalStore(path);
    try {
      if (order === 'candidate-first') old.settleMail(mail, null, 'ambiguous');
      let held = row(current, key);
      assert.ok(Date.parse(held.mail_next_attempt_at) > Date.now());
      assert.equal(held.mail_next_attempt_at, held.next_attempt_at);
      assert.equal(current.reserveMail(key, null), null);
      assert.equal(held.processing_lease_until, '2099-01-01T00:00:00.000Z');
      old.upsert('reports', 'report_key', key, { next_attempt_at: '', status: 'complete' });
      assert.equal(row(current, key).mail_next_attempt_at, held.mail_next_attempt_at);
      assert.equal(current.reserveMail(key, null), null);
      old.upsert('reports', 'report_key', key, { next_attempt_at: '2099-01-02T00:00:00.000Z' });
      held = row(current, key);
      assert.equal(held.mail_next_attempt_at, '2099-01-02T00:00:00.000Z');
      current.settleMail(mail, null, 'candidate ambiguous');
      assert.equal(row(current, key).mail_next_attempt_at, held.mail_next_attempt_at);
      assert.equal(row(current, key).pending_email, JSON.stringify(mail));
      assert.equal(old.settleMail(mail, 'legacy-receipt', ''), true);
      const settled = row(current, key);
      assert.equal(settled.pending_email, ''); assert.equal(settled.mail_next_attempt_at, '');
      assert.equal(settled.email_id, 'legacy-receipt'); assert.equal(settled.processing_lease_until, held.processing_lease_until);
      assert.equal(current.reserveMail(key, null), null);
      assert.equal(current.settleMail(mail, null, 'stale'), false);
      const key2 = `${key}-second`;
      old.upsert('reports', 'report_key', key2, { report_key: key2, content_sha256: 'abc', status: 'pending', errors: '[]', next_attempt_at: '', processing_lease_until: 'held' });
      const id2 = `dev-journal-v2:${key2}:abc:partial`, mail2 = { ...mail, report_key: key2, mail_key: id2, email_hash: id2 };
      old.reserveMail(key2, mail2);
      current.settleMail(mail2, null, 'candidate timeout');
      const due2 = row(current, key2).mail_next_attempt_at;
      old.upsert('reports', 'report_key', key2, { next_attempt_at: '' });
      assert.equal(row(current, key2).mail_next_attempt_at, due2);
      old.settleMail(mail2, null, 'legacy timeout');
      assert.ok(Date.parse(row(current, key2).mail_next_attempt_at) >= Date.parse(due2));
      assert.equal(current.reserveMail(key2, null), null);
      assert.equal(current.settleMail(mail2, 'candidate-receipt', ''), true);
      assert.equal(old.settleMail(mail2, null, 'late legacy failure'), false);
      assert.equal(row(current, key2).email_id, 'candidate-receipt');
      assert.equal(row(current, key2).processing_lease_until, 'held');
    } finally { old.close(); current.close(); }
  }
});

for (const order of ['claim-first', 'promotion-first']) test(`promotion and exact-snapshot claim serialize: ${order}`, async (t) => {
  const { a, b, helpers } = fixture(t), first = helpers(a), second = helpers(b), live = event();
  await run('ingest', first, { ...live.data, source_event_id: live.id, backfill: true, content_sha256: live.data.content.content_sha256 });
  let release, signal; const ready = new Promise(r => signal = r), blocked = new Promise(r => release = r);
  if (order === 'claim-first') {
    first.journalRows = async kind => { if (kind === 'findings') { signal(); await blocked; } return a.rows(kind); };
  } else {
    first.journalClaimReport = async (...args) => { signal(); await blocked; return a.claimReport(...args); };
  }
  const selection = run('selectReport', first); await ready;
  await run('ingest', second, live);
  const afterJoin = row(b, '2026-12-13:real-1');
  assert.equal(afterJoin.backfill, order === 'claim-first');
  release(); const result = await selection;
  if (order === 'promotion-first') {
    assert.deepEqual(result, []);
    const liveSelected = (await run('selectReport', second))[0].json;
    assert.equal(liveSelected.report_key, afterJoin.report_key);
  } else {
    const selected = result[0].json;
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [], non_issues: [] }) } }] };
    const processed = (await run('processReport', first, input, { selected }))[0].json;
    assert.equal(processed.backfill, true);
    assert.deepEqual(await run('prepareEmail', first, processed), []);
    assert.equal(row(b, afterJoin.report_key).backfill, true);
  }
});

test('generated processor routes frozen retries away from extractor', () => {
  const wf = JSON.parse(readFileSync(join(root, 'processor.workflow.json'), 'utf8'));
  const edges = wf.connections;
  assert.equal(edges['Frozen mail retry?'].main[0][0].node, 'Restore frozen mail');
  assert.equal(edges['Restore frozen mail'].main[0][0].node, 'Retry frozen journal mail');
  assert.equal(edges['Retry frozen journal mail'].main[0][0].node, 'Store retry receipt');
  assert.equal(edges['Frozen mail retry?'].main[1][0].node, 'Report selected?');
});
