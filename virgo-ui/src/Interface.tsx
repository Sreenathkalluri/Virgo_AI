import { ProfileView, SettingsView, profileInitials } from './AccountViews';
import type { AccountProfile } from './AccountViews';
import type { WorkspacePage } from './workspaceView';
import ReportDatePicker from './ReportDatePicker';
import PortfolioDashboard from './PortfolioDashboard';
import PortfolioPropertyPicker from './PortfolioPropertyPicker';
import PmsStatusNotice from './PmsStatusNotice';
import AnswerContent from './AnswerContent';
import AnimatedNumber from './AnimatedNumber';
import OccupancyPacing from './OccupancyPacing';
import type { PacingReport } from './OccupancyPacing';
import WorkspaceNavigation, { Brand, NavigationIcon, VirgoMark } from './WorkspaceNavigation';
import { navigationItems, readReportSelection, readWorkspacePage, savePortfolioSelection, saveReportSelection, saveWorkspacePage } from './workspaceView';
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import type { CSSProperties, FormEvent, ReactNode } from 'react';

import type { Conversation, ConversationSummary, Message, SavedChatReply } from './chatHistory';
import { watchDashboard } from './dashboardLive';

const RESPONSE_FEEDBACK_MS = 400;
function dashboardInterval(value: string | undefined, fallback: number): number {
  const milliseconds = Number(value ?? fallback);
  return Number.isSafeInteger(milliseconds) && milliseconds >= 1000 && milliseconds <= 3_600_000
    ? milliseconds : fallback;
}

const DASHBOARD_REFRESH_MS = dashboardInterval(import.meta.env.VITE_DASHBOARD_REFRESH_MS, 30_000);
const DASHBOARD_LIVE_CHECK_MS = dashboardInterval(import.meta.env.VITE_DASHBOARD_LIVE_CHECK_MS, 300_000);
const messageTime = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
const mobileLayout = window.matchMedia('(max-width: 800px)');
const isMobileLayout = () => mobileLayout.matches;
function subscribeToMobileLayout(onChange: () => void) {
  mobileLayout.addEventListener('change', onChange);
  return () => mobileLayout.removeEventListener('change', onChange);
}

function useSlowResponse(pending: boolean) {
  const [slow, setSlow] = useState(false);
  useLayoutEffect(() => {
    setSlow(false);
    if (!pending) return;
    const timer = window.setTimeout(() => setSlow(true), RESPONSE_FEEDBACK_MS);
    return () => window.clearTimeout(timer);
  }, [pending]);
  return pending && slow;
}

type MewsCategory = {
  id: string;
  name: string;
  occupied: number | null;
  usable: number | null;
  confirmed: number | null;
  out_of_order: number | null;
  trend: { date: string; occupied: number | null; usable: number | null; out_of_order: number | null; confirmed: number | null }[];
};

type MewsMetrics = {
  report_date: string;
  timezone: string | null;
  movement_trend: { date: string; arrivals: number | null; departures: number | null }[];
  movements: { arrivals: { reservations: number; guests: number | null }; departures: { reservations: number; guests: number | null } } | null;
  availability: { groups: { type: string; categories: MewsCategory[] }[]; category_count: number; expected_category_count: number } | null;
};

export type DatasetStatus = { available?: boolean; fresh?: boolean; complete?: boolean; reconciled_at?: string; polled_through?: string; summary_published_at?: string; error?: string; source?: string };
type DashboardSyncStatus = { syncingDatasets?: string[] };
type DashboardFinance = { totals?: Record<string, string> | null; roomRevenue?: Record<string, string> | null; basis?: string; count?: number; status: DatasetStatus };
type OperationalOccupancy = {
  housekeeping_occupied_rooms?: number | null;
  housekeeping_rooms_reported?: number;
  configured_rooms?: number;
  checked_in_reservations?: number;
  guests_on_checked_in_reservations?: number | null;
  past_checkout_reservations?: number;
  data?: DatasetStatus;
  error?: string;
};
type CloudbedsDashboard = {
  status: DatasetStatus;
  metrics?: Partial<Record<(typeof cloudbedsMetricGroups)[number]['rows'][number][0], number | null>> & {
    roomBlocks?: Record<string, number | null>;
  };
};
type RoomInventory = DatasetStatus & {
  record_count?: number;
  active_rooms_reported?: number;
  configured_physical_rooms?: number | null;
  data?: DatasetStatus;
};
type AvailabilitySyncStatus = 'ready' | 'queued' | 'rate_limited' | 'failed' | 'unavailable';
const availabilitySyncLabels: Record<AvailabilitySyncStatus | 'requesting', string> = {
  ready: 'Availability is up to date for the selected night.',
  queued: 'Availability sync is queued.',
  rate_limited: 'Mews is limiting requests. Availability sync will retry.',
  failed: 'Could not sync availability. Try again shortly.',
  unavailable: 'Mews availability is unavailable for the selected night.',
  requesting: 'Requesting availability for the selected night…',
};
export type Integration = {
  display_name: string;
  resources: string[];
  capabilities: {
    availability_sync: boolean;
    booked_night_lookup: boolean;
    provider_daily_report: boolean;
    operational_occupancy: boolean;
  };
};
export type Dashboard = DashboardSyncStatus & { billActivity?: { count: number | null; byStatus: Record<string, number>; status: DatasetStatus }; integration?: Integration; date?: string; liveUpdates?: boolean; availabilitySync?: AvailabilitySyncStatus; retrievalMs?: Partial<Record<string, number>>; occupancyScope?: string; occupancyBasis?: string; operationalOccupancy?: OperationalOccupancy; cloudbedsDashboard?: CloudbedsDashboard; bookingActivity?: { count: number | null; createdCount?: number | null; modifiedCount?: number | null; status: DatasetStatus }; roomInventory?: RoomInventory | null; isFuture?: boolean; reportingToday?: string; reportingTimeZone?: string; reservationActivity?: { status?: DatasetStatus; total: number | null; byStatus: Record<string, number>; averageStayNights: number | null }; financial?: Record<string, DashboardFinance>; dataStatus?: Record<string, DatasetStatus>; provider?: string; report_type?: 'daily_reservations'; mews_metrics?: MewsMetrics; kpis: Record<string, number | null>; arrivalsToday: number | null; departuresToday: number | null; activity: Record<string, number | null>; roomBlocks: Record<string, number | null> };

function dashboardSectionStatuses(data: Dashboard) {
  return [
    ['Cloudbeds daily report', data.cloudbedsDashboard?.status],
    ['reservations', data.reservationActivity?.status],
    ['bookings', data.bookingActivity?.status],
    ['room inventory', data.roomInventory?.data ?? data.roomInventory],
    ['occupancy', data.dataStatus?.occupancy],
    ['operational occupancy', data.operationalOccupancy?.data
      ?? (data.operationalOccupancy ? { available: false, error: data.operationalOccupancy.error } : undefined)],
    ['revenue', data.financial?.revenue?.status],
    ['payments', data.financial?.payments?.status],
  ] as const;
}

function dashboardPendingSections(data: Dashboard) {
  return dashboardSectionStatuses(data)
    .filter(([, status]) => status?.error === 'cache_warming' || status?.error === 'event_refresh_pending' || status?.error === 'summary_refresh_pending' || status?.error === 'financial_history_warming' || status?.error === 'provider_rate_limited')
    .map(([section]) => section);
}

function refreshStatus(status: DatasetStatus) {
  const asOf = status.polled_through ?? status.reconciled_at ?? status.summary_published_at;
  if (!asOf) return status.error?.replaceAll('_', ' ') ?? 'Data unavailable';
  const time = new Date(asOf).toLocaleString();
  if (status.source === 'daily_history') return `Archived ${time}`;
  if (status.fresh && status.complete) return `Synced ${time}`;
  const reason = status.error === 'provider_rate_limited' ? 'provider rate limit'
    : status.error && !['cache_warming', 'event_refresh_pending', 'summary_refresh_pending'].includes(status.error)
      ? 'refresh failed, retrying'
      : 'refresh pending';
  return `Saved at ${time} (${reason})`;
}

const pendingListFormat = new Intl.ListFormat('en', { style: 'long', type: 'conjunction' });
const chatHistoryDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
const suggestions = [
  "Why is revenue down this week when occupancy hasn't moved?",
  "Which of today's arrivals might not have a room ready?",
  "How are cancellations looking for Saturday?",
  "What are we owed, and how old is it?",
  "What are guests complaining about this week?",
];
type ChartItem = { label: string; value: number | null | undefined; tone?: string };
const numberFormat = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 });
function displayNumber(value: number | null | undefined) {
  return value == null || !Number.isFinite(value) ? 'Unavailable' : numberFormat.format(value);
}

function RetrievalTime({ milliseconds }: { milliseconds?: number }) {
  if (milliseconds == null || !Number.isFinite(milliseconds) || milliseconds < 0) return null;
  const elapsed = milliseconds < 1 ? '<1 ms' : milliseconds < 1000
    ? `${Math.round(milliseconds)} ms`
    : `${numberFormat.format(milliseconds / 1000)} s`;
  return <span className="retrieval-time" title="Backend data retrieval time">
    Retrieved in {elapsed}
  </span>;
}

