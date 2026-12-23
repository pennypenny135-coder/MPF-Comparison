export type RawCellValue = string | number | null | undefined;

export interface FundRecord {
  id: string;
  scheme: string;
  fundName: string;
  trustee: string;
  fundType: string;
  launchDate: string | null;
  fundSizeMillion: number | null;
  riskLevel: number | null;
  fer: number | null;
  annualReturns: Record<number, number | null>;
  /** 季度回報，key 為 period key（例如 "2026-Q1"、"2026-CUM"）。可選，只有內建 2026 資料集有。 */
  quarterlyReturns?: Record<string, number | null>;
  sourceRowNumber: number;
}

export interface Dataset {
  fileName: string;
  uploadedAt: string;
  sheetName: string;
  rowCount: number;
  years: number[];
  records: FundRecord[];
  warnings: string[];
  isSample?: boolean;
  /** 資料集包含的季度期間 key 列表（例如 ["2026-Q1",...,"2026-Q4","2026-CUM"]）。 */
  quarterlyKeys?: string[];
  /** 資料實際截至的月份（例如 11 表示截至 11 月）；由表頭「截到11月」／「1-11月回報」推得。 */
  quarterlyCutoffMonth?: number;
}

export interface ReturnPeriod {
  startYear: number;
  endYear: number;
  label: string;
  /** 可選：季度期間。存在時用 quarterKey 由 quarterlyReturns 取值，而非年度回報。 */
  quarterKey?: string;
  /** 是否為「累積回報」欄（截至最新季度）。 */
  isCumulative?: boolean;
}

export interface FundWithReturn extends FundRecord {
  periodReturn: number | null;
  annualizedReturn: number | null;
  availableYears: number[];
  returnsByPeriod: Record<string, number | null>;
}

export interface TrusteeStats {
  trustee: string;
  totalFunds: number;
  eligibleFunds: number;
  topNCount: number;
  topNPercentage: number;
  averagePeriodReturn: number | null;
  medianPeriodReturn: number | null;
  topFundNames: string[];
}

export type SortDirection = "asc" | "desc" | null;

export interface SortState {
  column: string;
  direction: SortDirection;
}

export type ReturnMode = "cumulative" | "annualized";
export type ViewMode = "annual" | "quarterly";
