// Agent sources a session can come from, with their display labels and
// colours. Antigravity sessions are stored as Codex-format rollouts, so they
// render with the Codex transcript parser.
export type SessionSource = "claudecode" | "codex" | "antigravity";

const SOURCE_LABELS: Record<string, string> = {
  claudecode: "CC",
  codex: "Codex",
  antigravity: "Antigravity",
};

export const SOURCE_COLORS: Record<string, string> = {
  claudecode: "#f59e0b",
  codex: "#60a5fa",
  antigravity: "#a78bfa",
};

const SOURCE_BADGE_CLASSES: Record<string, string> = {
  claudecode: "bg-lp-amber/10 text-lp-amber border-lp-amber/25",
  codex: "bg-lp-blue/10 text-lp-blue border-lp-blue/25",
  antigravity: "bg-lp-violet/10 text-lp-violet border-lp-violet/25",
};

export function sourceLabel(source: string): string {
  return SOURCE_LABELS[source] ?? source;
}

export function sourceBadgeClasses(source: string): string {
  return SOURCE_BADGE_CLASSES[source] ?? SOURCE_BADGE_CLASSES.codex;
}
