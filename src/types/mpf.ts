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
  /** 每月年初至今回報，key 為 "YYYY-MM"（例如 "2026-03"）。可選，只有內建 2026 資料集有。 */
  monthlyYtdReturns?: Record<string, number | null>;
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
  /** 資料集包含的月度 YTD 期間 key 列表（例如 ["2026-01",...,"2026-11"]）。 */
  monthlyYtdKeys?: string[];
}

export interface ReturnPeriod {
  startYear: number;
  endYear: number;
  label: string;
  /** 可選：月度 YTD 期間。存在時用 monthKey 由 monthlyYtdReturns 取值，而非年度回報。 */
  monthKey?: string;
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
export type ViewMode = "annual" | "monthly";
