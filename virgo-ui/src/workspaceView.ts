export type WorkspacePage = 'Chat' | 'Dashboards' | 'PortfolioDashboard' | 'Inbox' | 'Integrations' | 'Settings' | 'Profile';
type WorkspaceDestination = WorkspacePage | 'Compare';
export const navigationItems = [
  ['Dashboards', 'Dashboard'], ['Chat', 'Ask Virgo'], ['Compare', 'Portfolio Insights'],
  ['PortfolioDashboard', 'Multi-property dashboard'], ['Inbox', 'Guest Inbox'],
  ['Integrations', 'Integrations'], ['Settings', 'Settings'],
] as const;

type ReportSelection = { hotel: string; date: string };
type PortfolioSelection = { date: string; hotels: string[] | null };

const PAGE_KEY = 'virgo.workspace.page';
const REPORT_KEY = 'virgo.workspace.report';
const PORTFOLIO_REPORT_KEY = 'virgo.workspace.portfolio-report';

function read(key: string) {
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string | null) {
  try {
    if (value === null) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, value);
  } catch {
    // Navigation still works when browser storage is disabled.
  }
}

export function readWorkspacePage(): WorkspaceDestination {
  const page = read(PAGE_KEY);
  return page === 'Profile' ? page : navigationItems.find(([item]) => item === page)?.[0] ?? 'Chat';
}

export function saveWorkspacePage(page: WorkspaceDestination) {
  write(PAGE_KEY, page);
}

export function readReportSelection(): ReportSelection | null {
  try {
    const saved = JSON.parse(read(REPORT_KEY) ?? 'null');
    return typeof saved?.hotel === 'string' && typeof saved?.date === 'string'
      && /^\d{4}-\d{2}-\d{2}$/.test(saved.date) ? saved : null;
  } catch {
    return null;
  }
}

export function saveReportSelection(selection: ReportSelection | null) {
  write(REPORT_KEY, selection === null ? null : JSON.stringify(selection));
}

export function readPortfolioSelection(account: string): PortfolioSelection | null {
  try {
    const saved = JSON.parse(read(PORTFOLIO_REPORT_KEY) ?? 'null');
    if (saved?.account !== account || typeof saved.date !== 'string'
      || !/^\d{4}-\d{2}-\d{2}$/.test(saved.date) || !Number.isFinite(Date.parse(saved.date))) return null;
    const hotels = saved.hotels;
    if (hotels !== null && (!Array.isArray(hotels) || hotels.some(id => typeof id !== 'string'))) return null;
    return { date: saved.date, hotels };
  } catch {
    return null;
  }
}

export function savePortfolioSelection(account: string, selection: PortfolioSelection | null) {
  write(PORTFOLIO_REPORT_KEY, selection === null ? null : JSON.stringify({ account, ...selection }));
}
