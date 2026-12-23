import type {
  Dataset,
  FundRecord,
  FundWithReturn,
  ReturnPeriod,
  ReturnMode,
  TrusteeStats,
} from "@/types/mpf";

// ─── Cumulative return ────────────────────────────────────────────────────────
export function calculateCumulativeReturn(
  annualReturns: Record<number, number | null>,
  startYear: number,
  endYear: number
): number | null {
  if (startYear > endYear) return null;

  let value = 1;
  let count = 0;

  for (let year = startYear; year <= endYear; year++) {
    const returnValue = annualReturns[year];
    if (
      returnValue === null ||
      returnValue === undefined ||
      !Number.isFinite(returnValue)
    ) {
      return null;
    }
    value *= 1 + returnValue / 100;
    count++;
  }

  return count === 0 ? null : (value - 1) * 100;
}

// ─── Annualized return ────────────────────────────────────────────────────────
export function calculateAnnualizedReturn(
  cumulativeReturn: number | null,
  years: number
): number | null {
  if (cumulativeReturn === null || years <= 0) return null;
  if (cumulativeReturn <= -100) return null;
  const base = 1 + cumulativeReturn / 100;
  if (base <= 0) return null;
  return (Math.pow(base, 1 / years) - 1) * 100;
}

// ─── Partial-year labels ──────────────────────────────────────────────────────
/** 未完成嘅年份要加註實際數據期間。original dataset 只有 2021–2025，不受影響。 */
const PARTIAL_YEAR_SUFFIX: Record<number, string> = { 2026: "(1-11月)" };

export function yearLabel(year: number): string {
  return `${year}${PARTIAL_YEAR_SUFFIX[year] ?? ""}`;
}

// ─── Generate default periods ─────────────────────────────────────────────────
export function generateDefaultPeriods(years: number[]): ReturnPeriod[] {
  if (years.length === 0) return [];

  const sortedYears = [...years].sort((a, b) => a - b);
  const latestYear = sortedYears[sortedYears.length - 1];
  const earliestYear = sortedYears[0];

  const periods: ReturnPeriod[] = [];
  const seen = new Set<string>();

  const addPeriod = (start: number, end: number) => {
    if (start > end) return;
    if (!years.includes(start) || !years.includes(end)) return;
    const key = `${start}-${end}`;
    if (seen.has(key)) return;
    seen.add(key);
    const yearCount = end - start + 1;
    periods.push({
      startYear: start,
      endYear: end,
      label:
        start === end
          ? `${yearLabel(start)} 年`
          : `${yearLabel(start)}–${yearLabel(end)}（${yearCount} 年）`,
    });
  };

  if (earliestYear !== latestYear) {
    addPeriod(earliestYear, latestYear);
  }

  const offsets = [4, 3, 2, 1];
  for (const offset of offsets) {
    const startYear = latestYear - offset;
    if (years.includes(startYear)) {
      addPeriod(startYear, latestYear);
    }
  }

  addPeriod(latestYear, latestYear);

  return periods;
}

// ─── Generate quarterly periods ──────────────────────────────────────────────
/**
 * 由 dataset 的 quarterlyKeys 生成季度期間，每個 key 一個 ReturnPeriod。
 *
 * 截止月份由「已包含的季度數」推算，避免硬編碼：
 *   Q1→3月, Q2→6月, Q3→9月, Q4→12月
 * 若當年只到 Q3（9 月數據），Q4 不會出現，累積欄則標示「截至9月」。
 */
