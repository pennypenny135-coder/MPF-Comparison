"use client";

import type { Dataset } from "@/types/mpf";
import { parseExcelFile } from "@/lib/excel-parser";

/**
 * Built-in datasets shipped with the app under /data/.
 * Each new reporting period should be added here as a new entry.
 * Keep `id` stable (used as the tab key) and `label` short for the tab bar.
 */
export interface BuiltinDatasetDef {
  id: string;
  label: string;
  fileName: string;
  url: string;
  note?: string;
  /** 預設檢視模式：quarterly 會自動載入所有季度回報期間。 */
  defaultView?: "annual" | "quarterly";
}

export const BUILTIN_DATASETS: BuiltinDatasetDef[] = [
  {
    id: "original-2021-2025",
    label: "原本 (2021–2025 曆年回報)",
    fileName: "original-2021-2025.xlsx",
    url: "/data/original-2021-2025.xlsx",
    note: "原始 Sample 資料，完整 2021–2025 曆年回報。",
  },
  {
    id: "2026",
    label: "2026 年 1–11 月",
    fileName: "2026.xlsx",
    url: "/data/2026.xlsx",
    note: "曆年回報取自積金局官方 Fund Information Table；每季當季回報＝季尾價格 ÷ 上季尾價格 − 1；累積回報＝最新月價格 ÷ 上一年 12 月價格 − 1。",
    defaultView: "quarterly",
  },
];

const cache = new Map<string, Dataset>();

/** Load a built-in dataset by id, fetching and parsing its Excel once, then caching. */
export async function loadBuiltinDataset(id: string): Promise<Dataset | null> {
  const def = BUILTIN_DATASETS.find((d) => d.id === id);
  if (!def) return null;

  const cached = cache.get(id);
  if (cached) return { ...cached };

  try {
    const res = await fetch(def.url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const buf = await res.arrayBuffer();
    const result = await parseExcelFile(buf, def.fileName);
    if (!result.dataset) {
      console.error(`Failed to parse builtin dataset ${id}:`, result.error);
      return null;
    }
    const ds: Dataset = { ...result.dataset, isSample: false, fileName: def.label };
    cache.set(id, ds);
    return { ...ds };
  } catch (e) {
    console.error(`Failed to load builtin dataset ${id}:`, e);
    return null;
  }
}
