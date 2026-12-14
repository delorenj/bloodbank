import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { JournalStore } from '../src/nodes/DevJournal/JournalStore.ts';

test('episode reservation persists and excludes independent store handles', () => {
  const root = mkdtempSync(join(process.env.TMPDIR, 'bb80-store-'));
  const path = join(root, 'journal.sqlite');
  const first = new JournalStore(path), second = new JournalStore(path);
  try {
    assert.equal(first.getCreateReservation('ep-1'), null);
    assert.equal(second.getCreateReservation('ep-1'), null);
    assert.equal(first.reserveEpisode('ep-1', 'source'), true);
    assert.equal(second.getCreateReservation('ep-1').evidence, 'source');
    assert.equal(second.getCreateReservation('ep-1').fingerprint, 'ep-1');
    assert.equal(second.reserveEpisode('ep-1', 'source'), false);
    assert.throws(() => second.reserveEpisode('ep-1', 'different'), /identity conflict/);
    first.close();
    const third = new JournalStore(path);
    try { assert.equal(third.reserveEpisode('ep-1', 'source'), false); }
    finally { third.close(); }
  } finally {
    second.close();
    rmSync(root, { recursive: true, force: true });
  }
});
