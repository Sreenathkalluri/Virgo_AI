import { useEffect, useEffectEvent, useMemo, useState } from 'react';
import PmsStatusNotice from './PmsStatusNotice';
import type { Dashboard, DatasetStatus } from './Interface';
import type { PacingReport } from './OccupancyPacing';
import PortfolioOccupancyTrend from './PortfolioOccupancyTrend';
import ReportDatePicker from './ReportDatePicker';
import PortfolioPropertyPicker from './PortfolioPropertyPicker';
import { NavigationIcon } from './WorkspaceNavigation';
import { readPortfolioSelection, savePortfolioSelection } from './workspaceView';

type Property = { id: string; name: string; property_name?: string; provider?: string; integration?: { display_name: string } };
type PropertyReport = { property: Property; report: Dashboard | null; loading?: boolean };
type Metric = { label: string; value: (report: Dashboard) => number | null | undefined };

const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const signedNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1, signDisplay: 'exceptZero' });
const financeBases: Record<string, string> = {
  consumed_net_order_items: 'Consumed order items',
  posted_revenue_accounts_by_service_date: 'Posted revenue by service date',
  signed_charged_payments: 'Charged payments',
  signed_posted_payment_transactions_by_service_date: 'Posted payments by service date',
};

function covered(status?: DatasetStatus) {
  return status?.available !== false && status?.complete !== false;
}

const booked: Metric = { label: 'Booked rooms', value: report =>
  covered(report.dataStatus?.occupancy) ? report.kpis.roomsOccupied : null };
const unbooked: Metric = { label: 'Unbooked rooms', value: report =>
  covered(report.dataStatus?.occupancy) ? report.kpis.roomsAvailable : null };
const metrics: Metric[] = [
  booked, unbooked,
  { label: 'Reservations', value: report => covered(report.reservationActivity?.status) ? report.reservationActivity?.total : null },
  { label: 'Bookings created in cached stays', value: report =>
    report.bookingActivity?.status.available !== false ? report.bookingActivity?.count : null },
  { label: 'Arrivals', value: report => covered(report.dataStatus?.arrivals) ? report.arrivalsToday : null },
  { label: 'Departures', value: report => covered(report.dataStatus?.departures) ? report.departuresToday : null },
];

function capacity(report: Dashboard) {
  const occupied = booked.value(report);
  if (occupied == null) return null;
  if (report.kpis.usableRoomNights != null) return report.kpis.usableRoomNights;
  const available = unbooked.value(report);
  if (available == null || report.occupancyBasis === 'mews_confirmed_reservations_over_usable_accommodation') return null;
  return occupied + available;
}

const occupancyMetric: Metric = { label: 'Booked occupancy', value: report =>
  covered(report.dataStatus?.occupancy) ? report.kpis.occupancyToday : null };
const comparisonMetrics = [occupancyMetric, booked, unbooked];
const checkIns = metrics[4];
const checkOuts = metrics[5];
const reservationsMetric = metrics[2];
const propertyMetrics = [booked, unbooked, reservationsMetric, checkIns, checkOuts];
const propertiesPerPage = 6;
const maxConcurrentReports = 4;
const pendingSyncErrors = new Set([
  'cache_warming', 'event_refresh_pending', 'summary_refresh_pending',
  'financial_history_warming', 'provider_rate_limited',
]);

function propertyName(property: Property) {
  return property.property_name || property.name;
}

function providerName(property: Property) {
  return property.integration?.display_name || (property.property_name ? property.name : property.provider) || 'PMS';
}

function metricValue(report: Dashboard | null, metric: Metric) {
  return report ? metric.value(report) ?? null : null;
}

