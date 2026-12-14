import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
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
    journalSettleMail: (...args) => store.settleMail(...args),
    httpRequest: async (request) => request.url.includes('/v1/registry') ?
      { projects: { infra: { ticket_provider: { type: 'plane', state: 'linked', workspace: '33god', board_id: 'infra-board', identifier: 'INFR' } } } } :
      { note_id: 'fake-note' },
    httpRequestWithAuthentication: async () => { throw Error('unexpected fake Plane call'); },
  });
  return { a, b, helpers };
}
const run = (operation, helpers, input = {}, ctx = {}) => new AsyncFunction('helpers', '$input', 'ctx', 'Date', journalPrograms[operation])(
  helpers, { first: () => ({ json: input }), all: () => [{ json: input }] }, ctx, FixedDate);
const event = (date = '2026-12-13', generation = 'real-1') => ({ id: 'event-1',
  type: 'bloodbank.reporting.report.completed', producer: 'delonet-daily-report',
  data: { report_date: date, run_id: 'run-1', content: { generation_id: generation,
    content_sha256: 'a'.repeat(64), markdown: '# Real verified snapshot', collector_facts: [],
    report: { report_date: date, run_id: 'run-1', sections: [] } } } });
const row = (s, key) => s.one('reports', 'report_key', key);

test('refused publication, missing notice, late same-generation ingress and real processing remain distinct', async (t) => {
  const { a, helpers } = fixture(t), h = helpers(a);
  const send = async () => { throw Error('fake connection refused'); };
  await assert.rejects(send, /refused/);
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
  const { a, helpers } = fixture(t), h = helpers(a);
  await run('ingest', h, event('2026-12-12'));
  const historical = event(); historical.data.content.generation_id = 'held';
  const data = { ...historical.data, source_event_id: historical.id, backfill: true,
    content_sha256: historical.data.content.content_sha256 };
  await run('ingest', h, data);
  a.upsert('reports', 'report_key', '2026-12-13:held', { status: 'complete',
    next_attempt_at: '2099-01-01T00:00:00.000Z', processing_lease_until: '2099-01-02T00:00:00.000Z' });
  const before = row(a, '2026-12-13:held');
  const notice = (await run('deadlineMail', h))[0].json;
  assert.equal(notice.report_key, '2026-12-13:missing');
  await run('ingest', h, historical);
  assert.deepEqual(row(a, '2026-12-13:held'), before);
});

test('pending mail retries on processor only when due, preserving frozen bytes and lease across lanes', async (t) => {
  const { a, b, helpers } = fixture(t), h = helpers(a), other = helpers(b);
  const mail = (await run('deadlineMail', h))[0].json;
  const fail = await run('recordEmail', h, { error: 'fake ambiguous timeout' }, { mail });
  assert.equal(fail[0].json.delivered, false);
  let before = row(a, mail.report_key);
  assert.equal(before.pending_email, JSON.stringify(mail));
  assert.deepEqual(await run('selectReport', other), []);
  assert.deepEqual(await run('deadlineMail', other), []);
  assert.deepEqual(row(a, mail.report_key), before);
  a.upsert('reports', 'report_key', mail.report_key, { next_attempt_at: '2000-01-01T00:00:00.000Z',
    processing_lease_until: '2099-01-01T00:00:00.000Z' });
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

test('generated processor routes frozen retries away from extractor', () => {
  const wf = JSON.parse(readFileSync(join(root, 'processor.workflow.json'), 'utf8'));
  const edges = wf.connections;
  assert.equal(edges['Frozen mail retry?'].main[0][0].node, 'Restore frozen mail');
  assert.equal(edges['Restore frozen mail'].main[0][0].node, 'Retry frozen journal mail');
  assert.equal(edges['Retry frozen journal mail'].main[0][0].node, 'Store retry receipt');
  assert.equal(edges['Frozen mail retry?'].main[1][0].node, 'Report selected?');
});