function OperationalOccupancyPanel({ report, retrievalMs }: { report: OperationalOccupancy; retrievalMs?: number }) {
  return <section className="panel">
    <div className="panel-heading"><div><h2>Operational occupancy</h2><p>Today at the property</p></div>
      {report.data && <RetrievalTime milliseconds={retrievalMs}/>}
    </div>
    {report.data ? <>
      <dl className="operational-occupancy">
        <div><dt>Rooms marked occupied by housekeeping</dt><dd>{displayNumber(report.housekeeping_occupied_rooms)}</dd></div>
        <div><dt>Guests on checked-in reservations</dt><dd>{displayNumber(report.guests_on_checked_in_reservations)}</dd></div>
        <div><dt>Checked-in reservations</dt><dd>{displayNumber(report.checked_in_reservations)}</dd></div>
        <div><dt>Still checked in past scheduled checkout</dt><dd>{displayNumber(report.past_checkout_reservations)}</dd></div>
      </dl>
      {report.housekeeping_occupied_rooms == null && <p className="panel-footnote">Housekeeping reported occupancy for {report.housekeeping_rooms_reported} of {report.configured_rooms} configured rooms.</p>}
      {!report.data.fresh && <p className="panel-footnote">Showing the last saved reconciliation. Current room occupancy needs verification.</p>}
    </> : <p className="panel-footnote">{report.error === 'cache_warming' ? 'Waiting for the first occupancy sync.' : 'Operational occupancy is unavailable.'}</p>}
  </section>;
}
function RecordBars({ items, label }: { items: ChartItem[]; label: string }) {
  const maximum = Math.max(1, ...items.map(item => typeof item.value === 'number' && Number.isFinite(item.value) ? Math.max(0, item.value) : 0));
  return <div className="record-bars" role="group" aria-label={label}>
    {items.map(item => <div className={`bar-item${item.tone ? ` bar-${item.tone}` : ''}`} key={item.label}>
      <div className="bar-label"><span>{item.label}</span><strong>{typeof item.value === 'number' && Number.isFinite(item.value) ? <AnimatedNumber value={item.value} format={displayNumber}/> : displayNumber(item.value)}</strong></div>
      <div className="bar-rail" aria-hidden="true"><span style={{ width: `${typeof item.value === 'number' && Number.isFinite(item.value) ? Math.max(0, item.value) / maximum * 100 : 0}%` }}/></div>
    </div>)}
  </div>;
}
function OccupancyGauge({ value }: { value: number | null | undefined }) {
  const valid = typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100;
  return <div className="occupancy-gauge">
    <svg viewBox="0 0 160 160" aria-hidden="true"><circle className="gauge-track" cx="80" cy="80" r="64"/><circle className="gauge-value" cx="80" cy="80" r="64" pathLength="100" strokeDasharray={`${valid ? value : 0} 100`} transform="rotate(-90 80 80)"/></svg>
    <div><strong>{valid ? `${displayNumber(value)}%` : 'Unavailable'}</strong><span>Occupancy</span></div>
  </div>;
}
type MetricKind = 'occupancy' | 'booked' | 'unbooked' | 'bookings' | 'rooms' | 'guests' | 'arrivals' | 'departures' | 'blocked' | 'money';
const metricPaths: Record<MetricKind, string> = {
  occupancy: 'M3 19a9 9 0 1 1 18 0H3Zm9-3 4-5M5.5 13l1.5 1m5-4V8m5 6 1.5-1',
  booked: 'M3 18v-6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v6M3 15h18M5 10V6h14v4M8 7h3m2 0h3',
  unbooked: 'M5 21h14M7 21V4h10v17m-4-8h1',
  bookings: 'M4 6h16v14H4zM4 10h16M8 4v4m8-4v4m-4 4v6m-3-3h6',
  rooms: 'M4 21V4h16v17M2 21h20M9 21v-5h6v5M8 8h2m4 0h2M8 12h2m4 0h2',
  guests: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2m20 0v-2a4 4 0 0 0-3-3.87M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm7-7.87a4 4 0 0 1 0 7.75',
  arrivals: 'M12 3v13m-6-6 6 6 6-6M5 21h14',
  departures: 'M12 16V3m-6 6 6-6 6 6M5 21h14',
  money: 'M20 8V5H4v15h16v-4m1 0h-6V8h6z',
  blocked: 'M7 10V7a5 5 0 0 1 10 0v3M5 10h14v11H5V10Zm7 5v2',
};
function MetricCard({ label, value, detail, kind, suffix = '', retrievalMs, source, totals, secondaryDetail }: {
  label: string; value: number | string | null | undefined; detail?: string; kind: MetricKind;
  suffix?: string; retrievalMs?: number; source?: string; totals?: Record<string, string> | null; secondaryDetail?: string;
}) {
  const amounts = Object.entries(totals ?? {});
  const unavailable = !amounts.length && (value == null || (typeof value === 'number' && !Number.isFinite(value)));
  return <article className="metric-card" data-kind={kind}>
    <div className="metric-heading"><span className="metric-label">{label}</span>
      <span className="metric-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={metricPaths[kind]}/></svg></span>
    </div>
    {amounts.length ? <strong className="metric-amounts">
      {amounts.map(([currency, amount]) => {
        const number = Number(amount);
        const formatter = new Intl.NumberFormat(undefined, { style: 'currency', currency });
        return <span className="metric-amount" key={currency} style={{ '--amount-length': formatter.format(number).length } as CSSProperties}>
          <AnimatedNumber value={number} format={formatter.format}/>
        </span>;
      })}
    </strong> : <strong className={unavailable ? 'metric-unavailable' : ''}>
      {typeof value === 'number' && !unavailable
        ? <AnimatedNumber value={value} format={amount => displayNumber(amount) + suffix}/>
        : typeof value === 'string' ? value : 'Unavailable'}
    </strong>}
    {detail && <small>{detail}</small>}
    {secondaryDetail && <small>{secondaryDetail}</small>}
    {source && <small className="metric-source">{source}</small>}
    {!unavailable && <RetrievalTime milliseconds={retrievalMs}/>}
  </article>;
}

function DashboardSkeleton({ provider }: { provider: string }) {
  const showMetrics = provider !== 'Mews';

  return <div className="dashboard-skeleton">
    <span className="sr-only" role="status">Loading the selected report.</span>
    <div aria-hidden="true">
      {showMetrics && <div className="metric-grid">
        {['occupancy', 'booked', 'unbooked', 'money', 'arrivals', 'departures'].map(kind => <div className="metric-card" key={kind}>
          <div className="metric-heading">
            <span className="skeleton-line dashboard-placeholder-label"/>
            <span className="metric-icon"/>
          </div>
          <span className="skeleton-line dashboard-placeholder-value"/>
          <span className="skeleton-line dashboard-placeholder-label"/>
        </div>)}
      </div>}
      <div className={showMetrics ? 'dashboard-grid' : undefined}>
        <div className="panel dashboard-placeholder-panel">
          <span className="skeleton-line dashboard-placeholder-title"/>
          <div className="record-bars">
            {['first', 'second', 'third'].map(row => <span className="skeleton-line" key={row}/>)}
          </div>
        </div>
        {showMetrics && <div className="panel dashboard-placeholder-panel">
          <span className="skeleton-line dashboard-placeholder-title"/>
          <div className="dashboard-placeholder-ring"/>
        </div>}
      </div>
    </div>
  </div>;
}

const mewsTrendDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });

type MewsChartPoint = { date: string; first: number | null; second: number | null };

function MewsTrend({ points, labels }: { points: MewsChartPoint[]; labels: readonly [string, string] }) {
  if (!points.some(point => point.first !== null || point.second !== null)) {
    return <p className="muted">No data for this period.</p>;
  }
  const max = Math.max(1, ...points.flatMap(point => [point.first ?? 0, point.second ?? 0]));
  return <>
    <div className="mews-trend-legend"><span>{labels[0]}</span><span>{labels[1]}</span></div>
    <ul className="mews-trend">
      {points.map(point => <li key={point.date}>
        <div className="mews-trend-bars">
          {[point.first, point.second].map((value, series) => <div className="mews-trend-slot" key={labels[series]}>
            <span className="sr-only">{labels[series]} {displayNumber(value)}.</span>
            <span aria-hidden="true" className="mews-trend-bar" data-missing={value === null}
              style={{ height: value == null ? '2px' : `max(2px, ${value / max * 100}%)` }}
              title={`${labels[series]}: ${displayNumber(value)}`}>
              {value != null && <span>{displayNumber(value)}</span>}
            </span>
          </div>)}
        </div>
        <time dateTime={point.date}>{mewsTrendDate.format(new Date(point.date + 'T00:00:00Z'))}</time>
      </li>)}
    </ul>
  </>;
}

function MewsDashboard({ metrics, source }: { metrics?: MewsMetrics; source: string }) {
  const [categoryType, setCategoryType] = useState('');
  const [search, setSearch] = useState('');
  const [trendCategory, setTrendCategory] = useState('');
  const availability = metrics?.availability;
  const groups = (availability?.groups ?? [])
    .filter(group => !categoryType || group.type === categoryType)
    .map(group => ({
      ...group,
      categories: group.categories.filter(category => category.name.toLowerCase().includes(search.trim().toLowerCase())),
    }))
    .filter(group => group.categories.length > 0);
  const movements = metrics?.movements;
  const movementDays = (metrics?.movement_trend ?? []).map(day => ({ date: day.date, first: day.arrivals, second: day.departures }));
  const categories = (availability?.groups ?? []).flatMap(group =>
    group.categories.map(category => ({ ...category, type: group.type }))
  );
  const selected = categories.find(category => category.id === trendCategory) ??
    categories.reduce<(typeof categories)[number] | undefined>((top, category) =>
      !top || (category.confirmed ?? -1) > (top.confirmed ?? -1) ? category : top, undefined);
  const hasBlockData = categories.some(category => category.out_of_order !== null);
  const blockedCategories = hasBlockData ? categories.filter(category => (category.out_of_order ?? 0) > 0).length : null;

  return <div className="mews-dashboard">
    <div className="metric-grid">
      <MetricCard source={source} kind="arrivals" label="Scheduled arrivals" value={movements?.arrivals.reservations}
        detail={movements?.arrivals.guests == null ? 'Guest count unavailable' : `${displayNumber(movements.arrivals.guests)} guests`}/>
      <MetricCard source={source} kind="departures" label="Scheduled departures" value={movements?.departures.reservations}
        detail={movements?.departures.guests == null ? 'Guest count unavailable' : `${displayNumber(movements.departures.guests)} guests`}/>
      <MetricCard source={source} kind="rooms" label="Categories reporting" value={availability?.category_count}
        detail={availability?.expected_category_count ? `Of ${availability.expected_category_count} active accommodation categories` : 'Availability coverage'}/>
      <MetricCard source={source} kind="blocked" label="Categories with out-of-order units" value={blockedCategories}
        detail="Each affected category counted once"/>
    </div>
    <div className="dashboard-grid">
      <section className="panel">
        <div className="panel-heading">
          <div><h2>Scheduled movements</h2><p>Arriving and departing reservations over seven days</p></div>
        </div>
        <MewsTrend points={movementDays} labels={['Arrivals', 'Departures']}/>
        {metrics?.timezone && <p className="panel-footnote">Reporting days follow the property time zone ({metrics.timezone}).</p>}
      </section>
      <section className="panel">
        <div className="panel-heading"><div><h2>Category availability</h2><p>Usable and booked or blocked units over seven days</p></div></div>
        {selected ? <>
          <div className="mews-category-filters mews-trend-filter">
            <label className="mews-select-field">Room category
              <select name="availability-trend-category" value={selected.id} onChange={event => setTrendCategory(event.target.value)}>
                {availability?.groups.map(group => (
                  <optgroup label={group.type} key={group.type}>
                    {group.categories.map(category => <option value={category.id} key={category.id}>{category.name}</option>)}
                  </optgroup>
                ))}
              </select>
            </label>
          </div>
          <MewsTrend points={selected.trend.map(day => ({ date: day.date, first: day.usable, second: day.occupied }))}
            labels={['Usable', 'Booked or blocked']}/>
        </> : <p className="muted">No room availability was imported for this date.</p>}
      </section>
    </div>
    <section className="panel">
      <div className="panel-heading">
        <div><h2>Room availability by category</h2><p>Figures are shown separately because room categories can share inventory.</p></div>
        {!!availability?.category_count && <span>{availability.category_count} of {availability.expected_category_count} categories</span>}
      </div>
      {availability?.category_count ? <>
        <div className="mews-category-filters">
          <label className="mews-select-field">Category type<select name="availability-category-type" value={categoryType} onChange={event => setCategoryType(event.target.value)}>
            <option value="">All types</option>
            {availability.groups.map(group => <option value={group.type} key={group.type}>{group.type} ({group.categories.length})</option>)}
          </select></label>
          <label>Find a category<input name="availability-category-search" type="search" value={search} onChange={event => setSearch(event.target.value)} placeholder="Search by name"/></label>
        </div>
        {groups.length ? <div className="mews-category-table" tabIndex={0} role="region" aria-label="Room availability by category">
          <table>
            <thead><tr><th scope="col">Room category</th><th scope="col">Usable units</th><th scope="col">Booked or blocked</th><th scope="col">Confirmed reservations</th><th scope="col">Out of order</th></tr></thead>
            {groups.map(group => <tbody key={group.type}>
              <tr className="mews-category-group"><th scope="rowgroup" colSpan={5}>{group.type}</th></tr>
              {group.categories.map(category => <tr key={category.id}>
                <th scope="row">{category.name}</th>
                <td>{displayNumber(category.usable)}</td>
                <td>{displayNumber(category.occupied)}</td>
                <td>{displayNumber(category.confirmed)}</td>
                <td>{displayNumber(category.out_of_order)}</td>
              </tr>)}
            </tbody>)}
          </table>
        </div> : <p className="muted">No categories match your filters.</p>}
      </> : <p className="muted">No room availability was imported for this date.</p>}
    </section>
  </div>;
}