function PropertyCard({ row, benchmark, onOpen }: {
  row: PropertyReport; benchmark: number | null; onOpen: (id: string) => void;
}) {
  const { property, report } = row;
  const occupancy = metricValue(report, occupancyMetric);
  const health = reportStatus(report, row.loading);
  const revenue = report?.financial?.revenue;
  const revenueValue = financeCell(report, 'revenue');
  return <article className="portfolio-property-card">
    <header className="portfolio-property-heading">
      <div>
        <h3><button type="button" onClick={() => onOpen(property.id)}>{propertyName(property)}
          <NavigationIcon name="Chevron"/>
        </button></h3>
        <div className="portfolio-property-meta">
          <span className="portfolio-provider">{providerName(property)}</span>
          <span className="portfolio-report-health" data-tone={health.tone}><span aria-hidden="true"/>{health.label}</span>
        </div>
      </div>
    </header>
    <div className="portfolio-property-occupancy">
      <div><span>Booked occupancy</span><strong>{occupancy == null ? '—' : number.format(occupancy) + '%'}</strong></div>
      <div className="portfolio-bar-track" aria-hidden="true">
        {occupancy != null && <span className="portfolio-bar-fill" style={{ width: `${Math.max(0, Math.min(100, occupancy))}%` }}/>}
        {benchmark != null && occupancy != null && <span className="portfolio-bar-marker"
          style={{ left: `${Math.min(100, benchmark)}%` }}/>}
      </div>
      {benchmark != null && occupancy != null && <small>
        {signedNumber.format(Math.round((occupancy - benchmark) * 10) / 10)} pp vs. portfolio
      </small>}
    </div>
    <dl className="portfolio-property-metrics">
      {propertyMetrics.map(metric => {
        const value = metricValue(report, metric);
        return <div key={metric.label}><dt>{metric.label}</dt><dd>{value == null ? '—' : number.format(value)}</dd></div>;
      })}
      <div><dt>Revenue</dt><dd title={financeBasis(revenue?.basis)}>{revenueValue}</dd></div>
    </dl>
  </article>;
}

function PropertyComparison({ rows, portfolioOccupancy, benchmarkCoverage, onOpen }: {
  rows: PropertyReport[]; portfolioOccupancy: number | null; benchmarkCoverage: number; onOpen: (id: string) => void;
}) {
  const [metricLabel, setMetricLabel] = useState(occupancyMetric.label);
  const [page, setPage] = useState(0);
  const metric = comparisonMetrics.find(item => item.label === metricLabel) ?? occupancyMetric;
  const ranked = [...rows].sort((a, b) =>
    (metricValue(b.report, metric) ?? -Infinity) - (metricValue(a.report, metric) ?? -Infinity)
    || propertyName(a.property).localeCompare(propertyName(b.property)));
  const pageCount = Math.ceil(ranked.length / propertiesPerPage);
  const activePage = Math.min(page, pageCount - 1);
  const start = activePage * propertiesPerPage;
  return <section className="panel portfolio-comparison" aria-labelledby="portfolio-comparison-heading">
    <div className="panel-heading">
      <div>
        <h2 id="portfolio-comparison-heading">Room performance</h2>
        {portfolioOccupancy != null && <p>Portfolio benchmark {number.format(portfolioOccupancy)}% · {benchmarkCoverage}/{rows.length} properties</p>}
      </div>
      <label className="portfolio-comparison-select">Rank by
        <select name="portfolio-comparison-metric" value={metric.label} onChange={event => {
          setMetricLabel(event.target.value);
          setPage(0);
        }}>
          {comparisonMetrics.map(item => <option key={item.label}>{item.label}</option>)}
        </select>
      </label>
    </div>
    <div className="portfolio-property-grid">
      {ranked.slice(start, start + propertiesPerPage).map(row =>
        <PropertyCard key={row.property.id} row={row} benchmark={portfolioOccupancy} onOpen={onOpen}/>)}
    </div>
    {pageCount > 1 && <div className="portfolio-pagination">
      <span role="status">{start + 1}–{Math.min(start + propertiesPerPage, rows.length)} of {rows.length} properties</span>
      <div>
        <button className="chat-action" disabled={activePage === 0} onClick={() => setPage(activePage - 1)}>Previous</button>
        <button className="chat-action" disabled={activePage === pageCount - 1} onClick={() => setPage(activePage + 1)}>Next</button>
      </div>
    </div>}
  </section>;
}

