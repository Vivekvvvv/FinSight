export interface ReportCompany {
  symbol: string;
  name: string;
}

export interface ReportCatalogEntry extends ReportCompany {
  years: number[];
}

export interface AnnualFiling {
  year: number;
  title: string;
  published: string;
  url: string;
  page_count: number;
  revenue: {
    page: number;
    current: string;
    prior: string;
    restated: boolean;
    growth_pct: number | null;
  };
}

export interface FilingOverview extends ReportCompany {
  reports: AnnualFiling[];
  prices: { date: string; close: number; ma20: number | null }[];
  price_source: string;
}

export interface RevenueComparison {
  years: number[];
  companies: {
    symbol: string;
    name: string | null;
    reports: (AnnualFiling & { gap_pp: number | null })[];
  }[];
}

export interface FilingHit {
  year: number;
  title: string;
  published: string;
  page: number;
  url: string;
  text: string;
}

export interface ReportSearchPage {
  items: (FilingHit & ReportCompany)[];
  page: number;
  has_next: boolean;
}
