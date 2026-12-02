import { getMessagesByTool } from "@/lib/db";
import { SOURCE_COLORS, sourceLabel } from "@/lib/sources";

export async function GET(req: Request) {
  const { searchParams } = new URL(req.url);
  let rows;
  try {
    rows = getMessagesByTool(30, searchParams.get("origin") ?? undefined);
  } catch (error) {
    if (error instanceof RangeError) {
      return Response.json({ error: error.message }, { status: 400 });
    }
    throw error;
  }
  const daysSet = [...new Set(rows.map((r) => r.day))].sort();
  const sources = [...new Set(rows.map((r) => r.source))].sort();

  const pivot = new Map<string, Map<string, number>>();
  for (const r of rows) {
    if (!pivot.has(r.day)) pivot.set(r.day, new Map());
    pivot.get(r.day)!.set(r.source, r.msgs);
  }

  const datasets = sources.map((src) => {
    const color = SOURCE_COLORS[src];
    return {
      label: sourceLabel(src),
      data: daysSet.map((d) => pivot.get(d)?.get(src) ?? 0),
      borderColor: color ?? "#aaa",
      backgroundColor: color ? `${color}18` : "#aaa33",
      borderWidth: 2,
      pointRadius: 0,
      tension: 0.35,
      fill: true,
    };
  });

  return Response.json({ labels: daysSet, datasets });
}