function RoomSummary({ rows, occupancy, bookedRooms, usableRooms, coverage }: {
  rows: PropertyReport[]; occupancy: number | null; bookedRooms: number; usableRooms: number; coverage: number;
}) {
  const remaining = Math.max(0, usableRooms - bookedRooms);
  const aboveCapacity = Math.max(0, bookedRooms - usableRooms);
  const ring = Math.max(0, Math.min(100, occupancy ?? 0));
  return <section className="panel portfolio-capacity" aria-labelledby="portfolio-capacity-heading">
    <div className="panel-heading">
      <div><h2 id="portfolio-capacity-heading">Room capacity</h2><p>{coverage}/{rows.length} hotels reporting</p></div>
    </div>
    {occupancy == null ? <p className="panel-footnote">Usable room capacity is unavailable.</p> :
      <>
        <p className="portfolio-capacity-total"><strong>{number.format(usableRooms)}</strong> usable rooms</p>
        <div className="portfolio-capacity-meter" aria-hidden="true">
          <span style={{ width: `${ring}%` }}/>
        </div>
        <dl className="portfolio-capacity-legend">
          <div><dt><span className="portfolio-arrivals" aria-hidden="true"/>Booked</dt><dd>{number.format(bookedRooms)}</dd></div>
          <div><dt><span className="portfolio-capacity-open" aria-hidden="true"/>Remaining capacity</dt><dd>{number.format(remaining)}</dd></div>
          {aboveCapacity > 0 && <div><dt>Bookings above capacity</dt><dd>{number.format(aboveCapacity)}</dd></div>}
        </dl>
      </>}
  </section>;
}

function AvailabilitySummary({ rows }: { rows: PropertyReport[] }) {
  const availability = rows.flatMap(({ property, report }) => {
    const rooms = report ? unbooked.value(report) : null;
    return rooms == null ? [] : [{ property, rooms }];
  }).sort((a, b) => b.rooms - a.rooms);
  const total = availability.reduce((sum, item) => sum + item.rooms, 0);
  return <section className="metric-card portfolio-answer">
    <div className="metric-heading"><h2 className="metric-label">Unbooked rooms</h2>
      <span className="metric-icon"><NavigationIcon name="Property"/></span></div>
    <strong>{availability.length ? number.format(total) : '—'}</strong>
    <p className="muted">{availability.length}/{rows.length} hotels
      {total > 0 && <> · {number.format(100 * availability[0].rooms / total)}% at {propertyName(availability[0].property)}</>}
    </p>
  </section>;
}

function PropertyIdentity({ property, onOpen }: { property: Property; onOpen: (id: string) => void }) {
  return <div className="portfolio-table-property">
    <button className="text-button" type="button" onClick={() => onOpen(property.id)}>{propertyName(property)}</button>
    <small>{providerName(property)}</small>
  </div>;
}

function FrontDesk({ rows, onOpen }: { rows: PropertyReport[]; onOpen: (id: string) => void }) {
  const complete = rows.filter(({ report }) => metricValue(report, checkIns) != null && metricValue(report, checkOuts) != null);
  const arrivals = summarize(complete, checkIns);
  const departures = summarize(complete, checkOuts);
  return <section className="panel portfolio-movements" aria-labelledby="portfolio-movements-heading">
    <div className="panel-heading">
      <div><h3 id="portfolio-movements-heading">Front desk</h3>
        <p>{complete.length} of {rows.length} properties reporting both counts</p></div>
    </div>
    <div className="answer-table portfolio-data-table" role="region" aria-labelledby="portfolio-movements-heading" tabIndex={0}>
      <table>
        <thead><tr><th scope="col">Property</th><th scope="col" data-align="right">Check-ins</th>
          <th scope="col" data-align="right">Check-outs</th></tr></thead>
        <tbody>{rows.map(({ property, report }) => <tr key={property.id}>
          <th scope="row"><PropertyIdentity property={property} onOpen={onOpen}/></th>
          {[checkIns, checkOuts].map(metric => {
            const value = metricValue(report, metric);
            return <td key={metric.label} data-align="right" data-missing={value == null}>
              {value == null ? '—' : number.format(value)}
            </td>;
          })}
        </tr>)}</tbody>
        <tfoot><tr><th scope="row">Reported totals{complete.length < rows.length && <small>Complete reports</small>}</th>
          <td data-align="right">{arrivals.value}</td><td data-align="right">{departures.value}</td>
        </tr></tfoot>
      </table>
    </div>
  </section>;
}