const cloudbedsMetricGroups = [
  { label: 'Occupancy', rows: [
    ['guestsInHouse', 'Guests in house'], ['roomsOccupied', 'Occupied rooms'],
    ['percentageOccupied', 'Occupancy', '%'], ['capacity', 'Reported capacity'],
    ['stayovers', 'Stayovers'], ['inHouse', 'Reported in-house count'],
  ] },
  { label: 'Booking activity', rows: [
    ['arrivals', 'Arrivals'], ['arrivalsConfirmed', 'Confirmed arrivals'],
    ['departures', 'Departures'], ['departuresConfirmed', 'Confirmed departures'],
    ['bookings', 'Bookings'], ['cancellations', 'Cancellations'],
  ] },
  { label: 'Room blocks', rows: [
    ['roomsBlocked', 'Blocked rooms'], ['percentageBlocked', 'Rooms blocked', '%'],
  ] },
] as const;

function CloudbedsDashboardPanel({ report }: { report: CloudbedsDashboard }) {
  const metrics = report.metrics;
  const roomBlocks = metrics?.roomBlocks;
  return <section className="panel cloudbeds-daily-report">
    <div className="panel-heading"><div><h2>Cloudbeds daily report</h2>
      <p role="status">{report.status.error === 'cache_warming' && !metrics
        ? 'Fetching today’s report from Cloudbeds.' : refreshStatus(report.status)}</p>
    </div></div>
    {metrics && <div className="cloudbeds-report-grid">{cloudbedsMetricGroups.map(group =>
      <table className="cloudbeds-dashboard-table" key={group.label}>
      <caption>{group.label}</caption>
      <tbody>
        {group.rows.map(([key, label, suffix]) => <tr key={key}>
          <th scope="row">{label}</th><td>{displayNumber(metrics[key])}{metrics[key] != null && suffix}</td>
        </tr>)}
        {group.label === 'Room blocks' && roomBlocks && Object.entries({
          blocked_dates: 'Blocked dates', courtesy_hold: 'Courtesy holds',
          out_of_service: 'Out of service', allotment_block: 'Allotment blocks',
        }).map(([key, label]) => <tr key={key}><th scope="row">{label}</th><td>{displayNumber(roomBlocks[key])}</td></tr>)}
      </tbody>
    </table>)}</div>}
  </section>;
}

