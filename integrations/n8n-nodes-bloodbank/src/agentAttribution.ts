import { spawn } from 'node:child_process';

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