function summarize(rows: PropertyReport[], metric: Metric) {
  let count = 0;
  let total = 0;
  for (const { report } of rows) {
    const value = report && metric.value(report);
    if (value == null) continue;
    total += value;
    count += 1;
  }
  return { value: count ? number.format(total) : '—', count, total };
}

function amounts(totals: Record<string, string | number>) {
  return Object.entries(totals).map(([currency, amount]) =>
    new Intl.NumberFormat(undefined, { style: 'currency', currency }).format(Number(amount))).join(' · ');
}

function financeBasis(basis?: string) {
  return basis ? financeBases[basis] ?? basis.replaceAll('_', ' ') : undefined;
}

function FinancialSummary({ rows, metric }: { rows: PropertyReport[]; metric: 'revenue' | 'payments' }) {
  const groups = new Map<string, { count: number; totals: Record<string, number> }>();
  let count = 0;
  for (const { report } of rows) {
    const finance = report?.financial?.[metric];
    if (!finance?.totals || !finance.basis || !covered(finance.status)) continue;
    const group = groups.get(finance.basis) ?? { count: 0, totals: {} };
    groups.set(finance.basis, group);
    count += 1;
    group.count += 1;
    for (const [currency, amount] of Object.entries(finance.totals)) {
      group.totals[currency] = (group.totals[currency] ?? 0) + Number(amount);
    }
  }
  return <section className="portfolio-financial-summary">
    <div className="panel-heading">
      <div><h4>{metric === 'revenue' ? 'Revenue' : 'Payments'}</h4>
        <p>{count} of {rows.length} properties reporting</p></div>
    </div>
    {groups.size === 0 ? <p>No figures available for this date.</p> :
      <ul>{Array.from(groups, ([basis, { count, totals }]) => <li key={basis}>
        <strong>{amounts(totals) || 'No matching transactions'}</strong>
        <small>{financeBasis(basis)}{groups.size > 1 && ` · ${count} ${count === 1 ? 'property' : 'properties'}`}</small>
      </li>)}</ul>}
  </section>;
}

function financeCell(report: Dashboard | null, metric: 'revenue' | 'payments') {
  const finance = report?.financial?.[metric];
  return finance?.totals && covered(finance.status) ? amounts(finance.totals) || 'No transactions' : '—';
}

function reportDatasets(report: Dashboard) {
  return [
    ['Occupancy', report.dataStatus?.occupancy],
    ['Reservations', report.reservationActivity?.status],
    ['Bookings', report.bookingActivity?.status],
    ['Arrivals', report.dataStatus?.arrivals],
    ['Departures', report.dataStatus?.departures],
    ['Revenue', report.financial?.revenue?.status],
    ['Payments', report.financial?.payments?.status],
  ] as const;
}

function staleData(status?: DatasetStatus) {
  return status?.source !== 'daily_history' && (status?.fresh === false || Boolean(status?.error));
}

function reportStatus(report: Dashboard | null, loading = false) {
  if (loading) return { label: 'Loading', tone: 'neutral' };
  if (!report) return { label: 'Unavailable', tone: 'error' };
  const datasets = reportDatasets(report);
  const incomplete = datasets.some(([, status]) => !covered(status))
    || metricValue(report, occupancyMetric) == null
    || propertyMetrics.some(metric => metricValue(report, metric) == null);
  const stale = datasets.some(([, status]) => staleData(status));
  if (incomplete && stale) return { label: 'Partial · last synced', tone: 'warning' };
  if (incomplete) return { label: 'Partial report', tone: 'warning' };
  return stale ? { label: 'Last synced data', tone: 'warning' } : { label: 'Available', tone: 'neutral' };
}