function BookedNightButton({ find }: { find: (signal: AbortSignal) => Promise<boolean> }) {
  const active = useRef<AbortController>(null);
  const [status, setStatus] = useState('');
  const [pending, setPending] = useState(false);
  useEffect(() => () => active.current?.abort(), []);

  async function openBookedNight() {
    const controller = new AbortController();
    active.current = controller;
    setStatus('');
    setPending(true);
    try {
      const found = await find(controller.signal);
      if (!controller.signal.aborted && !found) setStatus('No booked night found in the saved Cloudbeds reservations.');
    } catch (error) {
      if (!controller.signal.aborted) setStatus(error instanceof Error ? error.message : 'Could not find a booked night.');
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return <div className="booked-night-action">
    <button className="text-button" type="button" disabled={pending} onClick={() => void openBookedNight()}>
      {pending ? 'Finding a booked night…' : 'Find a booked night'}
    </button>
    {status && <p role="status">{status}</p>}
  </div>;
}

function DashboardView({ data, loading, date, provider, source, guestName, dateControl, pacing, pacingLoading, findBookedNight }: {
  data: Dashboard | null; loading: boolean; date: string; provider: string; source: string; dateControl: ReactNode; pacing: PacingReport | null; pacingLoading: boolean;
  guestName?: string;
  findBookedNight?: (signal: AbortSignal) => Promise<boolean>;
}) {
  const slow = useSlowResponse(loading);
  const pendingSections = data ? dashboardPendingSections(data) : [];
  const occupancyRefreshing = pendingSections.includes('occupancy');
  const occupancyWaitingDetail = data?.dataStatus?.occupancy?.error === 'provider_rate_limited'
    ? 'Waiting for the PMS rate limit' : 'Syncing availability';
  const reservationsRefreshing = pendingSections.includes('reservations');
  const statuses = data ? dashboardSectionStatuses(data) : [];
  const rateLimited = statuses.some(([, status]) => status?.error === 'provider_rate_limited');
  const savedSections = statuses.filter(([section, status]) =>
    status?.source !== 'daily_history' && (
      (status?.error === 'provider_rate_limited' && status.available) ||
      (['reservations', 'occupancy'].includes(section) && status?.available !== false &&
        (status?.polled_through || status?.reconciled_at || status?.summary_published_at) && !status.fresh)
    )).map(([section]) => section);
  const archivedSections = statuses.filter(([, status]) => status?.source === 'daily_history').map(([section]) => section);
  const waitingSections = pendingSections.filter(section =>
    !savedSections.includes(section) && !archivedSections.includes(section));
  const watchItems = [
    rateLimited ? { title: 'PMS updates delayed', detail: `${provider} is temporarily limiting updates.`, tone: 'watch' } : null,
    savedSections.length ? { title: 'Showing saved figures', detail: pendingListFormat.format(savedSections), tone: 'saved' } : null,
    waitingSections.length ? { title: 'Waiting for a PMS update', detail: pendingListFormat.format(waitingSections), tone: 'watch' } : null,
  ].filter(item => item != null);
  const hasAvailabilityDetail = Boolean(data?.mews_metrics);
  const activities: ChartItem[] = data ? [
    { label: 'Arrivals', value: data.arrivalsToday, tone: 'arrivals' },
    { label: 'Departures', value: data.departuresToday, tone: 'departures' },
    { label: 'Bookings', value: data.activity?.bookings, tone: 'bookings' },
    { label: 'Cancellations', value: data.activity?.cancellations, tone: 'cancellations' },
    { label: 'Stayovers', value: data.activity?.stayovers, tone: 'stayovers' },
  ] : [];
  const period = new Date(`${date}T12:00:00`);
  const periodSource = `${source} · ${chatHistoryDate.format(period)}`;
  const bookingActivity = [
    { label: 'New bookings', icon: '+', detail: 'Created on this date', value: data?.bookingActivity?.createdCount ?? data?.bookingActivity?.count ?? data?.activity?.bookings },
    ...(data?.bookingActivity?.modifiedCount != null ? [
      { label: 'Modified bookings', icon: '↻', detail: 'Latest change on this date', value: data.bookingActivity.modifiedCount },
    ] : []),
    { label: 'Cancellations', icon: '×', detail: 'Reported for this date', value: data?.cloudbedsDashboard?.metrics?.cancellations ?? data?.activity?.cancellations },
    { label: 'Scheduled arrivals', icon: '↓', detail: 'Expected check-ins', value: data?.arrivalsToday },
    { label: 'Scheduled departures', icon: '↑', detail: 'Expected check-outs', value: data?.departuresToday },
  ];
  const revenue = data?.financial?.revenue;
  const occupancy = data?.kpis.occupancyToday;
  const reservationStatuses = Object.entries(data?.reservationActivity?.byStatus ?? {}).sort((a, b) => b[1] - a[1]);
  const mewsRevenue = revenue?.basis === 'consumed_net_order_items';
  const roomRevenueAmounts = Object.entries(revenue?.roomRevenue ?? {}).map(([currency, amount]) =>
    new Intl.NumberFormat(undefined, { style: 'currency', currency }).format(Number(amount))
  );
  const revenueDetail = revenue?.totals == null ? 'Awaiting revenue data'
    : mewsRevenue ? revenue.status.fresh && revenue.status.complete ? undefined : 'Saved Mews order-item totals'
      : revenue.status.fresh ? 'Posted transactions' : 'Saved posted transactions';
  return <section className="dashboard briefing-layout property-briefing">
    <div className="page-heading"><div><h1>{provider} · {date === data?.reportingToday ? "Today's briefing" : 'Hotel briefing'}</h1><p>{period.toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })}</p></div>{dateControl}</div>
    {date === data?.reportingToday && data.kpis.occupancyToday != null && !loading && <p className="briefing-summary">
      {guestName && `Hi, ${guestName}. `}You're at <AnimatedNumber value={data.kpis.occupancyToday} format={value => displayNumber(value) + "%"}/> tonight{watchItems.length > 0
        ? <span className="briefing-summary-watch">, with {watchItems.length} PMS {watchItems.length === 1 ? 'update' : 'updates'} to watch.</span> : '.'}
    </p>}
    {loading && (slow ? <DashboardSkeleton provider={provider}/> : <p role="status">Loading report…</p>)}
    {!loading && !data && <div className="empty-report"><h2>No report to display</h2><p>Select a property and report date. If a request failed, check the message above.</p></div>}
    {!loading && data && <div className="dashboard-report">{data.dataStatus ? <>
      {findBookedNight && data.kpis.occupancyToday === 0 && <BookedNightButton key={date} find={findBookedNight}/>}
      <div className="metric-grid dashboard-summary-grid briefing-metrics">
        <MetricCard source={source} retrievalMs={data.retrievalMs?.occupancy} kind="occupancy" label="Booked occupancy" value={data.kpis.occupancyToday} detail={occupancyRefreshing ? occupancyWaitingDetail : 'Selected night'} suffix="%"/>
        <MetricCard source={source} kind="booked" label="Booked rooms" value={data.kpis.roomsOccupied} detail={occupancyRefreshing ? occupancyWaitingDetail : data.occupancyScope || 'Selected night'}/>
        <MetricCard source={source} kind="unbooked" label="Unbooked rooms" value={data.kpis.roomsAvailable} detail={occupancyRefreshing ? occupancyWaitingDetail : 'Selected night'}/>
        {data.isFuture
          ? <MetricCard source={source} kind="bookings" label="New bookings" value={data.bookingActivity?.createdCount ?? data.bookingActivity?.count} detail="Created on this date"/>
          : <MetricCard kind="money" label={mewsRevenue ? 'Net order-item revenue' : date === data.reportingToday ? 'Revenue today' : 'Daily revenue'}
              source={mewsRevenue ? undefined : source}
              totals={revenue?.totals} value={revenue?.totals && Object.keys(revenue.totals).length === 0 ? 'No entries' : null}
              detail={revenueDetail} retrievalMs={data.retrievalMs?.revenue}
              secondaryDetail={mewsRevenue && roomRevenueAmounts.length ? `Room revenue ${roomRevenueAmounts.join(' · ')}` : undefined}/>}
        <MetricCard source={source} kind="arrivals" label="Arrivals" value={data.arrivalsToday} detail={data.arrivalsToday == null && reservationsRefreshing ? 'Syncing reservations' : 'Scheduled'}/>
        <MetricCard source={source} kind="departures" label="Departures" value={data.departuresToday} detail={data.departuresToday == null && reservationsRefreshing ? 'Syncing reservations' : 'Scheduled'}/>
      </div>
      <div className="briefing-panels">
        <section className="panel briefing-watch">
          <div className="panel-heading"><h2>{date === data.reportingToday ? 'Needs you today' : 'Report watch'}</h2><p>{watchItems.length} {watchItems.length === 1 ? 'item' : 'items'}</p></div>
          {watchItems.length ? <ul className="briefing-watch-list" role="status">
            {watchItems.map(({ title, detail, tone }) => <li key={title} data-tone={tone}>
              <span className="briefing-badge">{tone === 'saved' ? 'Saved data' : 'Watch'}</span>
              <h3>{title}</h3><p>{detail}</p>
            </li>)}
          </ul> : <p className="briefing-watch-empty">No PMS updates need attention for this report.</p>}
          {archivedSections.length > 0 && <p className="panel-footnote">Using archived figures for {pendingListFormat.format(archivedSections)}.</p>}
        </section>
        <OccupancyPacing report={pacing} today={data.reportingToday} source={source} loading={pacingLoading}/>
        <section className="panel briefing-activity">
          <div className="panel-heading"><h2>Booking activity</h2><p>{source}</p></div>
          <ul className="briefing-activity-list">
            {bookingActivity.map(({ label, icon, detail, value }) => <li key={label}>
              <span className="briefing-activity-icon" aria-hidden="true">{icon}</span>
              <div><strong>{label}</strong><p>{detail}</p></div>
              <span className="briefing-activity-count" aria-label={value == null ? 'Unavailable' : undefined}>{value == null ? '—' : displayNumber(value)}</span>
            </li>)}
          </ul>
        </section>
      </div>
      <div className="briefing-panels briefing-details">
        <section className="panel briefing-availability">
          <div className="panel-heading"><h2>Room availability</h2><p>Selected night</p></div>
          <div className="briefing-availability-meter">
            <div><span>Booked occupancy</span>
              <strong>{occupancy == null ? 'Unavailable' : displayNumber(occupancy) + '%'}</strong>
            </div>
            {occupancy != null && <div className="bar-rail" aria-hidden="true">
              <span style={{ width: `${Math.max(0, Math.min(100, occupancy))}%` }}/>
            </div>}
          </div>
          <dl className="briefing-room-counts">
            <div><dt>Booked rooms</dt><dd>{displayNumber(data.kpis.roomsOccupied)}</dd></div>
            <div><dt>Unbooked rooms</dt><dd>{displayNumber(data.kpis.roomsAvailable)}</dd></div>
            {data.roomInventory && <div>
              <dt>{data.roomInventory.active_rooms_reported == null ? 'PMS room resources' : 'Active PMS rooms'}</dt>
              <dd>{displayNumber(data.roomInventory.active_rooms_reported ?? data.roomInventory.record_count)}</dd>
            </div>}
          </dl>
          <details className="briefing-data-details">
            <summary>Occupancy and sync details</summary>
            <p className="panel-footnote">{data.occupancyBasis
              ? `Confirmed bookings as a share of usable accommodation${data.occupancyScope ? ` in ${data.occupancyScope}` : ''}`
              : 'Share of configured rooms booked for the selected night'}</p>
            <ul>{Object.entries(data.dataStatus).map(([name, status]) => <li key={name}>
              {name[0].toUpperCase() + name.slice(1)} &middot; {refreshStatus(status)}
            </li>)}</ul>
          </details>
        </section>
        <section className="panel briefing-reservations">
          <div className="panel-heading"><h2>Reservations</h2>
            <p>{data.reservationActivity?.total == null ? 'Selected night' : `${displayNumber(data.reservationActivity.total)} for the selected night`}</p>
          </div>
          {reservationStatuses.length > 0 ? <table className="briefing-reservation-table">
            <thead><tr><th scope="col">Status</th><th scope="col" data-align="right">Count</th></tr></thead>
            <tbody>{reservationStatuses.map(([status, count]) => <tr key={status}>
              <th scope="row">{status.replaceAll('_', ' ')}</th><td data-align="right">{displayNumber(count)}</td>
            </tr>)}</tbody>
          </table> : <p className="panel-footnote">{data.reservationActivity?.total === 0
            ? 'No reservations for the selected night.' : 'Reservation status details are unavailable.'}</p>}
          {data.reservationActivity?.averageStayNights != null &&
            <p className="panel-footnote">Average scheduled stay {data.reservationActivity.averageStayNights} nights</p>}
          {data.reservationActivity?.total != null && <RetrievalTime milliseconds={data.retrievalMs?.reservations}/>}
        </section>
        <section className="panel briefing-finance">
          <div className="panel-heading"><h2>Financial activity</h2><p>Selected date</p></div>
          {data.isFuture ? <p className="panel-footnote">Posted figures are available through today.</p> :
            !Object.keys(data.financial ?? {}).length && !data.billActivity ? <p className="panel-footnote">Financial figures are unavailable.</p> :
            <ul className="briefing-finance-list">
              {Object.entries(data.financial ?? {}).map(([label, result]) => <li key={label}>
                <strong>{label === 'revenue' ? 'Revenue' : 'Payments'}</strong>
                <div className="briefing-finance-amount">{result.totals == null ? 'Unavailable' : !Object.keys(result.totals).length ? 'No transactions' :
                  Object.entries(result.totals).map(([currency, amount]) => <span key={currency}>
                    <AnimatedNumber value={Number(amount)} format={value => new Intl.NumberFormat(undefined, { style: 'currency', currency }).format(value)}/>
                  </span>)}</div>
                {result.totals != null && !result.status.fresh && <p className="panel-footnote">Last synced figures</p>}
                {result.totals == null && <p className="panel-footnote">{result.status.error === 'provider_rate_limited'
                  ? 'PMS rate limit. Sync will retry.' : result.status.error?.replaceAll('_', ' ') ?? 'Awaiting a fresh financial sync'}</p>}
                {result.totals != null && <RetrievalTime milliseconds={data.retrievalMs?.[label]}/>}
              </li>)}
              {data.billActivity && <li>
                <strong>Bills created</strong>
                <div className="briefing-finance-amount">{displayNumber(data.billActivity.count)}</div>
                {data.billActivity.count != null && Object.entries(data.billActivity.byStatus).map(([status, count]) =>
                  <p key={status} className="panel-footnote">{status.replaceAll('_', ' ')} · {displayNumber(count)}</p>,
                )}
                {(data.billActivity.count == null || !data.billActivity.status.fresh || !data.billActivity.status.complete) &&
                  <p className="panel-footnote">{refreshStatus(data.billActivity.status)}</p>}
              </li>}
            </ul>}
        </section>
      </div>
      {data.cloudbedsDashboard && <CloudbedsDashboardPanel report={data.cloudbedsDashboard}/>}
      {data.operationalOccupancy && <OperationalOccupancyPanel report={data.operationalOccupancy} retrievalMs={data.retrievalMs?.operationalOccupancy}/>}
      {data.isFuture && <aside className="dashboard-sync-status" aria-label="Report status">
        <p>Reservations and room counts for this future date can still change.</p>
      </aside>}
    </> : hasAvailabilityDetail ? <MewsDashboard key={data.mews_metrics?.report_date} metrics={data.mews_metrics} source={periodSource}/> : data.report_type === 'daily_reservations' ? <>
      <section className="panel"><div className="panel-heading"><div><h2>Reservation activity</h2><p>Reservations by scheduled check-in and check-out date</p></div></div>
        <RecordBars label="Reservations by scheduled date" items={[{ label: 'Scheduled arrivals', value: data.arrivalsToday, tone: 'arrivals' }, { label: 'Scheduled departures', value: data.departuresToday, tone: 'departures' }]}/>
        <p className="panel-footnote">Historical occupancy and room blocks are unavailable for this date.</p>
      </section>
    </> : <>
      <div className="metric-grid"><MetricCard source={periodSource} kind="booked" label="Occupied rooms" value={data.kpis.roomsOccupied} detail="Reported room count"/><MetricCard source={periodSource} kind="guests" label="Guests in house" value={data.kpis.guestsInHouse} detail="Reported guest count"/><MetricCard source={periodSource} kind="arrivals" label="Expected arrivals" value={data.arrivalsToday} detail={`Report date: ${date}`}/><MetricCard source={periodSource} kind="blocked" label="Blocked rooms" value={data.kpis.roomsBlocked} detail="Reported room blocks"/></div>
      <div className="dashboard-grid">
        <section className="panel activity-panel"><div className="panel-heading"><div><h2>Daily activity</h2><p>Reported counts for the selected day</p></div><span>{date}</span></div><RecordBars label="Daily hotel activity counts" items={activities}/><p className="activity-scale-note">Bar lengths compare counts within this report.</p><div className="activity-pair"><div><span>Confirmed arrivals</span><strong>{displayNumber(data.activity?.arrivalsConfirmed)}</strong></div><div><span>Confirmed departures</span><strong>{displayNumber(data.activity?.departuresConfirmed)}</strong></div></div></section>
        <section className="panel occupancy-panel"><div className="panel-heading"><div><h2>Room occupancy</h2><p>Reported percentage</p></div></div><OccupancyGauge value={data.kpis.occupancyToday}/><div className="occupancy-details"><span>Occupied rooms</span><strong>{displayNumber(data.kpis.roomsOccupied)}</strong></div><div className="occupancy-details"><span>Departures</span><strong>{displayNumber(data.departuresToday)}</strong></div></section>
      </div>
      <section className="panel"><div className="panel-heading"><div><h2>Room blocks</h2><p>Categories reported by the property</p></div></div><div className="block-grid">{[['Allotment blocks', 'allotment_block'], ['Blocked dates', 'blocked_dates'], ['Courtesy holds', 'courtesy_hold'], ['Out of service', 'out_of_service']].map(([label, key]) => <div key={key}><span>{label}</span><strong>{displayNumber(data.roomBlocks?.[key])}</strong></div>)}</div></section>
    </>}</div>}
  </section>;
}

