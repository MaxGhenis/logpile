import { createHash } from "node:crypto";
import { lstatSync, readFileSync, realpathSync } from "node:fs";
import { resolve } from "node:path";
import type Database from "better-sqlite3";

/*
 * Sessions that no page may show. The same list and the same rules as
 * logpile/hidden.py, which explains them; keep the two alike.
 */

const LINE = /^([0-9a-f]{64})(?:\s+\*?-)?$/;
const UUID = /[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/g;
const SHOWN = `
  NOT EXISTS (
    WITH RECURSIVE line(id) AS (
      SELECT own.session_id
      UNION
      SELECT above.session_id
      FROM line
      JOIN main.sessions AS below ON below.session_id = line.id
      JOIN main.sessions AS above
        ON above.session_id IN (below.parent_session_id, below.parent_thread_id)
        OR (
          above.source = below.source
          AND above.username = below.username
          AND above.thread_id = below.parent_thread_id
        )
    )
    SELECT 1
    FROM line
    JOIN main.sessions AS s ON s.session_id = line.id
    WHERE logpile_hidden(
      s.session_id, s.thread_id, s.parent_session_id,
      s.parent_thread_id, s.source_path, s.shared_path
    )
  )`;

export function readHiddenList(dbPath: string): Set<string> {
  const hashes = new Set<string>();
  // Beside the database, and beside the real file if that name is a link.
  for (const path of new Set([resolve(dbPath), realpathSync(dbPath)])) {
    const list = `${path}.hidden`;
    if (!lstatSync(list, { throwIfNoEntry: false })) continue;
    let problem = "can't be read";
    try {
      const lines = readFileSync(list, "utf8")
        .split(/\r\n|\r|\n/)
        .map((line) => line.trim().toLowerCase())
        .filter((line) => line && !line.startsWith("#"));
      const matches = lines.map((line) => LINE.exec(line));
      if (matches.length && matches.every(Boolean)) {
        matches.forEach((match) => hashes.add(match![1]));
        continue;
      }
      problem = matches.length ? "has a line that is no SHA-256" : "is empty";
    } catch {
      // Said below.
    }
    throw new Error(
      `Nothing is shown, because the list of hidden sessions ${problem}: ${list}. ` +
        "Repair the list, or remove it if nothing is to be hidden.",
    );
  }
  return hashes;
}

/** Remember the answers, but no more than 65,536 of them. */
function remembered(answer: (key: string) => boolean) {
  const known = new Map<string, boolean>();
  return (key: string) => {
    let result = known.get(key);
    if (result === undefined) {
      result = answer(key);
      if (known.size >= 65536) known.clear();
      known.set(key, result);
    }
    return result;
  };
}

export function hiddenMatcher(hashes: Set<string>) {
  const nameListed = remembered((name) => {
    const names = [name, ...(name.toLowerCase().match(UUID) ?? [])];
    return [...names, ...names.map((n) => n.toLowerCase())].some(
      (n) => n && hashes.has(createHash("sha256").update(n).digest("hex")),
    );
  });
  const folderListed = remembered((folder) => folder.split("/").some(nameListed));
  return (...values: unknown[]) =>
    values.some((value) => {
      if (!value) return false;
      const path = String(value);
      const cut = path.lastIndexOf("/");
      const name = path.slice(cut + 1);
      return (
        nameListed(name) ||
        nameListed(name.slice(0, Math.max(name.lastIndexOf("."), 0))) ||
        (cut > 0 && folderListed(path.slice(0, cut)))
      );
    })
      ? 1
      : 0;
}

/** Put filtered views in front of the sessions, for this connection only. */
export function hideSessions(db: Database.Database, dbPath: string): void {
  const hashes = readHiddenList(dbPath);
  if (!hashes.size) return;
  db.function("logpile_hidden", { deterministic: true, varargs: true }, hiddenMatcher(hashes));
  for (const name of ["sessions", "session_catalog"]) {
    db.exec(
      `CREATE TEMP VIEW ${name} AS SELECT own.* FROM main.${name} AS own WHERE ${SHOWN}`,
    );
  }
}
