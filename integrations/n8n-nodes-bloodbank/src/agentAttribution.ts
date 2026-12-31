import { spawn } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { link, mkdir, open, readFile, unlink } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

async function syncDirectory(path: string): Promise<void> {
  const directory = await open(path, 'r');
  try { await directory.sync(); } finally { await directory.close(); }
}

/** Resolve from Bloodbank's single Python resolver, installed alongside agent-hooks.
 * No project is inferred from an n8n ticket or its process working directory.
 * If the optional resolver is unavailable, keep the honest service attribution.
 */
export async function agentAttribution(agent: string | null): Promise<Record<string, string>> {
  const fallback = { project: 'n8n', project_kind: 'service' };
  const hooks = process.env.BLOODBANK_ATTRIBUTION_HOOKS;
  if (!hooks) return fallback;
  return await new Promise((resolve) => {
    let settled = false;
    let output = '';
    const child = spawn('python3', ['-m', 'core.attribution'], {
      env: { ...process.env, PYTHONPATH: hooks },
      stdio: ['pipe', 'pipe', 'ignore'],
    });
    const finish = (result: Record<string, string>) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };
    const timer = setTimeout(() => { child.kill(); finish(fallback); }, 1000);
    child.on('error', () => finish(fallback));
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      output += chunk;
      if (output.length > 8192) { child.kill(); finish(fallback); }
    });
    child.on('close', (code) => {
      if (code !== 0) return finish(fallback);
      try {
        const value = JSON.parse(output) as Record<string, unknown>;
        if (typeof value.project === 'string' && value.project.length > 0 &&
            typeof value.project_kind === 'string' &&
            ['project', 'domain', 'agent', 'directory', 'service'].includes(value.project_kind)) {
          return finish({ project: value.project, project_kind: value.project_kind });
        }
      } catch { /* invalid or unavailable shared resolver */ }
      finish(fallback);
    });
    child.stdin.on('error', () => finish(fallback));
    child.stdin.end(JSON.stringify({ agent, service: 'n8n' }));
  });
}

/** Pin attribution before publishing a deterministic skip fact. State errors
 * refuse this publication: a fallback chosen after a failed read can change
 * attribution for an event which was already published by a previous run. */
export async function pinnedAgentAttribution(eventId: string, agent: string | null): Promise<Record<string, string>> {
  const dir = process.env.BLOODBANK_ATTRIBUTION_STATE || join(homedir(), '.n8n', 'bloodbank-attribution');
  const key = createHash('sha256').update(eventId, 'utf8').digest('hex');
  const path = join(dir, `${key}.json`);
  const read = async (): Promise<Record<string, string>> => {
    const pair = JSON.parse(await readFile(path, 'utf8')) as Record<string, unknown>;
    if (pair.eventId !== eventId || typeof pair.project !== 'string' || !pair.project ||
        typeof pair.project_kind !== 'string' || !['project', 'domain', 'agent', 'directory', 'service'].includes(pair.project_kind)) {
      throw new Error('invalid persisted agent attribution');
    }
    // A concurrent writer may have linked this pin but not synced its directory
    // yet. Every reader must make the link durable before allowing publication.
    await syncDirectory(dir);
    return { project: pair.project, project_kind: pair.project_kind };
  };
  await mkdir(dir, { recursive: true, mode: 0o700 });
  // Persist the state directory's own entry, including any mkdir-created parents.
  // Syncing existing ancestors also closes a concurrent mkdir creator's window.
  for (let child = resolve(dir); dirname(child) !== child; child = dirname(child)) {
    await syncDirectory(dirname(child));
  }
  try { return await read(); } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
  }
  const pair = await agentAttribution(agent);
  const temporary = join(dir, `.${key}.${randomUUID()}.tmp`);
  let file;
  try {
    file = await open(temporary, 'wx', 0o600);
    await file.writeFile(JSON.stringify({ eventId, ...pair }), 'utf8');
    await file.sync();
    await file.close();
    file = undefined;
    try { await link(temporary, path); } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
    }
    return await read();
  } finally {
    if (file) await file.close();
    await unlink(temporary).catch(() => undefined);
  }
}
