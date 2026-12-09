/** Shared TypeScript shapes matching stock_cycle_tracker/ui/bridge.py. */

export type User = {
  id: number;
  username: string;
  displayName: string;
  email: string;
  avatarId: string;
  avatarName: string;
  avatarRole: string;
  avatarColor: string;
};

export type Avatar = {
  id: string;
  name: string;
  role: string;
  color: string;
};

export type Watchlist = {
  id: number;
  name: string;
  isPrimary: boolean;
};

export type Analysis = {
  cycleId: number | null;
  symbol: string;
  company: string;
  cycleNumber: number;
  watchlistId: number | null;
  watchlistName: string;
  researchDate: string;
  researchDateIso: string;
  resolvedDate: string;
  resolvedDateIso: string;
  recurringDate: string;
  calculationDate: string;
  referenceHigh: string;
  referenceHighNum: number;
  referenceLow: string;
  referenceLowNum: number;
  currentPrice: string;
  currentPriceNum: number;
  priceType: "LIVE" | "CLOSE";
  change: number;
  bucket: string;
  exchange: string;
  cycleStart: string;
  cycleEnd: string;
  status: string;
  lastTouchedDate: string;
  lastTouchedDateIso: string | null;
  daysSinceTouch: number | null;
  refHighRetested: boolean;
};

export type Bootstrap = {
  user: User | null;
  demoEnabled: boolean;
  googleEnabled: boolean;
  avatars: Avatar[];
  watchlists?: Watchlist[];
  activeWatchlistId?: number | null;
  analyses?: Analysis[];
};

export type Cycle = {
  id: number;
  number: number;
  watchlistId: number | null;
  watchlistName: string;
  referenceDate: string;
  recurring: string;
};

export type Stock = {
  id: number;
  symbol: string;
  company: string;
  exchange: string;
  cycles: Cycle[];
};

export type ResolvedDate = {
  valid: boolean;
  error?: string;
  selected?: string;
  anchor?: string;
  resolved?: string;
  rolled?: boolean;
};

export type Bar = {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  dma20?: number | null;
  dma50?: number | null;
  dma200?: number | null;
};

export type ValuationPoint = {
  date: string;
  value: number;
};

export type ChartValuation = {
  marketCapCr: number | null;
  currentPE: number | null;
  currentMcapSales: number | null;
  medianPE: number | null;
  medianMcapSales: number | null;
  peSeries: ValuationPoint[];
  mcapSalesSeries: ValuationPoint[];
  note?: string;
};

export type ChartData = {
  symbol: string;
  company: string;
  exchange: string;
  currentPrice: string;
  priceType: "LIVE" | "CLOSE";
  analyses: Analysis[];
  series: Bar[];
  valuation?: ChartValuation;
};

export type AlertRule = {
  id: number;
  symbol: string;
  cycleNumber: number;
  condition: string;
  threshold: number;
  targetBucket: string | null;
  enabled: boolean;
};

export type AlertEvent = {
  alertId: number;
  symbol: string;
  cycleNumber: number;
  summary: string;
  value: string;
};

export type AlertsData = {
  rules: AlertRule[];
  triggered: AlertEvent[];
};

export type ImportPreview = {
  total: number;
  valid: { stock: string; company: string; referenceDate: string; watchlist: string }[];
  validCount: number;
  invalidCount: number;
  errors: string[];
};

export type SearchResult = { symbol: string; company: string; exchange: string };
export type Page = "dashboard" | "cycles" | "excel" | "alerts" | "chart";
