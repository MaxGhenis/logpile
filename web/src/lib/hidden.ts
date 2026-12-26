import { createHash } from "node:crypto";
import { readFileSync, realpathSync } from "node:fs";
import type Database from "better-sqlite3";

/*
 * Sessions that no page may show. The same list and the same rules as
 * logpile/hidden.py, which explains them; keep the two alike.
 */

const COLUMNS = [
  "session_id",
  "thread_id",
  "parent_session_id",
  "parent_thread_id",
  "source_path",
  "shared_path",
];
const UUID = /[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/g;

export function readHiddenList(dbPath: string): Set<string> {
  let text: string;
  try {
    text = readFileSync(`${realpathSync(dbPath)}.hidden`, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return new Set();
    throw new Error("The list of hidden sessions can't be read, so nothing is shown.");
  }
  const hashes = text
    .split("\n")
    .map((line) => line.trim().toLowerCase())
    .filter((line) => line && !line.startsWith("#"));
  if (!hashes.every((line) => /^[0-9a-f]{64}$/.test(line))) {
    throw new Error(
      "The list of hidden sessions has a line that is no SHA-256, so nothing is shown.",
    );
  }
  return new Set(hashes);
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
  const nameListed = remembered((name) =>
    [name, name.split(".")[0], ...(name.match(UUID) ?? [])].some(
      (n) => n && hashes.has(createHash("sha256").update(n).digest("hex")),
    ),
  );
  const folderListed = remembered((folder) => folder.split("/").some(nameListed));
  return (...values: unknown[]) =>
    values.some((value) => {
      if (!value) return false;
      const path = String(value).toLowerCase();
      const cut = path.lastIndexOf("/");
      return nameListed(path.slice(cut + 1)) || (cut > 0 && folderListed(path.slice(0, cut)));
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
      `CREATE TEMP VIEW ${name} AS SELECT * FROM main.${name} WHERE NOT logpile_hidden(${COLUMNS.join(", ")})`,
    );
  }
}