export function generateQuarterlyPeriods(
  quarterKeys: string[],
  cutoffMonth?: number
): ReturnPeriod[] {
  const quarterNums = quarterKeys
    .filter((k) => /-Q\d$/.test(k))
    .map((k) => Number(k.split("-")[1].replace("Q", "")))
    .sort((a, b) => a - b);
  const maxQuarter = quarterNums.length ? quarterNums[quarterNums.length - 1] : 0;
  // 實際截止月份：優先由表頭推得（例如 Q4 只到 11 月），否則用季度推算（Q1=3, Q2=6…）
  const lastMonth = cutoffMonth ?? maxQuarter * 3;

  return quarterKeys.map((key) => {
    const [y, q] = key.split("-");
    const year = Number(y);
    if (q === "CUM") {
      return {
        startYear: year,
        endYear: year,
        quarterKey: key,
        isCumulative: true,
        label: `累積回報 (截至${lastMonth}月)`,
      };
    }
    const qNum = q.replace("Q", "");
    // 該季未足 3 個月時（例：只有 10–11 月）標註實際截止月份
    const quarterEndMonth = Number(qNum) * 3;
    const suffix = quarterEndMonth > lastMonth ? ` (截到${lastMonth}月)` : "";
    return {
      startYear: year,
      endYear: year,
      quarterKey: key,
      label: `${year} Q${qNum}${suffix}`,
    };
  });
}

// ─── Build period label ───────────────────────────────────────────────────────
export function buildPeriodLabel(startYear: number, endYear: number): string {
  if (startYear === endYear) return `${yearLabel(startYear)} 年`;
  const yearCount = endYear - startYear + 1;
  return `${yearLabel(startYear)}–${yearLabel(endYear)}（${yearCount} 年）`;
}

export function periodKey(period: ReturnPeriod): string {
  if (period.quarterKey) return `Q:${period.quarterKey}`;
  return `${period.startYear}-${period.endYear}`;
}

// ─── Enrich funds with returns (single period, kept for compatibility) ────────
export function enrichFundsWithReturns(
  records: FundRecord[],
  period: ReturnPeriod,
  mode: ReturnMode
): FundWithReturn[] {
  return enrichFundsWithMultiPeriodReturns(records, [period], mode).map((fund) => ({
    ...fund,
    periodReturn: fund.returnsByPeriod[periodKey(period)] ?? null,
  }));
}

// ─── Enrich funds with returns across multiple periods ────────────────────────
export function enrichFundsWithMultiPeriodReturns(
  records: FundRecord[],
  periods: ReturnPeriod[],
  mode: ReturnMode
): FundWithReturn[] {
  const primaryPeriod = periods[0];

  return records.map((record) => {
    const availableYears = Object.keys(record.annualReturns)
      .map(Number)
      .filter((y) => record.annualReturns[y] !== null);

    const returnsByPeriod: Record<string, number | null> = {};

    for (const period of periods) {
      if (period.quarterKey) {
        // 季度回報：直接由 quarterlyReturns 取值，不再計年化
        const val = record.quarterlyReturns?.[period.quarterKey] ?? null;
        returnsByPeriod[periodKey(period)] = val;
        continue;
      }
      const years = period.endYear - period.startYear + 1;
      const cumReturn = calculateCumulativeReturn(
        record.annualReturns,
        period.startYear,
        period.endYear
      );
      const annualizedReturn =
        cumReturn !== null ? calculateAnnualizedReturn(cumReturn, years) : null;
      returnsByPeriod[periodKey(period)] =
        mode === "annualized" ? annualizedReturn : cumReturn;
    }

    let primaryCumReturn: number | null = null;
    let primaryAnnualizedReturn: number | null = null;
    if (primaryPeriod) {
      if (primaryPeriod.quarterKey) {
        primaryCumReturn = record.quarterlyReturns?.[primaryPeriod.quarterKey] ?? null;
      } else {
        const years = primaryPeriod.endYear - primaryPeriod.startYear + 1;
        primaryCumReturn = calculateCumulativeReturn(
          record.annualReturns,
          primaryPeriod.startYear,
          primaryPeriod.endYear
        );
        primaryAnnualizedReturn =
          primaryCumReturn !== null
            ? calculateAnnualizedReturn(primaryCumReturn, years)
            : null;
      }
    }

    const periodReturn =
      mode === "annualized" ? primaryAnnualizedReturn : primaryCumReturn;

    return {
      ...record,
      periodReturn,
      annualizedReturn: primaryAnnualizedReturn,
      availableYears,
      returnsByPeriod,
    };
  });
}