export default function Interface() {
  const [user, setUser] = useState('');
  const [account, setAccount] = useState<{ email: string; profile: AccountProfile | null; error?: string }>();
  const profile = account?.email === user ? account.profile : null;
  const [ready, setReady] = useState(false);
  const [sessionAttempt, setSessionAttempt] = useState(0);
  const [sessionError, setSessionError] = useState(false);
  const [signup, setSignup] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [page, setPage] = useState<WorkspacePage>(() => {
    const destination = readWorkspacePage();
    return destination === 'Compare' ? 'Chat' : destination;
  });
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [hotel, setHotel] = useState('');
  const [hotels, setHotels] = useState<{ id: string; name: string; provider?: string; integration?: Integration; property_name?: string; latest_date: string | null; available_dates?: string[] }[]>([]);
  const [date, setDate] = useState(() => new Date().toLocaleDateString('en-CA'));
  const [messages, setMessages] = useState<Message[]>([]);
  const [historyResult, setHistoryResult] = useState<{ key: string; items: ConversationSummary[] }>();
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [conversationVersion, setConversationVersion] = useState(0);
  const [portfolioHotels, setPortfolioHotels] = useState<string[]>([]);
  const [portfolioDate, setPortfolioDate] = useState('');
  const [comparingProperties, setComparingProperties] = useState(() => readWorkspacePage() === 'Compare');
  const historyScope = comparingProperties ? 'portfolio' : 'single';
  const historyKey = JSON.stringify([user, historyScope]);
  const conversations = historyResult?.key === historyKey ? historyResult.items : [];
  const historyTitle = comparingProperties ? 'Analysis history' : 'Chat history';
  const canAsk = comparingProperties ? portfolioHotels.length >= 2 && Boolean(portfolioDate) : Boolean(hotel);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [openingConversation, setOpeningConversation] = useState(false);
  const chatRequest = useRef<AbortController | null>(null);
  const [question, setQuestion] = useState('');
  const [busy, setBusy] = useState(false);
  const isMobile = useSyncExternalStore(subscribeToMobileLayout, isMobileLayout);
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<Dashboard | null>(null);
  const [dashboardError, setDashboardError] = useState('');
  const [availabilityFeedback, setAvailabilityFeedback] = useState<AvailabilitySyncStatus | 'requesting'>();
  const refreshDashboard = useRef<() => void>(() => {});
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [pacing, setPacing] = useState<{ key: string; report: PacingReport | null }>();
  const pacingKey = JSON.stringify([user, hotel, date]);
  const lastReportScope = useRef('');
  const [refreshing, setRefreshing] = useState(false);
  const [manualDashboardRefresh, setManualDashboardRefresh] = useState(false);
  const [dismissedDashboardNotice, setDismissedDashboardNotice] = useState<string>();
  const dashboardFetching = loading || manualDashboardRefresh && refreshing || availabilityFeedback === 'requesting';
  const datasetSyncPending = Boolean(data?.syncingDatasets?.length);
  const dashboardWaiting = availabilityFeedback === 'queued' || availabilityFeedback === 'rate_limited'
    || data?.availabilitySync === 'queued' || data?.availabilitySync === 'rate_limited'
    || datasetSyncPending || Boolean(data && dashboardPendingSections(data).length);
  const dashboardNoticeKey = JSON.stringify([hotel, date, dashboardFetching, datasetSyncPending]);
  const showDashboardNotice = page === 'Dashboards' && Boolean(hotel)
    && (dashboardFetching || dashboardWaiting) && dismissedDashboardNotice !== dashboardNoticeKey;
  const selectedProperty = hotels.find(property => property.id === hotel);
  const hotelLabel = selectedProperty?.property_name || selectedProperty?.name || 'Your hotel';
  const workspace = useRef<HTMLDivElement>(null);
  const chatContent = useRef<HTMLElement>(null);
  const drawerToggle = useRef<HTMLButtonElement>(null);
  const drawer = useRef<HTMLElement>(null);
  const drawerVisible = isMobile && sidebarOpen;
  useEffect(() => {
    if (!drawerVisible) return;
    drawer.current?.querySelector<HTMLElement>('[aria-current="page"]')?.focus({ preventScroll: true });
    function dismiss(event: KeyboardEvent) {
      if (event.key !== 'Escape') return;
      setSidebarOpen(false);
      drawerToggle.current?.focus({ preventScroll: true });
    }
    document.addEventListener('keydown', dismiss);
    return () => document.removeEventListener('keydown', dismiss);
  }, [drawerVisible]);
  const historyHeading = useRef<HTMLHeadingElement>(null);
  const historyButton = useRef<HTMLButtonElement>(null);
  const historyAnchor = useRef<HTMLDivElement>(null);
  useEffect(() => {
    saveWorkspacePage(page === 'Chat' && comparingProperties ? 'Compare' : page);
  }, [page, comparingProperties]);
  useEffect(() => {
    const root = workspace.current;
    const viewport = window.visualViewport;
    if (!root || !viewport || page !== 'Chat' || !isMobile) return;
    const resize = () => {
      if (viewport.scale === 1) root.style.setProperty('--chat-viewport-height', `${viewport.height}px`);
    };
    resize();
    viewport.addEventListener('resize', resize);
    return () => {
      viewport.removeEventListener('resize', resize);
      root.style.removeProperty('--chat-viewport-height');
    };
  }, [page, user, isMobile]);
  async function api(path: string, body?: unknown, signal?: AbortSignal) {
    const response = await fetch('/api' + path, { credentials: 'include', signal, ...(body !== undefined ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) });
    const result = await response.json().catch(() => ({}));
    signal?.throwIfAborted();
    if (response.status >= 500 && !result.detail) throw new Error('The local API is temporarily unavailable. Please try again shortly.');
    if (!response.ok) {
      if (response.status === 401) {
        setUser(''); setAccount(undefined); startChat(); setHistoryOpen(false); setData(null);
        throw Object.assign(new Error(typeof result.detail === 'string' ? result.detail : 'Please log in.'), { status: 401 });
      }
      throw new Error(typeof result.detail === 'string' ? result.detail : response.status === 422 ? 'Please check your entries. Passwords must contain 15 to 128 characters.' : 'The request could not be completed. Check the hotel and snapshot date.');
    }
    return result;
  }
  useEffect(() => {
    const controller = new AbortController();
    let retry: number | undefined;
    const timeout = window.setTimeout(() => {
      controller.abort();
      window.clearTimeout(retry);
      setSessionError(true);
    }, 10000);

    async function restoreSession(attempt = 0) {
      try {
        const response = await fetch('/api/auth/session', { credentials: 'include', signal: controller.signal });
        if (response.status < 500 && !response.ok) {
          window.clearTimeout(timeout);
          setSessionError(true);
          return;
        }
        if (!response.ok) throw new Error('Session check failed');
        const session = await response.json();
        if (!controller.signal.aborted) {
          window.clearTimeout(timeout);
          setUser(session.user?.email ?? '');
          setReady(true);
        }
      } catch {
        if (controller.signal.aborted) return;
        if (attempt < 2) {
          retry = window.setTimeout(() => void restoreSession(attempt + 1), 500 * (attempt + 1));
        } else {
          window.clearTimeout(timeout);
          setSessionError(true);
        }
      }
    }
    void restoreSession();

    return () => {
      window.clearTimeout(timeout);
      window.clearTimeout(retry);
      controller.abort();
    };
  }, [sessionAttempt]);
  useEffect(() => {
    if (!user) return;
    const controller = new AbortController();
    const profileRequest = api('/auth/profile', undefined, controller.signal).then((profile: AccountProfile) => {
      if (!controller.signal.aborted) setAccount({ email: user, profile });
      return profile;
    }).catch(error => {
      if (!controller.signal.aborted) setAccount({ email: user, profile: null, error: error.message });
      return null;
    });
    Promise.all([api('/hotels', undefined, controller.signal), profileRequest]).then(([items, accountProfile]) => {
      if (controller.signal.aborted) return;
      setHotels(items);
      if (items.length) {
        const saved = readReportSelection();
        const selected = saved && items.find((item: { id: string }) => item.id === saved.hotel);
        const property = selected || items.find((item: { id: string }) => item.id === accountProfile?.default_property_id) || items[0];
        setHotel(property.id);
        setPortfolioHotels(previous => previous.length ? previous
          : items.length <= 5 ? items.map((item: { id: string }) => item.id) : [property.id]);
        setPortfolioDate(previous => previous || (selected && saved ? saved.date : property.latest_date) || '');
        if (selected && saved) setDate(saved.date);
        else if (property.latest_date) setDate(property.latest_date);
      } else {
        setHotel('');
        setError('No PMS properties are available for this account.');
      }
    }).catch(e => { if (e.name !== 'AbortError') setError(e.message); });
    return () => controller.abort();
  }, [user]);
  useEffect(() => {
    setHistoryResult(undefined);
  }, [user]);
  useEffect(() => {
    if (!user || !historyOpen || page !== 'Chat') return;
    const controller = new AbortController();
    setHistoryLoading(true);
    setHistoryError('');
    api(`/hotels/chat-history?scope=${historyScope}`, undefined, controller.signal)
      .then((items: ConversationSummary[]) => {
        if (!controller.signal.aborted) {
          const scopedItems = items.filter(item => Boolean(item.additional_hotels?.length) === comparingProperties);
          setHistoryResult({ key: historyKey, items: scopedItems });
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setHistoryError('Could not load history. Close and reopen the panel to try again.');
      })
      .finally(() => {
        if (!controller.signal.aborted) setHistoryLoading(false);
      });
    return () => controller.abort();
  }, [user, historyOpen, page, conversationVersion, historyScope, historyKey, comparingProperties]);
  useEffect(() => {
    if (!historyOpen || page !== 'Chat') return;
    historyHeading.current?.focus({ preventScroll: true });

    function dismissOutside(event: PointerEvent) {
      if (event.target instanceof Node && !historyAnchor.current?.contains(event.target)) {
        setHistoryOpen(false);
      }
    }
    function dismissOnEscape(event: KeyboardEvent) {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setHistoryOpen(false);
      historyButton.current?.focus({ preventScroll: true });
    }

    document.addEventListener('pointerdown', dismissOutside, true);
    document.addEventListener('keydown', dismissOnEscape);
    return () => {
      document.removeEventListener('pointerdown', dismissOutside, true);
      document.removeEventListener('keydown', dismissOnEscape);
    };
  }, [historyOpen, page]);
  useLayoutEffect(() => {
    const content = chatContent.current;
    if (!content || !messages.length) return;
    if (busy) content.scrollTop = content.scrollHeight;
    else {
      const latestQuestion = content.querySelectorAll('.message.user');
      const last = latestQuestion[latestQuestion.length - 1];
      if (last) content.scrollTop += last.getBoundingClientRect().top - content.getBoundingClientRect().top - 28;
    }
  }, [messages, busy, page]);
  useLayoutEffect(() => {
    if (!user || !hotel) {
      lastReportScope.current = '';
      return;
    }
    if (page !== 'Dashboards') return;
    const controller = new AbortController();
    const scope = JSON.stringify([user, hotel, date]);
    if (lastReportScope.current !== scope) {
      lastReportScope.current = scope;
      setLoading(true);
      setData(null);
      setUpdatedAt(null);
    }
    setDashboardError('');
    setAvailabilityFeedback(undefined);
    setManualDashboardRefresh(false);
    let refresh: number | undefined;
    let inFlight = false;
    let queued = false;
    let live = false;
    let stopWatching: (() => void) | undefined;
    let supportsAvailabilitySync = false;
    let monitoringAvailability = false;
    let requestingAvailability = false;
    let lastReportingToday: string | undefined;
    let backoff = 1000;
    function schedule(delay: number) {
      window.clearTimeout(refresh);
      refresh = window.setTimeout(() => void loadDashboard(), delay);
    }
    async function loadDashboard() {
      if (document.hidden || controller.signal.aborted) return;
      if (inFlight) {
        queued = true;
        return;
      }
      window.clearTimeout(refresh);
      inFlight = true;
      setRefreshing(true);
      const monitorThisRead = monitoringAvailability;
      let needsRetry = false;
      try {
        const result: Dashboard = await api('/hotels/dashboard', { hotel_id: hotel, snapshot_date: date }, controller.signal);
        if (controller.signal.aborted) return;
        if (result.date && result.date !== date) throw new Error('The report returned a different date. Retrying the selected date.');
        if (lastReportingToday === date && result.reportingToday && result.reportingToday > date) {
          setDate(result.reportingToday);
          return;
        }
        lastReportingToday = result.reportingToday;
        setDashboardError('');
        setData(result);
        setUpdatedAt(new Date());
        if (result.liveUpdates && !stopWatching) {
          stopWatching = watchDashboard(hotel, date, () => {
            live = true;
            void loadDashboard();
          }, () => {
            const wasLive = live;
            live = false;
            if (wasLive && !document.hidden && !inFlight) schedule(DASHBOARD_REFRESH_MS);
          });
        }
        supportsAvailabilitySync = result.availabilitySync !== undefined;
        if (monitorThisRead && !requestingAvailability && result.availabilitySync) {
          setAvailabilityFeedback(result.availabilitySync);
          monitoringAvailability = result.availabilitySync === 'queued' || result.availabilitySync === 'rate_limited';
        }
        needsRetry = monitoringAvailability || Boolean(result.syncingDatasets?.length)
          || dashboardPendingSections(result).length > 0;
      } catch (error) {
        needsRetry = true;
        if (!controller.signal.aborted) setDashboardError((error as Error).message);
      } finally {
        inFlight = false;
        if (!controller.signal.aborted) {
          if (queued) {
            queued = false;
            void loadDashboard();
          } else {
            setRefreshing(false);
            setLoading(false);
            const nextDelay = needsRetry ? backoff : live ? DASHBOARD_LIVE_CHECK_MS : DASHBOARD_REFRESH_MS;
            backoff = needsRetry ? Math.min(backoff * 2, DASHBOARD_REFRESH_MS) : 1000;
            schedule(nextDelay);
          }
        }
      }
    }
    const visible = () => {
      if (!document.hidden) schedule(1000);
    };
    document.addEventListener('visibilitychange', visible);
    void loadDashboard();
    async function refreshSelectedReport() {
      if (!supportsAvailabilitySync) {
        await loadDashboard();
        return;
      }
      if (requestingAvailability || monitoringAvailability) return;
      requestingAvailability = true;
      setAvailabilityFeedback('requesting');
      try {
        const result: { status: AvailabilitySyncStatus } = await api(
          `/hotels/${encodeURIComponent(hotel)}/dashboard/availability-sync`, { snapshot_date: date }, controller.signal,
        );
        if (controller.signal.aborted) return;
        setAvailabilityFeedback(result.status);
        monitoringAvailability = result.status === 'queued' || result.status === 'rate_limited';
        backoff = 1000;
      } catch {
        if (!controller.signal.aborted) setAvailabilityFeedback('failed');
      } finally {
        requestingAvailability = false;
        if (!controller.signal.aborted) await loadDashboard();
      }
    }
    refreshDashboard.current = () => {
      setDismissedDashboardNotice(undefined);
      setManualDashboardRefresh(true);
      void refreshSelectedReport().finally(() => {
        if (!controller.signal.aborted) setManualDashboardRefresh(false);
      });
    };
    return () => {
      controller.abort();
      window.clearTimeout(refresh);
      stopWatching?.();
      document.removeEventListener('visibilitychange', visible);
    };
  }, [hotel, date, user, page]);
  useEffect(() => {
    if (!user || !hotel || page !== 'Dashboards') return;
    const controller = new AbortController();
    const url = `/api/hotels/${encodeURIComponent(hotel)}/occupancy-pacing?start=${encodeURIComponent(date)}`;
    let timer: number | undefined;
    async function loadPacing() {
      if (!document.hidden) {
        const report = await fetch(url, { credentials: 'include', signal: controller.signal })
          .then(async response => response.ok ? await response.json() as PacingReport : null)
          .catch(() => null);
        if (controller.signal.aborted) return;
        setPacing(previous => report || previous?.key !== pacingKey ? { key: pacingKey, report } : previous);
      }
      timer = window.setTimeout(() => void loadPacing(), DASHBOARD_REFRESH_MS);
    }
    void loadPacing();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [user, hotel, date, page, pacingKey]);
  async function authenticate(event: FormEvent) {
    event.preventDefault(); setAuthBusy(true); setError(''); setNotice('');
    try { const r = await api(signup ? '/auth/signup' : '/auth/login', { email, password }); setPassword(''); if (signup) { setSignup(false); setNotice('Account created. Sign in with your email and password.'); } else setUser(r.user.email); } catch(e) { setError((e as Error).message); } finally { setAuthBusy(false); }
  }
  function startChat(compare = false) {
    chatRequest.current?.abort();
    chatRequest.current = null;
    setBusy(false);
    setOpeningConversation(false);
    setConversationId(null);
    setConversationVersion(0);
    setPortfolioHotels(!compare ? [] : comparingProperties ? portfolioHotels
      : hotels.length <= 5 ? hotels.map(item => item.id) : [hotel]);
    setPortfolioDate(compare ? (comparingProperties ? portfolioDate : date) : '');
    setComparingProperties(compare);
    setMessages([]);
    setQuestion('');
    setError('');
  }

  async function ask(text: string) {
    const questionText = text.trim();
    if (!questionText || chatRequest.current || !canAsk) return;

    const controller = new AbortController();
    chatRequest.current = controller;
    const previous = messages;
    const pending: Message[] = [...previous, { role: 'user', text: questionText, sentAt: new Date().toISOString() }];
    setMessages(pending);
    setQuestion('');
    setBusy(true);
    setError('');

    try {
      const [primary, ...additional] = comparingProperties ? portfolioHotels : [hotel];
      const result: SavedChatReply = await api(`/hotels/${encodeURIComponent(primary)}/chat`, {
        question: questionText,
        snapshot_date: comparingProperties ? portfolioDate : date,
        save_history: true,
        conversation_id: conversationId,
        conversation_version: conversationVersion,
        additional_hotels: additional,
      }, controller.signal);
      if (controller.signal.aborted) return;
      setConversationId(result.conversation_id);
      setConversationVersion(result.conversation_version);
      if (result.routed_hotels?.length) {
        const [routedHotel, ...otherHotels] = result.routed_hotels;
        const reportingDate = comparingProperties ? portfolioDate : date;
        setComparingProperties(otherHotels.length > 0);
        if (otherHotels.length) {
          setPortfolioHotels(result.routed_hotels);
          setPortfolioDate(reportingDate);
        } else {
          setHotel(routedHotel);
          setDate(reportingDate);
          setPortfolioHotels([]);
          saveReportSelection({ hotel: routedHotel, date: reportingDate });
        }
      }
      const savedMessages = result.saved_messages.map(message =>
        message.role === 'assistant' && result.customer_details
          ? { ...message, customerDetails: result.customer_details }
          : message);
      setMessages([...(result.routed_hotels?.length ? [] : previous), ...savedMessages]);
    } catch (error) {
      if (controller.signal.aborted) return;
      setMessages(previous);
      setQuestion(questionText);
      setError((error as Error).message);
    } finally {
      if (chatRequest.current === controller) {
        chatRequest.current = null;
        setBusy(false);
      }
    }
  }

  function changeScope(nextHotel: string, nextDate: string) {
    if (!comparingProperties) startChat();
    setHotel(nextHotel);
    setDate(nextDate);
    saveReportSelection({ hotel: nextHotel, date: nextDate });
  }

  function updatePortfolio(selection: string[], reportingDate: string) {
    if (conversationId) {
      startChat(true);
      setQuestion(question);
    }
    setPortfolioHotels(selection);
    setPortfolioDate(reportingDate);
  }

  async function openConversation(summary: ConversationSummary) {
    if (chatRequest.current) return;
    const controller = new AbortController();
    chatRequest.current = controller;
    setBusy(true);
    setOpeningConversation(true);
    setHistoryError('');
    try {
      const openingPortfolio = historyScope === 'portfolio';
      const conversation: Conversation = await api(
        `/hotels/${encodeURIComponent(summary.hotel)}/chat-history/${encodeURIComponent(summary.id)}`, undefined, controller.signal,
      );
      if (controller.signal.aborted) return;
      const scopes = conversation.additional_hotels ?? summary.additional_hotels ?? [];
      if (Boolean(scopes.length) !== openingPortfolio) {
        throw new Error(openingPortfolio ? 'This conversation is not a portfolio analysis.' : 'This conversation belongs to Analysis history.');
      }
      setComparingProperties(openingPortfolio);
      if (openingPortfolio) {
        setPortfolioHotels([conversation.hotel, ...scopes]);
        setPortfolioDate(conversation.date);
      } else {
        setHotel(conversation.hotel);
        setDate(conversation.date);
        saveReportSelection({ hotel: conversation.hotel, date: conversation.date });
      }
      if (conversation.id !== conversationId) setQuestion('');
      setError('');
      setConversationId(conversation.id);
      setConversationVersion(conversation.version);
      setMessages(conversation.messages);
      setHistoryOpen(false);
      historyButton.current?.focus();
    } catch (error) {
      if (!controller.signal.aborted) setHistoryError((error as Error).message);
    } finally {
      if (chatRequest.current === controller) {
        chatRequest.current = null;
        setBusy(false);
        setOpeningConversation(false);
      }
    }
  }

  if (!ready) return <div className="opening-screen">
    {sessionError ? <div>
      <p role="alert">Couldn’t check your session. Try again.</p>
      <button type="button" className="primary" onClick={() => {
        setSessionError(false);
        setSessionAttempt(attempt => attempt + 1);
      }}>Retry</button>
    </div> : <span role="status">Opening your workspace...</span>}
  </div>;
  if (!user) return (
    <div className={signup ? 'auth-screen auth-signup' : 'auth-screen'}>
      <a className="auth-skip" href="#auth-heading">Skip to the form</a>
      <aside className="auth-story" aria-label="About Virgo">
        <Brand/>
        {signup && <p className="auth-platform caption-3">Hotel intelligence platform</p>}
        {signup ? <div className="auth-story-content auth-message-preview">
          <p className="auth-example caption-3"><NavigationIcon name="Chat"/> Guest messages · Sample</p>
          <div className="auth-message body-6"><span aria-hidden="true">G</span><p>What time is breakfast?</p></div>
          <div className="auth-message auth-message-reply body-6"><p>Breakfast is served from 07:00 to 10:00 in the ground floor restaurant.</p><span aria-hidden="true">V</span></div>
          <h2 className="heading-6">Routine questions, answered from your hotel’s policies.</h2>
          <p className="auth-story-copy body-6">Virgo uses your hotel’s documented policies to answer questions about the property.</p>
        </div> : <div className="auth-story-content">
          <p className="auth-platform caption-3">Hotel intelligence platform</p>
          <h2 className="heading-3">One platform.<br/>Total clarity.</h2>
          <p className="auth-story-copy body-3">See hotel reports and ask questions about your property in one workspace.</p>
          <p className="auth-platform caption-3">Works with your tools</p>
          <ul className="auth-providers title-4" aria-label="Supported property management systems">
            <li><span aria-hidden="true">C</span> Cloudbeds</li>
            <li><span aria-hidden="true">M</span> Mews</li>
          </ul>
        </div>}
      </aside>
      <main className="auth-form-side">
        <form className="auth-card" onSubmit={authenticate} aria-labelledby="auth-heading" aria-busy={authBusy}>
          <header key={signup ? "signup" : "signin"}>
            <h1 id="auth-heading" className="heading-5" tabIndex={-1}>{signup ? 'Create your account' : 'Sign in to Virgo'}</h1>
            <p className="body-6">{signup ? 'Create an account with your email and a strong password.' : 'Enter your email and password to open your hotel workspace.'}</p>
          </header>
          <div className="auth-fields">
            <label className="title-4">Email address<input name="email" className="body-3" type="email" autoComplete="email" placeholder="you@example.com" required value={email} onChange={event => setEmail(event.target.value)}/></label>
            <label className="title-4">Password<input name="password" className="body-3" type="password" autoComplete={signup ? 'new-password' : 'current-password'} minLength={signup ? 15 : 1} maxLength={128} required aria-describedby={signup ? 'signup-password-hint' : undefined} value={password} onChange={event => setPassword(event.target.value)}/></label>
            {signup && <p id="signup-password-hint" className="caption-5">Choose a password of at least 15 characters.</p>}
          </div>
          {error && <p role="alert" className="error body-6">{error}</p>}
          {notice && <p className="auth-notice body-6" role="status">{notice}</p>}
          <button className="primary button-md" disabled={authBusy}>{authBusy ? 'Please wait…' : signup ? 'Create account' : 'Sign in'}</button>
          <div className="auth-switch body-6">
            <span>{signup ? 'Already have an account?' : 'New to Virgo?'}</span>
            <button type="button" className="text-button button-sm" disabled={authBusy} onClick={() => {
              setSignup(!signup);
              setPassword('');
              setError('');
              setNotice('');
            }}>{signup ? 'Sign in' : 'Create your account'}</button>
          </div>
        </form>
      </main>
    </div>
  );
  function renderReportDate() {
    return <ReportDatePicker value={date} disabled={busy}
      availableDates={selectedProperty?.available_dates} onChange={nextDate => {
        if (nextDate !== date) changeScope(hotel, nextDate);
      }}/>;
  }

  function renderScope() {
    return (
      <div className="scope" aria-label="Hotel and report date">
        <label className="property-select">
          <span>Property</span>
          <select name="mobile-property" value={hotel} disabled={busy || !hotels.length} onChange={event => {
            const property = hotels.find(item => item.id === event.target.value);
            if (property) changeScope(property.id, property.latest_date || date);
          }}>
            {!hotels.length && <option value="">No hotels available</option>}
            {hotels.map(property => <option key={property.id} value={property.id}>{property.property_name || property.name}</option>)}
          </select>
        </label>
        {renderReportDate()}
      </div>
    );
  }

  const title = page === 'Chat' && comparingProperties ? 'Portfolio Insights'
    : page === 'Profile' ? 'Profile' : navigationItems.find(([item]) => item === page)?.[1] || 'Virgo';
  const readOnly = <span className="read-only"><NavigationIcon name="Lock"/>Read-only on your systems.</span>;

  function printAnswer(button: HTMLButtonElement) {
    const answer = button.closest('article');
    if (!answer) return;
    answer.setAttribute('data-print-answer', '');
    const details = Array.from(answer.querySelectorAll<HTMLDetailsElement>('details:not([open])'));
    details.forEach(detail => { detail.open = true; });
    window.addEventListener('afterprint', () => {
      details.forEach(detail => { detail.open = false; });
      answer.removeAttribute('data-print-answer');
    }, { once: true });
    window.print();
  }

  function navigate(next: WorkspacePage) {
    if (next !== 'Chat' && openingConversation) {
      chatRequest.current?.abort();
      chatRequest.current = null;
      setBusy(false);
      setOpeningConversation(false);
    }
    setPage(next);
    setSidebarOpen(false);
    if (isMobile && drawerVisible) drawerToggle.current?.focus({ preventScroll: true });
    setHistoryOpen(false);
    setError('');
  }

  async function signOut() {
    try {
      await api('/auth/logout', {});
      saveReportSelection(null);
      savePortfolioSelection(user, null);
      setUser(''); setAccount(undefined); startChat(); setHistoryOpen(false); setData(null);
    } catch (event) {
      setError((event as Error).message);
    }
  }

  return (
    <div ref={workspace} className={`workspace${page === 'Chat' ? ' workspace-chat' : ''}${drawerVisible ? ' sidebar-open' : ''}`}>
      <button type="button" className="sidebar-scrim" aria-label="Close navigation" tabIndex={-1}
        inert={!drawerVisible} onClick={() => {
          setSidebarOpen(false);
          drawerToggle.current?.focus({ preventScroll: true });
        }}/>
      <aside className="sidebar" id="workspace-navigation" ref={drawer} inert={isMobile && !drawerVisible}>
        <Brand/>
        <div className="sidebar-property">
          {page === 'PortfolioDashboard' || (page === 'Chat' && comparingProperties) ? <span className="sidebar-property-scope">Portfolio scope</span>
            : <select name="workspace-property" aria-label="Hotel" value={hotel} disabled={busy || !hotels.length} onChange={event => {
            const property = hotels.find(item => item.id === event.target.value);
            if (property) changeScope(property.id, property.latest_date || date);
          }}>
            {!hotels.length && <option value="">Your hotel</option>}
            {hotels.map(property => <option key={property.id} value={property.id}>{property.property_name || property.name}</option>)}
          </select>}
        </div>
        <nav aria-label="Main navigation">
          {navigationItems.map(([item, label]) => {
            if ((item === 'Compare' || item === 'PortfolioDashboard') && hotels.length < 2) return null;
            const active = item === 'Compare' ? page === 'Chat' && comparingProperties
              : item === 'Chat' ? page === 'Chat' && !comparingProperties : page === item;
            return <button type="button" key={item} aria-current={active ? 'page' : undefined}
              className={item === 'PortfolioDashboard' ? 'nav-item nav-subitem' : 'nav-item'}
              disabled={busy && ((item === 'Compare' && !comparingProperties) || (item === 'Chat' && comparingProperties))}
              onClick={() => {
                if (item === 'Compare') {
                  if (!comparingProperties) startChat(true);
                  navigate('Chat');
                } else {
                  if (item === 'Chat' && comparingProperties) startChat();
                  navigate(item);
                }
              }}>
              {item !== 'PortfolioDashboard' && <NavigationIcon name={item}/>}
              <span>{label}</span>
            </button>;
          })}
        </nav>
        <div className="sidebar-footer">
          {readOnly}
          <div className="sidebar-bottom">
            <button type="button" className="sidebar-profile" onClick={() => navigate('Profile')}
              aria-label="Open profile" aria-current={page === 'Profile' ? 'page' : undefined}>
              <span className="avatar" aria-hidden="true">{profileInitials(profile?.display_name || user[0])}</span>
              <span className="user-email" title={user}>{user}</span>
            </button>
            <button type="button" className="icon-button" aria-label="Sign out" title="Sign out" disabled={busy} onClick={signOut}><NavigationIcon name="Logout"/></button>
          </div>
        </div>
      </aside>
      <main className="main">
        <WorkspaceNavigation title={title} chat={page === 'Chat'} sidebarOpen={drawerVisible} toggleRef={drawerToggle}
          onToggleSidebar={() => setSidebarOpen(value => !value)}>
            {page === 'Chat' && <div className="history-anchor" ref={historyAnchor}>
              <button ref={historyButton} type="button" className="chat-action history-toggle"
                aria-expanded={historyOpen} aria-controls="chat-history"
                onClick={() => setHistoryOpen(open => !open)}>
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12a9 9 0 1 1 2.6 6.4M3 6v6h6m3-5v5l3 2"/></svg>
                <span>{historyTitle}{conversations.length ? ` · ${conversations.length}` : ''}</span>
              </button>
              <section id="chat-history" className="chat-history" data-open={historyOpen}
                inert={!historyOpen} aria-labelledby="chat-history-title">
                <header className="chat-history-header">
                  <h2 id="chat-history-title" ref={historyHeading} tabIndex={-1}>{historyTitle}</h2>
                  <button type="button" className="chat-action chat-history-close" onClick={() => {
                    setHistoryOpen(false);
                    historyButton.current?.focus();
                  }} aria-label={`Close ${historyTitle.toLowerCase()}`}>×</button>
                </header>
                  {(historyLoading || openingConversation) && <p className="chat-history-empty" role="status">
                    {openingConversation ? (comparingProperties ? 'Opening analysis…' : 'Opening chat…') : 'Loading history…'}
                  </p>}
                  {historyError && <p className="chat-history-empty" role="alert">{historyError}</p>}
                  {conversations.length > 0 && <ul>{conversations.map(conversation => {
                    const property = hotels.find(item => item.id === conversation.hotel);
                    return <li key={conversation.id}><button type="button" disabled={busy || !property}
                      className="chat-history-entry" aria-current={conversationId === conversation.id ? 'true' : undefined}
                      onClick={() => openConversation(conversation)}>
                      <span className="chat-history-icon"><NavigationIcon name="Chat"/></span>
                      <span className="chat-history-details">
                        <strong>{conversation.title}</strong>
                        <small>{conversation.additional_hotels?.length
                          ? `${conversation.additional_hotels.length + 1} properties`
                          : property?.property_name || property?.name || 'Property unavailable'}</small>
                      </span>
                      <time dateTime={conversation.updatedAt}>{chatHistoryDate.format(new Date(conversation.updatedAt))}</time>
                    </button></li>;
                  })}</ul>}
                  {!conversations.length && !historyLoading && !historyError &&
                    <p className="chat-history-empty">{comparingProperties ? 'No saved analyses yet.' : 'No saved chats yet.'}</p>}
              </section>
            </div>}
            {page === 'Chat' && (
              <button type="button" className="chat-action new-chat" disabled={busy} onClick={() => {
                startChat(comparingProperties);
                setHistoryOpen(false);
              }}>
                <NavigationIcon name="New"/>
                <span>{comparingProperties ? 'New analysis' : 'New chat'}</span>
              </button>
            )}
            {page === 'Dashboards' && <>
              {data && <span className="dashboard-status">{dashboardError ? 'Saved report' : 'PMS report'}</span>}
              {updatedAt && <span className="dashboard-updated">Loaded {chatHistoryDate.format(updatedAt)}, {messageTime.format(updatedAt)}</span>}
              <button type="button" className="chat-action refresh-action" aria-busy={refreshing || availabilityFeedback === 'requesting'}
                disabled={refreshing || !hotel || availabilityFeedback === 'requesting' || availabilityFeedback === 'queued' || availabilityFeedback === 'rate_limited'}
                onClick={() => refreshDashboard.current()}>
                <NavigationIcon name="Refresh"/><span>{data?.availabilitySync ? 'Sync availability' : 'Refresh'}</span>
              </button>
            </>}
        </WorkspaceNavigation>
        {error && <div className="error banner" role="alert">{error}</div>}
        {showDashboardNotice && <PmsStatusNotice fetching={dashboardFetching}
          message={dashboardFetching ? data && !loading ? 'Showing the last loaded report during refresh.'
            : 'Loading the report for the selected date.'
            : availabilityFeedback === 'rate_limited' || data?.availabilitySync === 'rate_limited'
              ? 'The PMS is limiting requests. Virgo will check again automatically.'
              : datasetSyncPending
                ? 'Virgo is fetching updated PMS data and saving it to PostgreSQL. This may take a while. Saved figures stay visible and the report updates automatically.'
                : 'Some figures are still syncing. Virgo will check again automatically.'}
          onDismiss={() => setDismissedDashboardNotice(dashboardNoticeKey)}/>}
        {page === 'Dashboards' && availabilityFeedback && !showDashboardNotice &&
          <p className="banner availability-sync-notice" role="status">{availabilitySyncLabels[availabilityFeedback]}</p>}
        {page === 'Dashboards' && dashboardError && <div className="error banner" role="status">
          {data ? 'Dashboard refresh failed. Showing the last loaded report while we retry.' : dashboardError}
        </div>}
        {page === 'Chat' ? (
          <div className="chat-shell">
              {comparingProperties && <div className="portfolio-filters" aria-label="Analysis filters" role="group">
                <PortfolioPropertyPicker properties={hotels} selected={portfolioHotels} limit={5} disabled={busy}
                  hint={portfolioHotels.length < 2 ? 'Select at least 2 to compare' : conversationId ? 'Applying starts a new analysis' : undefined}
                  onChange={ids => updatePortfolio(ids, portfolioDate)}/>
              </div>}
              <section className={`chat ${messages.length ? 'chat-conversation' : 'chat-empty'}`}
                ref={chatContent} tabIndex={messages.length ? 0 : undefined} aria-label={comparingProperties ? 'Portfolio analysis' : 'Hotel chat'}>
                {messages.length === 0 && <div className="welcome">
                  <div className="welcome-identity">
                    <VirgoMark/>
                    <p className="welcome-greeting">Hi{profile?.display_name ? `, ${profile.display_name}` : ' there'}</p>
                  </div>
                  <h1>{comparingProperties ? 'See how your hotels are performing' : 'Talk to your hotel like you talk to your team.'}</h1>
                  <p>{comparingProperties ? 'Choose your properties to get a combined answer with a breakdown for each hotel.'
                    : 'Ask one question about your hotel’s operations. Virgo shows the figures, where they came from and what the connected systems can tell you.'}</p>
                  <div className="suggestions" aria-label="Suggested questions">
                    {(comparingProperties ? ['Compare arrivals across the selected properties', 'Show new bookings for the selected properties', 'How much revenue did we post?'] : suggestions)
                      .map(suggestion => <button key={suggestion} type="button" disabled={busy || !canAsk}
                      onClick={() => void ask(suggestion)}>{suggestion}</button>)}
                  </div>
                  <div className="welcome-access">{readOnly}</div>
                </div>}
                {messages.length > 0 && (
                  <div className="messages" aria-live="polite" role="region" aria-label="Conversation">
                    {messages.map((message, index) => (
                      <article key={index} className={`message ${message.role}`}>
                        {message.role === 'assistant' ? <>
                          <div className="message-header">
                            <span className="message-label"><VirgoMark/> {comparingProperties ? 'Portfolio answer' : 'Virgo'} · <time dateTime={message.sentAt}>{messageTime.format(new Date(message.sentAt))}</time></span>
                            <button type="button" className="pdf-button" aria-label="Print or save answer as PDF" onClick={event => printAnswer(event.currentTarget)}><NavigationIcon name="Pdf"/>PDF</button>
                          </div>
                          <header className="answer-print-header">
                            <span>{comparingProperties ? 'Virgo Portfolio' : 'Virgo'}</span>
                            {messages[index - 1]?.role === 'user' && <p>{messages[index - 1].text}</p>}
                          </header>
                          <AnswerContent text={message.text}/>
                          {message.customerDetails && <section className="chat-customer-details" aria-label="Customer details">
                            <h3>Customer details</h3>
                            {message.customerDetails.status === 'available' ? <dl>
                              {message.customerDetails.name && <div><dt>Name</dt><dd>{message.customerDetails.name}</dd></div>}
                              {message.customerDetails.email && <div><dt>Email</dt><dd>{message.customerDetails.email}</dd></div>}
                              {message.customerDetails.phone && <div><dt>Phone</dt><dd>{message.customerDetails.phone}</dd></div>}
                            </dl> : <p>{message.customerDetails.status === 'lookup_failed'
                              ? 'The PMS could not return customer details. Try again shortly.'
                              : 'The PMS has no shareable contact details for this guest.'}</p>}
                          </section>}
                        </> : <p>{message.text}</p>}
                      </article>
                    ))}
                    {busy && !openingConversation && <div className="message assistant answer-loading" role="status" aria-label="Virgo is preparing an answer">
                      <div className="message-label"><VirgoMark/> Virgo · Preparing your answer</div>
                      <div className="answer-skeleton" aria-hidden="true">
                        <span className="skeleton-line skeleton-heading"/>
                        <span className="skeleton-line"/>
                        <span className="skeleton-line"/>
                        <span className="skeleton-line skeleton-short"/>
                      </div>
                    </div>}
                  </div>
                )}
              </section>
                <div className="composer-wrap">
                  <form className="composer" aria-label="Chat composer" onSubmit={event => { event.preventDefault(); void ask(question); }}>
                    <textarea name="question" aria-label="Your question" placeholder={comparingProperties
                      ? canAsk ? 'Ask about the selected properties' : 'Choose at least two properties and a date'
                      : 'Ask Virgo anything about your hotel'} rows={1} aria-describedby="composer-shortcut" maxLength={2000} value={question} disabled={busy} onChange={event => setQuestion(event.target.value)} onKeyDown={event => {
                      if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void ask(question); }
                    }}/>
                    <span id="composer-shortcut" className="sr-only">Shift + Enter for a new line</span>
                    <button className="send" disabled={busy || !canAsk || !question.trim()} aria-label="Send question"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M12 19V5m-6 6 6-6 6 6"/></svg></button>
                  </form>
                  <p className="composer-note">Virgo can make mistakes. Check important decisions against your PMS.</p>
                </div>
          </div>
        ) : page === 'PortfolioDashboard' ? (
          <PortfolioDashboard key={user} account={user} properties={hotels} initialDate={date}
            onOpenProperty={(id, reportDate) => {
              changeScope(id, reportDate);
              navigate('Dashboards');
            }}
            loadReport={(id, reportDate, signal) =>
              api('/hotels/dashboard', { hotel_id: id, snapshot_date: reportDate }, signal)}
            loadPacing={(id, reportDate, signal) =>
              api(`/hotels/${encodeURIComponent(id)}/occupancy-pacing?start=${encodeURIComponent(reportDate)}`, undefined, signal)}/>
        ) : page === 'Dashboards' ? (
          <DashboardView key={hotel} data={data} loading={loading} date={date} provider={hotelLabel} source={selectedProperty?.integration ? `${selectedProperty.integration.display_name} PMS` : 'PMS'}
            guestName={profile?.display_name || user.split('@')[0]} dateControl={renderReportDate()}
            pacing={pacing?.key === pacingKey ? pacing.report : null} pacingLoading={pacing?.key !== pacingKey}
            findBookedNight={selectedProperty?.integration?.capabilities.booked_night_lookup ? async signal => {
              const result = await api(`/hotels/${encodeURIComponent(hotel)}/booked-night`, undefined, signal);
              if (signal.aborted || !result.date) return false;
              changeScope(hotel, result.date);
              return true;
            } : undefined}/>
        ) : page === 'Profile' ? (
          <ProfileView key={user} email={user} profile={profile} property={selectedProperty ? hotelLabel : undefined}
            navigate={navigate} onPassword={async (current_password, new_password) =>
              (await api('/auth/password', { current_password, new_password })).message}/>
        ) : page === 'Settings' ? (
          account?.email === user ? <>
            {account.error ? <section className="account-page">
              <p className="error" role="alert">{account.error}</p>
              <div className="panel account-form"><h2>Current report</h2>{renderScope()}</div>
            </section> : <SettingsView key={user} email={user} profile={profile} scope={renderScope()} openProfile={() => navigate('Profile')}
              properties={hotels.map(item => ({ id: item.id, label: item.property_name || item.name }))}
              onSave={async (display_name, default_property_id) => {
                const updated = await api('/auth/profile', { display_name, default_property_id });
                setAccount({ email: user, profile: updated });
              }}/>}
          </> : <div className="account-page" role="status">Loading settings...</div>
        ) : (
          <section className="dashboard secondary-page" key={page}>
            <h1>{title}</h1>
            {page === 'Inbox' && <div className="panel"><h2>Guest messaging is unavailable</h2><p>This workspace has no connected guest messaging source.</p></div>}
            {page === 'Integrations' && <div className="panel">
              <h2>Property management system</h2>
              <p>{selectedProperty ? [hotelLabel, selectedProperty.provider].filter(Boolean).join(' · ') : 'No PMS property is configured for this account.'}</p>
              {readOnly}
            </div>}
          </section>
        )}
      </main>
    </div>
  );
}