function PortfolioInsights({ rows, benchmark, priorBookings, onOpen }: {
  rows: PropertyReport[]; benchmark: number | null; priorBookings?: Map<string, number>; onOpen: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const alerts = rows.flatMap(({ property, report, loading }) => {
    if (loading) return [];
    const health = reportStatus(report);
    if (!report) return [{ property, tone: health.tone, detail: 'Report unavailable' }];
    const datasets = reportDatasets(report);
    const missing = datasets.filter(([, status]) => !covered(status)).map(([label]) => label.toLowerCase());
    const stale = datasets.filter(([, status]) => covered(status) && staleData(status)).map(([label]) => label.toLowerCase());
    const occupancy = metricValue(report, occupancyMetric);
    const notes = [];
    if (missing.length) notes.push(`Incomplete data for ${missing.join(', ')}`);
    else if (health.label.startsWith('Partial')) notes.push('Some room or front desk figures are missing');
    if (stale.length) notes.push(`Last synced figures for ${stale.join(', ')}`);
    if (rows.length > 1 && benchmark != null && occupancy != null && benchmark - occupancy >= 10)
      notes.push(`${number.format(benchmark - occupancy)} pp below portfolio occupancy`);
    const before = priorBookings?.get(property.id);
    const after = completeBookingCount(report);
    if (before != null && after != null && Math.abs(after - before) >= Math.max(5, before * .2))
      notes.push(`Bookings created changed by ${signedNumber.format(after - before)} since the previous refresh`);
    return notes.length ? [{ property, tone: 'warning', detail: notes.join('. ') }] : [];
  }).sort((a, b) => Number(b.tone === 'error') - Number(a.tone === 'error'));
  return <section className="panel portfolio-insights" aria-labelledby="portfolio-insights-heading">
    <div className="panel-heading">
      <div><h2 id="portfolio-insights-heading">Needs attention</h2><p>{alerts.length} of {rows.length} properties</p></div>
    </div>
    {!alerts.length ? <p className="panel-footnote">{rows.some(row => row.loading)
      ? 'Checking reports…' : 'No coverage or occupancy flags for this date.'}</p> :
      <ul>{alerts.slice(0, expanded ? undefined : 3).map(({ property, tone, detail }) => <li key={property.id} data-tone={tone}>
        <span className="portfolio-report-health" data-tone={tone}><span aria-hidden="true"/>
          <span className="sr-only">{tone === 'error' ? 'Unavailable' : 'Attention'}</span>
        </span>
        <div><button type="button" className="text-button" onClick={() => onOpen(property.id)}>{propertyName(property)}</button>
          <p>{detail}</p></div>
      </li>)}</ul>}
    {alerts.length > 3 && <button type="button" className="chat-action" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>{expanded ? 'Show fewer' : `Show all ${alerts.length}`}</button>}
  </section>;
}

function completeBookingCount(report: Dashboard | null) {
  const activity = report?.bookingActivity;
  return activity && covered(activity.status) && !staleData(activity.status) ? activity.count : null;
}

function PropertyFinance({ rows, onOpen }: { rows: PropertyReport[]; onOpen: (id: string) => void }) {
  return <section className="portfolio-property-finance" aria-labelledby="portfolio-property-finance-heading">
    <div className="panel-heading"><h4 id="portfolio-property-finance-heading">Financials by property</h4></div>
    <div className="answer-table portfolio-data-table" role="region" aria-labelledby="portfolio-property-finance-heading" tabIndex={0}>
      <table>
        <thead><tr><th scope="col">Property</th><th scope="col" data-align="right">Revenue</th>
          <th scope="col" data-align="right">Payments</th></tr></thead>
        <tbody>{rows.map(({ property, report }) => <tr key={property.id}>
          <th scope="row"><PropertyIdentity property={property} onOpen={onOpen}/></th>
          {(['revenue', 'payments'] as const).map(metric => {
            const amount = financeCell(report, metric);
            return <td key={metric} data-align="right" data-missing={amount === '—'}><strong>{amount}</strong>
              {amount !== '—' && <small>{financeBasis(report?.financial?.[metric]?.basis)}</small>}</td>;
          })}
        </tr>)}</tbody>
      </table>
    </div>
  </section>;
}

export default function PortfolioDashboard({ account, properties, initialDate, loadReport, loadPacing, onOpenProperty }: {
  account: string;
  properties: Property[];
  initialDate: string;
  loadReport: (hotel: string, date: string, signal: AbortSignal) => Promise<Dashboard>;
  loadPacing: (hotel: string, date: string, signal: AbortSignal) => Promise<PacingReport>;
  onOpenProperty: (hotel: string, date: string) => void;
}) {
  const [selection, setSelection] = useState(() => readPortfolioSelection(account));
  const date = selection?.date ?? initialDate;
  const selectedHotels = selection?.hotels ?? null;
  const [revision, setRevision] = useState(0);
  const [dismissedNotice, setDismissedNotice] = useState<string>();
  const scopedProperties = useMemo(() => {
    if (!selectedHotels?.length) return properties;
    const selected = new Set(selectedHotels);
    const authorized = properties.filter(property => selected.has(property.id));
    return authorized.length ? authorized : properties;
  }, [selectedHotels, properties]);
  function changeSelection(nextDate: string, hotels: string[] | null) {
    const selected = { date: nextDate, hotels };
    setSelection(selected);
    savePortfolioSelection(account, selected);
  }
  const [result, setResult] = useState<{
    date: string; properties: Property[]; revision: number; rows: PropertyReport[]; priorBookings?: Map<string, number>;
  }>();
  const requestReport = useEffectEvent(loadReport);
  const currentResult = result?.date === date && result.properties === scopedProperties ? result : null;
  const rows = currentResult?.rows ?? null;
  const refreshing = currentResult != null && currentResult.revision !== revision;
  const trendHotels = useMemo(() => scopedProperties.map(property => ({
    id: property.id, label: propertyName(property), provider: providerName(property),
  })), [scopedProperties]);
  const reportNight = useMemo(() => new Map((rows ?? []).flatMap(({ property, report }) => {
    const value = metricValue(report, occupancyMetric);
    return value == null ? [] : [[property.id, { value, fresh: report?.dataStatus?.occupancy?.fresh === true }] as const];
  })), [rows]);

  useEffect(() => {
    if (!scopedProperties.length) return;
    const controller = new AbortController();
    const reports: PropertyReport[] = scopedProperties.map(property => ({ property, report: null, loading: true }));
    let next = 0;
    let remaining = reports.length;

    async function loadNext() {
      while (next < reports.length && !controller.signal.aborted) {
        const index = next++;
        const { property } = reports[index];
        let report: Dashboard | null = null;
        try {
          const response = await requestReport(property.id, date, controller.signal);
          if (response.date === date) report = response;
        } catch {
          // A failed property should not hold up the other reports.
        }
        if (controller.signal.aborted) return;
        reports[index] = { property, report };
        const complete = --remaining === 0;
        const snapshot = [...reports];
        setResult(previous => {
          const isRefresh = previous?.date === date && previous.properties === scopedProperties
            && previous.revision !== revision;
          if (isRefresh && !complete) return previous;
          const priorBookings = new Map<string, number>();
          if (isRefresh) {
            for (const { property, report } of previous.rows) {
              const count = completeBookingCount(report);
              if (count != null) priorBookings.set(property.id, count);
            }
          }
          return { date, properties: scopedProperties, revision, rows: snapshot, priorBookings };
        });
      }
    }
    for (let worker = 0; worker < Math.min(maxConcurrentReports, reports.length); worker++) void loadNext();
    return () => controller.abort();
  }, [date, scopedProperties, revision]);

  const loaded = rows?.filter(row => row.report).length ?? 0;
  const pending = rows?.filter(row => row.loading).length ?? scopedProperties.length;
  const waitingForSync = rows?.filter(({ report }) => report && (
    report.availabilitySync === 'queued' || report.availabilitySync === 'rate_limited'
    || reportDatasets(report).some(([, status]) => status?.error && pendingSyncErrors.has(status.error))
  )).length ?? 0;
  const fetching = pending > 0 || refreshing;
  const noticeKey = JSON.stringify([date, revision, scopedProperties.map(property => property.id), fetching]);
  const showNotice = (fetching || waitingForSync > 0) && dismissedNotice !== noticeKey;
  const occupancyRows = rows?.filter(({ report }) => report && capacity(report) != null) ?? [];
  const bookedRooms = summarize(occupancyRows, booked).total;
  const usableRooms = occupancyRows.reduce((total, { report }) => total + (report ? capacity(report) ?? 0 : 0), 0);
  const occupancy = usableRooms ? 100 * bookedRooms / usableRooms : null;
  const openProperty = (id: string) => onOpenProperty(id, date);

  return <section className="dashboard briefing-layout portfolio-dashboard" aria-labelledby="portfolio-dashboard-heading">
    <header className="page-heading portfolio-page-heading">
      <div>
        <h1 id="portfolio-dashboard-heading">Portfolio Overview</h1>
        <p role={showNotice ? undefined : 'status'}>
          {!properties.length ? 'No PMS properties are available.' : <>
            {refreshing ? 'Refreshing…' : pending
              ? `Loading reports… ${scopedProperties.length - pending}/${scopedProperties.length} checked`
              : loaded < scopedProperties.length ? `${loaded} of ${scopedProperties.length} reports loaded`
                : `${loaded} ${loaded === 1 ? 'property' : 'properties'} reporting`}
          </>}
        </p>
      </div>
      <div className="portfolio-dashboard-controls">
        <PortfolioPropertyPicker properties={properties} selected={scopedProperties.map(property => property.id)}
          onChange={ids => changeSelection(date, ids.length === properties.length ? null : ids)}/>
        <ReportDatePicker value={date} disabled={!scopedProperties.length}
          onChange={nextDate => changeSelection(nextDate, selectedHotels)}/>
        <button className="chat-action" type="button" disabled={!rows || pending > 0 || refreshing} aria-busy={refreshing}
          onClick={() => setRevision(value => value + 1)}>
          <NavigationIcon name="Refresh"/>Refresh
        </button>
      </div>
    </header>
    {showNotice && <PmsStatusNotice fetching={fetching}
      message={refreshing ? 'Showing the last loaded reports during refresh.'
          : fetching ? `${scopedProperties.length - pending} of ${scopedProperties.length} property reports checked`
          : `${waitingForSync} ${waitingForSync === 1 ? 'property needs' : 'properties need'} updated data. Refresh to check again.`}
      onDismiss={() => setDismissedNotice(noticeKey)}/>}
    {!rows && scopedProperties.length > 0 && <div className="portfolio-overview briefing-metrics" aria-hidden="true">
      {Array.from({ length: 5 }, (_, index) => <div key={index}
        className={index === 0 ? 'metric-card portfolio-answer portfolio-occupancy-summary' : 'metric-card portfolio-answer'}>
        <span className="skeleton-line dashboard-placeholder-label"/>
        <span className="skeleton-line dashboard-placeholder-value"/>
        <span className="skeleton-line skeleton-short"/>
      </div>)}
    </div>}
    {rows && pending === 0 && loaded === 0 && <p className="panel portfolio-load-error" role="status">
      Reports are unavailable for the selected properties. Refresh to try again.
    </p>}
    {rows && <section className="portfolio-overview briefing-metrics" aria-label="Selected-date totals">
        <section className="metric-card portfolio-answer portfolio-occupancy-summary">
          <div className="metric-heading"><h2 className="metric-label">Booked occupancy</h2>
            <span className="metric-icon"><NavigationIcon name="Compare"/></span></div>
          <strong>{occupancy == null ? '—' : number.format(occupancy) + '%'}</strong>
          <p className="muted">{occupancyRows.length}/{rows.length} hotels · Weighted by usable rooms</p>
        </section>
        <AvailabilitySummary rows={rows}/>
        {([
          [reservationsMetric, 'Reservations', 'Reservations'],
          [checkIns, 'Scheduled check-ins', 'Arrivals'],
          [checkOuts, 'Scheduled check-outs', 'Departures'],
        ] as const).map(([metric, label, icon]) => {
          const total = summarize(rows, metric);
          return <section className="metric-card portfolio-answer" key={metric.label}>
            <div className="metric-heading"><h2 className="metric-label">{label}</h2>
              <span className="metric-icon"><NavigationIcon name={icon}/></span></div>
            <strong>{total.value}</strong><p className="muted">{total.count}/{rows.length} hotels</p>
          </section>;
        })}
    </section>}
    {trendHotels.length > 0 && <div className="briefing-panels portfolio-primary-charts">
      {rows && <PortfolioInsights rows={rows} benchmark={pending ? null : occupancy}
        priorBookings={currentResult?.priorBookings} onOpen={openProperty}/>}
      <PortfolioOccupancyTrend hotels={trendHotels} date={date} revision={revision} reportNight={reportNight} load={loadPacing}/>
      {rows && <RoomSummary rows={rows} occupancy={occupancy} bookedRooms={bookedRooms}
        usableRooms={usableRooms} coverage={occupancyRows.length}/>}
    </div>}
    {rows && <>
      <section className="portfolio-analysis" aria-label="Property performance">
        <PropertyComparison key={JSON.stringify(scopedProperties.map(property => property.id))}
          rows={rows} portfolioOccupancy={occupancy} benchmarkCoverage={occupancyRows.length} onOpen={openProperty}/>
        <div className="portfolio-operations-grid">
          <FrontDesk rows={rows} onOpen={openProperty}/>
          <section className="panel portfolio-finance-section" aria-labelledby="portfolio-finance-heading">
            <h3 id="portfolio-finance-heading">Finance</h3>
            <div className="dashboard-grid portfolio-finance">
              <FinancialSummary rows={rows} metric="revenue"/>
              <FinancialSummary rows={rows} metric="payments"/>
            </div>
            <PropertyFinance rows={rows} onOpen={openProperty}/>
          </section>
        </div>
      </section>
      <details className="panel portfolio-detail">
        <summary>
          <span id="portfolio-property-breakdown">Property data and coverage</span>
          <span className="portfolio-coverage-count">{loaded} of {rows.length} reports loaded</span>
          <NavigationIcon name="Chevron"/>
        </summary>
          <div className="answer-table portfolio-data-table portfolio-coverage-table" tabIndex={0} role="region" aria-labelledby="portfolio-property-breakdown">
            <table>
              <colgroup span={1}/><colgroup span={3}/><colgroup span={4}/><colgroup span={2}/><colgroup span={1}/>
              <thead>
                <tr className="portfolio-coverage-groups">
                  <th rowSpan={2} scope="col">Property</th>
                  <th colSpan={3} scope="colgroup">Room performance</th>
                  <th colSpan={4} scope="colgroup">Reservation activity</th>
                  <th colSpan={2} scope="colgroup">Finance</th>
                  <th rowSpan={2} scope="col">Report status</th>
                </tr>
                <tr>
                  <th scope="col" data-align="right">Booked occupancy</th>
                  {metrics.map(metric => <th scope="col" data-align="right" key={metric.label}>
                    {metric.label === 'Bookings created in cached stays' ? <abbr title={metric.label}>Bookings created</abbr> : metric.label}
                  </th>)}
                  <th scope="col" data-align="right">Revenue</th><th scope="col" data-align="right">Payments</th>
                </tr>
              </thead>
              <tbody>{rows.map(({ property, report, loading }) => {
                const propertyOccupancy = report && occupancyMetric.value(report);
                const health = reportStatus(report, loading);
                return <tr key={property.id}>
                  <th scope="row"><PropertyIdentity property={property} onOpen={openProperty}/></th>
                  <td data-align="right" data-missing={propertyOccupancy == null}>{propertyOccupancy == null ? '—' : number.format(propertyOccupancy) + '%'}</td>
                  {metrics.map(metric => {
                    const value = report && metric.value(report);
                    return <td data-align="right" data-missing={value == null} key={metric.label}>{value == null ? '—' : number.format(value)}</td>;
                  })}
                  <td data-align="right">{financeCell(report, 'revenue')}</td><td data-align="right">{financeCell(report, 'payments')}</td>
                  <td><span className="portfolio-report-health" data-tone={health.tone}><span aria-hidden="true"/>{health.label}</span></td>
                </tr>;
              })}</tbody>
              <tfoot><tr><th scope="row">Reported totals</th>
                <td data-align="right">{occupancy == null ? '—' : number.format(occupancy) + '%'}<small>Weighted</small></td>
                {metrics.map(metric => <td data-align="right" key={metric.label}>{summarize(rows, metric).value}</td>)}
                <td colSpan={2}>See Finance</td><td/>
              </tr></tfoot>
            </table>
          </div>
      </details>
    </>}
  </section>;
}