// ─── Compute trustee stats ────────────────────────────────────────────────────
export function computeTrusteeStats(
  funds: FundWithReturn[],
  topN: number
): TrusteeStats[] {
  const eligible = funds.filter(
    (f) => f.periodReturn !== null && Number.isFinite(f.periodReturn)
  );

  const sorted = [...eligible].sort(
    (a, b) => (b.periodReturn ?? -Infinity) - (a.periodReturn ?? -Infinity)
  );

  const topFunds = sorted.slice(0, topN);

  const trusteeMap = new Map<
    string,
    { total: number; eligible: number; topFunds: FundWithReturn[] }
  >();

  for (const f of funds) {
    const existing = trusteeMap.get(f.trustee) ?? {
      total: 0,
      eligible: 0,
      topFunds: [],
    };
    existing.total++;
    trusteeMap.set(f.trustee, existing);
  }

  for (const f of eligible) {
    const existing = trusteeMap.get(f.trustee);
    if (existing) existing.eligible++;
  }

  for (const f of topFunds) {
    const existing = trusteeMap.get(f.trustee);
    if (existing) existing.topFunds.push(f);
  }

  const stats: TrusteeStats[] = [];

  for (const [trustee, data] of trusteeMap.entries()) {
    if (data.topFunds.length === 0 && data.total === 0) continue;

    const topReturns = data.topFunds
      .map((f) => f.periodReturn)
      .filter((r): r is number => r !== null && Number.isFinite(r));

    const avgReturn =
      topReturns.length > 0
        ? topReturns.reduce((a, b) => a + b, 0) / topReturns.length
        : null;

    const medianReturn =
      topReturns.length > 0 ? computeMedian(topReturns) : null;

    stats.push({
      trustee,
      totalFunds: data.total,
      eligibleFunds: data.eligible,
      topNCount: data.topFunds.length,
      topNPercentage:
        topN > 0 ? (data.topFunds.length / Math.min(topN, eligible.length)) * 100 : 0,
      averagePeriodReturn: avgReturn,
      medianPeriodReturn: medianReturn,
      topFundNames: data.topFunds.slice(0, 5).map((f) => f.fundName),
    });
  }

  return stats.sort((a, b) => {
    if (b.topNCount !== a.topNCount) return b.topNCount - a.topNCount;
    const aAvg = a.averagePeriodReturn ?? -Infinity;
    const bAvg = b.averagePeriodReturn ?? -Infinity;
    return bAvg - aAvg;
  });
}

function computeMedian(values: number[]): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 0) {
    return (sorted[mid - 1] + sorted[mid]) / 2;
  }
  return sorted[mid];
}

// ─── Dataset utilities ────────────────────────────────────────────────────────
export function getDatasetYearRange(dataset: Dataset): string {
  if (dataset.years.length === 0) return "無年份資料";
  const sorted = [...dataset.years].sort((a, b) => a - b);
  if (sorted.length === 1) return `${sorted[0]}`;
  return `${sorted[0]}–${sorted[sorted.length - 1]}`;
}

export function getUniqueTrustees(dataset: Dataset): string[] {
  const set = new Set<string>();
  for (const r of dataset.records) {
    if (r.trustee) set.add(r.trustee);
  }
  return [...set].sort();
}

export function getUniqueFundTypes(dataset: Dataset): string[] {
  const set = new Set<string>();
  for (const r of dataset.records) {
    if (r.fundType) set.add(r.fundType);
  }
  return [...set].sort();
}

export function getUniqueRiskLevels(dataset: Dataset): number[] {
  const set = new Set<number>();
  for (const r of dataset.records) {
    if (r.riskLevel !== null) set.add(r.riskLevel);
  }
  return [...set].sort((a, b) => a - b);
}
