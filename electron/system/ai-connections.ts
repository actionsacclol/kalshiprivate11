/**
 * Our own note of which AI app holds an entry of ours, so the connect screen can
 * say "connected" or "out of date" without opening another app's file.
 *
 * The note never holds the token: `mark` is a hash of the whole entry (a 256-bit
 * token is in it, so it cannot be turned back). When the port, the token, the
 * agent's name or our own path changes, the entry the backend builds now has
 * another mark, and that is all "out of date" means.
 */
import { createHash } from 'node:crypto';
import { readFileSync, renameSync, writeFileSync } from 'node:fs';
import { AI_APPS, appsBehind, type AiAppId, type AiAppState } from '../../shared/aiApps';

export interface Note { server: string; mark: string; addedAt: number; seenAt: number | null }

export const markOf = (entry: string): string => createHash('sha256').update(entry).digest('hex').slice(0, 16);

/** "Seen" is written at most this often: a busy agent calls many times a minute. */
const SEEN_EVERY_MS = 60_000;

export class AiConnections {
  private notes: Record<string, Note> = {};

  constructor(private readonly file: string) {
    try {
      const raw: unknown = JSON.parse(readFileSync(file, 'utf-8'));
      if (raw && typeof raw === 'object' && !Array.isArray(raw)) this.notes = raw as Record<string, Note>;
    } catch { /* first run, or unreadable: every app shows Connect again */ }
  }

  get(app: AiAppId, agentId: string): Note | null {
    return this.notes[`${app}|${agentId}`] ?? null;
  }

  added(app: AiAppId, agentId: string, server: string, entry: string, now = Date.now()): void {
    this.notes[`${app}|${agentId}`] = { server, mark: markOf(entry), addedAt: now, seenAt: null };
    this.save();
  }

  removed(app: AiAppId, agentId: string): void {
    delete this.notes[`${app}|${agentId}`];
    this.save();
  }

  /** A client connected or called as this agent. Returns the app when there is no
   *  note for it: added by hand, or by a version that kept none. */
  seen(client: unknown, agentId: unknown, now = Date.now()): AiAppId | null {
    if (typeof client !== 'string' || typeof agentId !== 'string') return null;
    const apps = appsBehind(
      client, AI_APPS.map((a) => a.id).filter((id) => this.get(id, agentId)?.seenAt === null),
      (id) => this.get(id, agentId) !== null);
    let stamped = false;
    for (const app of apps) {
      const note = this.get(app, agentId);
      if (!note) return app;
      if (!note.seenAt || now - note.seenAt >= SEEN_EVERY_MS) {
        note.seenAt = now;
        stamped = true;
      }
    }
    if (stamped) this.save();
    return null;
  }

  private save(): void {
    try {
      writeFileSync(`${this.file}.tmp`, JSON.stringify(this.notes, null, 1), { encoding: 'utf-8', mode: 0o600 });
      renameSync(`${this.file}.tmp`, this.file);
    } catch { /* the screen forgets, nothing else breaks */ }
  }

  /** Every app for one agent. `entryNow` asks the backend what the entry would be today. */
  async list(agentId: string, isFound: (app: AiAppId) => boolean, entryNow: (app: AiAppId) => Promise<string>): Promise<AiAppState[]> {
    return Promise.all(AI_APPS.map(async ({ id }): Promise<AiAppState> => {
      const note = this.get(id, agentId);
      return {
        id, found: isFound(id),
        entry: !note ? 'none' : markOf(await entryNow(id)) === note.mark ? 'current' : 'stale',
        addedAt: note?.addedAt ?? null, seenAt: note?.seenAt ?? null,
      };
    }));
  }
}
