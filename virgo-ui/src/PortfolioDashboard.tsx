import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react';
import type { Dashboard, DatasetStatus } from './Interface';
import type { PacingReport } from './OccupancyPacing';
import PortfolioOccupancyTrend from './PortfolioOccupancyTrend';
import ReportDatePicker from './ReportDatePicker';
import { NavigationIcon } from './WorkspaceNavigation';

type Property = { id: string; name: string; property_name?: string; provider?: string; integration?: { display_name: string } };
type PropertyReport = { property: Property; report: Dashboard | null };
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
const analysisViews = ['Room performance', 'Front desk', 'Finance'] as const;

function propertyName(property: Property) {
  return property.property_name || property.name;
}

function providerName(property: Property) {
  return property.integration?.display_name || 'PMS';
}

function PropertyComparison({ rows, portfolioOccupancy, benchmarkCoverage }: {
  rows: PropertyReport[]; portfolioOccupancy: number | null; benchmarkCoverage: number;
}) {
  const [metricLabel, setMetricLabel] = useState(occupancyMetric.label);
  const metric = comparisonMetrics.find(item => item.label === metricLabel) ?? occupancyMetric;
  const isOccupancy = metric === occupancyMetric;
  const ranked = rows.map(({ property, report }) => ({
    property, value: report ? metric.value(report) ?? null : null,
  })).sort((a, b) => (b.value ?? -Infinity) - (a.value ?? -Infinity));
  const available = ranked.filter(row => row.value != null).length;
  const benchmark = isOccupancy ? portfolioOccupancy : null;
  const scale = Math.max(isOccupancy ? 100 : 1, ranked[0]?.value ?? 0, benchmark ?? 0);
  const unit = isOccupancy ? '%' : '';
  return <section className="panel portfolio-comparison" aria-labelledby="portfolio-comparison-heading">
    <div className="panel-heading">
      <div>
        <h2 id="portfolio-comparison-heading">Room performance by hotel</h2>
        <p>{available}/{rows.length} hotels reporting</p>
      </div>
      <label className="portfolio-comparison-select">Compare by
        <select name="portfolio-comparison-metric" value={metric.label} onChange={event => setMetricLabel(event.target.value)}>
          {comparisonMetrics.map(item => <option key={item.label}>{item.label}</option>)}
        </select>
      </label>
    </div>
    {benchmark != null && <p className="portfolio-benchmark">Portfolio occupancy <strong>{number.format(benchmark)}%</strong>
      <span> · Weighted by usable rooms across {benchmarkCoverage} of {rows.length} properties</span></p>}
    <ul className="portfolio-bars">
      {ranked.map(({ property, value }) => <li key={property.id}>
        <div className="portfolio-bar-label"><strong>{propertyName(property)}</strong><span>{providerName(property)}</span></div>
        {value != null ? <>
          <div className="portfolio-bar-track" aria-hidden="true">
            <span className="portfolio-bar-fill" style={{ width: `${100 * value / scale}%` }}/>
            {benchmark != null && <span className="portfolio-bar-marker" style={{ left: `${100 * benchmark / scale}%` }}/>}
          </div>
          <div className="portfolio-bar-value">
            <strong>{number.format(value)}{unit}</strong>
            {benchmark != null && <small>{signedNumber.format(Math.round((value - benchmark) * 10) / 10)} pp
              <span className="sr-only"> versus portfolio occupancy</span></small>}
          </div>
        </> : <span className="muted portfolio-bar-empty">Unavailable</span>}
      </li>)}
    </ul>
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
    <div className="occupancy-gauge portfolio-gauge">
      <svg viewBox="0 0 160 160" aria-hidden="true">
        <circle className="gauge-track" cx="80" cy="80" r="64"/>
        {ring > 0 && <circle className="gauge-value" cx="80" cy="80" r="64" pathLength="100"
          strokeDasharray={`${ring} 100`} transform="rotate(-90 80 80)"/>}
      </svg>
      <div><strong>{occupancy == null ? '—' : number.format(occupancy) + '%'}</strong><span>Booked occupancy</span></div>
    </div>
    {occupancy == null ? <p className="panel-footnote">Usable room capacity is unavailable.</p> :
      <dl className="portfolio-capacity-legend">
        <div><dt><span className="portfolio-arrivals" aria-hidden="true"/>Booked</dt><dd>{number.format(bookedRooms)}</dd></div>
        <div><dt><span className="portfolio-capacity-open" aria-hidden="true"/>Remaining capacity</dt><dd>{number.format(remaining)}</dd></div>
        {aboveCapacity > 0 && <div><dt>Bookings above capacity</dt><dd>{number.format(aboveCapacity)}</dd></div>}
      </dl>}
  </section>;
}

function AvailabilitySummary({ rows }: { rows: PropertyReport[] }) {
  const availability = rows.flatMap(({ property, report }) => {
    const rooms = report ? unbooked.value(report) : null;
    return rooms == null ? [] : [{ property, rooms }];
  }).sort((a, b) => b.rooms - a.rooms);
  const total = availability.reduce((sum, item) => sum + item.rooms, 0);
  return <section className="metric-card portfolio-answer">
    <h2 className="metric-label">Unbooked rooms</h2>
    <strong>{availability.length ? number.format(total) : '—'}</strong>
    <p className="muted">{availability.length}/{rows.length} hotels
      {total > 0 && <> · {number.format(100 * availability[0].rooms / total)}% at {propertyName(availability[0].property)}</>}
    </p>
  </section>;
}

function MovementChart({ rows }: { rows: PropertyReport[] }) {
  const arrivalsMetric = metrics[metrics.length - 2];
  const departuresMetric = metrics[metrics.length - 1];
  const movements = rows.flatMap(({ property, report }) => {
    const arrivals = report ? arrivalsMetric.value(report) : null;
    const departures = report ? departuresMetric.value(report) : null;
    return arrivals == null || departures == null ? [] : [{ property, arrivals, departures }];
  });
  movements.sort((a, b) => (b.arrivals + b.departures) - (a.arrivals + a.departures));
  const arrivals = movements.reduce((total, item) => total + item.arrivals, 0);
  const departures = movements.reduce((total, item) => total + item.departures, 0);
  const maxMovements = Math.max(1, (movements[0]?.arrivals ?? 0) + (movements[0]?.departures ?? 0));
  return <section className="panel portfolio-movements" aria-labelledby="portfolio-movements-heading">
    <div className="panel-heading">
      <div><h2 id="portfolio-movements-heading">Front desk workload</h2>
        <p>{movements.length}/{rows.length} hotels reporting both counts</p></div>
    </div>
    {movements.length > 0 && <>
      <ul className="portfolio-legend">
        <li><span className="portfolio-arrivals" aria-hidden="true"/>{number.format(arrivals)} check-ins</li>
        <li><span className="portfolio-departures" aria-hidden="true"/>{number.format(departures)} check-outs</li>
      </ul>
      <ul className="portfolio-bars">
        {movements.map(({ property, arrivals, departures }) => <li key={property.id}>
          <div className="portfolio-bar-label"><strong>{propertyName(property)}</strong><span>{providerName(property)}</span></div>
          <div className="portfolio-bar-track portfolio-stacked" aria-hidden="true">
            <span className="portfolio-arrivals" style={{ width: `${100 * arrivals / maxMovements}%` }}/>
            <span className="portfolio-departures" style={{ width: `${100 * departures / maxMovements}%` }}/>
          </div>
          <strong className="portfolio-bar-value">
            <span className="portfolio-arrival-value">{number.format(arrivals)}<span className="sr-only"> check-ins</span></span>
            {' / '}
            <span className="portfolio-departure-value">{number.format(departures)}<span className="sr-only"> check-outs</span></span>
          </strong>
        </li>)}
      </ul>
    </>}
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
  return <section className="panel">
    <h2>{metric === 'revenue' ? 'Revenue' : 'Payments'}</h2>
    <p className="muted">{count} of {rows.length} properties with figures</p>
    {groups.size === 0 ? <p>No figures available for this date.</p> :
      <ul className="financial-totals">{Array.from(groups, ([basis, { count, totals }]) => <li key={basis}>
        <span>{financeBases[basis] ?? basis.replaceAll('_', ' ')} · {count} {count === 1 ? 'property' : 'properties'}</span>
        <strong>{amounts(totals) || 'No matching transactions'}</strong>
      </li>)}</ul>}
  </section>;
}

function financeCell(report: Dashboard | null, metric: 'revenue' | 'payments') {
  const finance = report?.financial?.[metric];
  return finance?.totals && covered(finance.status) ? amounts(finance.totals) || 'No transactions' : '—';
}

function reportStatus(report: Dashboard | null) {
  if (!report) return 'Unavailable';
  const statuses = [report.dataStatus?.occupancy, report.reservationActivity?.status,
    report.bookingActivity?.status, report.financial?.revenue?.status, report.financial?.payments?.status];
  const incomplete = statuses.some(status => !covered(status));
  const stale = statuses.some(status => covered(status) && status?.fresh === false);
  if (incomplete && stale) return 'Partial, includes last synced figures';
  if (incomplete) return 'Partial';
  return stale ? 'Includes last synced figures' : 'Available';
}

export default function PortfolioDashboard({ properties, initialDate, loadReport, loadPacing }: {
  properties: Property[];
  initialDate: string;
  loadReport: (hotel: string, date: string, signal: AbortSignal) => Promise<Dashboard>;
  loadPacing: (hotel: string, date: string, signal: AbortSignal) => Promise<PacingReport>;
}) {
  const [date, setDate] = useState(initialDate);
  const [selectedHotels, setSelectedHotels] = useState<Set<string> | null>(null);
  const [draftHotels, setDraftHotels] = useState<Set<string> | null>(null);
  const filterButton = useRef<HTMLButtonElement>(null);
  const [revision, setRevision] = useState(0);
  const [analysisView, setAnalysisView] = useState<(typeof analysisViews)[number]>('Room performance');
  const scopedProperties = useMemo(() => selectedHotels
    ? properties.filter(property => selectedHotels.has(property.id))
    : properties, [selectedHotels, properties]);
  const propertyGroups = new Map<string | undefined, Property[]>();
  for (const property of properties) {
    const group = propertyGroups.get(property.provider);
    if (group) group.push(property);
    else propertyGroups.set(property.provider, [property]);
  }
  const draftCount = draftHotels ? properties.filter(property => draftHotels.has(property.id)).length : 0;
  const [result, setResult] = useState<{ date: string; properties: Property[]; revision: number; rows: PropertyReport[] }>();
  const requestReport = useEffectEvent(loadReport);
  const currentResult = result?.date === date && result.properties === scopedProperties ? result : null;
  const rows = currentResult?.rows ?? null;
  const refreshing = currentResult != null && currentResult.revision !== revision;
  const trendHotels = useMemo(() => scopedProperties.map(property => ({ id: property.id, label: propertyName(property) })), [scopedProperties]);

  useEffect(() => {
    if (!scopedProperties.length) return;
    const controller = new AbortController();
    async function load() {
      const reports: PropertyReport[] = [];
      for (let start = 0; start < scopedProperties.length && !controller.signal.aborted; start += 4) {
        const batch = scopedProperties.slice(start, start + 4);
        const settled = await Promise.allSettled(batch.map(property => requestReport(property.id, date, controller.signal)));
        reports.push(...settled.map((entry, index) => ({
          property: batch[index],
          report: entry.status === 'fulfilled' && entry.value.date === date ? entry.value : null,
        })));
      }
      if (!controller.signal.aborted) setResult({ date, properties: scopedProperties, revision, rows: reports });
    }
    void load();
    return () => controller.abort();
  }, [date, scopedProperties, revision]);

  const loaded = rows?.filter(row => row.report).length ?? 0;
  const occupancyRows = rows?.filter(({ report }) => report && capacity(report) != null) ?? [];
  const bookedRooms = summarize(occupancyRows, booked).total;
  const usableRooms = occupancyRows.reduce((total, { report }) => total + (report ? capacity(report) ?? 0 : 0), 0);
  const occupancy = usableRooms ? 100 * bookedRooms / usableRooms : null;

  function changeDraft(group: Property[], checked: boolean) {
    setDraftHotels(previous => {
      const next = new Set(previous);
      for (const { id } of group) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  function closeFilter() {
    setDraftHotels(null);
    filterButton.current?.focus();
  }

  function applyFilter() {
    if (!draftHotels || !draftCount) return;
    if (draftCount === properties.length) {
      setSelectedHotels(null);
    } else if (draftCount !== scopedProperties.length || scopedProperties.some(property => !draftHotels.has(property.id))) {
      setSelectedHotels(new Set(properties.filter(property => draftHotels.has(property.id)).map(property => property.id)));
    }
    closeFilter();
  }

  return <section className="dashboard portfolio-dashboard" aria-labelledby="portfolio-dashboard-heading">
    <header className="page-heading portfolio-page-heading">
      <div>
        <h1 id="portfolio-dashboard-heading">Multi-property dashboard</h1>
        <p role="status">
          {!properties.length ? 'No PMS properties are available.' : !scopedProperties.length ? 'Select hotels to view their reports.' : !rows ? 'Loading property reports…'
            : refreshing ? 'Refreshing property reports…'
            : loaded === rows.length ? `${loaded} ${loaded === 1 ? 'hotel' : 'hotels'} in this report`
            : `${loaded} of ${rows.length} hotel reports loaded`}
        </p>
      </div>
      <div className="portfolio-dashboard-controls">
        <button ref={filterButton} className="chat-action" type="button" disabled={!properties.length}
          aria-expanded={draftHotels !== null} aria-controls={draftHotels ? 'portfolio-hotel-filter' : undefined}
          onClick={() => setDraftHotels(draftHotels ? null : new Set(scopedProperties.map(property => property.id)))}>
          <NavigationIcon name="Settings"/>
          {scopedProperties.length === properties.length ? 'Filter hotels · All' : `Filter hotels · ${scopedProperties.length}/${properties.length}`}
        </button>
        <ReportDatePicker value={date} disabled={!scopedProperties.length} onChange={setDate}/>
        <button className="chat-action" type="button" disabled={!rows || refreshing} aria-busy={refreshing}
          onClick={() => setRevision(value => value + 1)}>
          <NavigationIcon name="Refresh"/>Refresh
        </button>
      </div>
    </header>
    {draftHotels && <section className="panel portfolio-scope-filter" id="portfolio-hotel-filter"
      aria-labelledby="portfolio-hotel-filter-heading" onKeyDown={event => {
        if (event.key === 'Escape') closeFilter();
      }}>
      <div className="panel-heading">
        <h2 id="portfolio-hotel-filter-heading">PMS and hotels</h2>
        <div className="portfolio-scope-actions">
          <button className="chat-action" type="button" onClick={() => changeDraft(properties, true)}
            disabled={draftCount === properties.length}>Select all</button>
          <button className="chat-action" type="button" onClick={() => changeDraft(properties, false)}
            disabled={draftCount === 0}>Clear selection</button>
        </div>
      </div>
      <div className="portfolio-scope-groups">
        {Array.from(propertyGroups, ([pms, group]) => {
          const count = group.filter(property => draftHotels.has(property.id)).length;
          const label = pms && group[0] ? providerName(group[0]) : 'Unknown PMS';
          return <fieldset key={pms ?? ''} className="portfolio-scope-group">
            <legend>{label}</legend>
            <label className="portfolio-scope-option portfolio-scope-all">
              <input name={`portfolio-provider-${pms ?? "unknown"}`} type="checkbox" checked={count === group.length}
                ref={input => { if (input) input.indeterminate = count > 0 && count < group.length; }}
                onChange={event => changeDraft(group, event.currentTarget.checked)}/>
              All {label} hotels
            </label>
            {group.map(property => <label className="portfolio-scope-option" key={property.id}>
              <input name={`portfolio-property-${property.id}`} type="checkbox" checked={draftHotels.has(property.id)}
                onChange={event => changeDraft([property], event.currentTarget.checked)}/>
              {propertyName(property)}
            </label>)}
          </fieldset>;
        })}
      </div>
      <div className="panel-heading">
        <p className="muted" role="status">{draftCount}/{properties.length} hotels selected</p>
        <div className="portfolio-scope-actions">
          <button className="chat-action" type="button" onClick={closeFilter}>Cancel</button>
          <button className="chat-action portfolio-scope-apply" type="button" disabled={!draftCount}
            onClick={applyFilter}>Apply filter</button>
        </div>
      </div>
    </section>}
    {rows && <section className="portfolio-overview" aria-label="Selected-date totals">
        <AvailabilitySummary rows={rows}/>
        {metrics.filter(metric => ['Reservations', 'Arrivals', 'Departures'].includes(metric.label)).map(metric => {
          const total = summarize(rows, metric);
          return <section className="metric-card portfolio-answer" key={metric.label}>
            <h2 className="metric-label">{metric.label === 'Arrivals' ? 'Scheduled check-ins' : metric.label === 'Departures' ? 'Scheduled check-outs' : metric.label}</h2>
            <strong>{total.value}</strong><p className="muted">{total.count}/{rows.length} hotels</p>
          </section>;
        })}
    </section>}
    {trendHotels.length > 0 && <div className="portfolio-primary-charts">
      <PortfolioOccupancyTrend hotels={trendHotels} date={date} revision={revision} load={loadPacing}/>
      {rows ? <RoomSummary rows={rows} occupancy={occupancy} bookedRooms={bookedRooms} usableRooms={usableRooms} coverage={occupancyRows.length}/> :
        <section className="panel portfolio-capacity"><h2>Room capacity</h2><p className="panel-footnote">Loading room reports…</p></section>}
    </div>}
    {rows && <>
      <section className="portfolio-analysis" aria-label="Hotel analytics">
        <div className="portfolio-analysis-header">
          <h2>Property breakdown</h2>
        <fieldset className="portfolio-analysis-switch">
          <legend className="sr-only">Choose an analytics view</legend>
          {analysisViews.map(view => <label key={view}>
            <input className="sr-only" type="radio" name="portfolio-analysis-view" checked={analysisView === view}
              onChange={() => setAnalysisView(view)}/>
            <span>{view}</span>
          </label>)}
        </fieldset>
        </div>
        <div hidden={analysisView !== 'Room performance'}>
          <PropertyComparison rows={rows} portfolioOccupancy={occupancy} benchmarkCoverage={occupancyRows.length}/>
        </div>
        {analysisView === 'Front desk' && <MovementChart rows={rows}/>}
        {analysisView === 'Finance' && <div className="dashboard-grid portfolio-finance">
          <FinancialSummary rows={rows} metric="revenue"/>
          <FinancialSummary rows={rows} metric="payments"/>
        </div>}
      </section>
      <details className="panel portfolio-detail">
        <summary id="portfolio-property-breakdown">Property data and coverage</summary>
          <div className="answer-table" tabIndex={0} role="region" aria-labelledby="portfolio-property-breakdown">
            <table>
              <thead><tr><th scope="col">Property</th><th scope="col">PMS</th>
                {metrics.map(metric => <th scope="col" key={metric.label}>{metric.label}</th>)}
                <th scope="col">Revenue</th><th scope="col">Payments</th><th scope="col">Report status</th>
              </tr></thead>
              <tbody>{rows.map(({ property, report }) => <tr key={property.id}>
                <th scope="row">{propertyName(property)}</th>
                <td>{providerName(property)}</td>
                {metrics.map(metric => {
                  const value = report && metric.value(report);
                  return <td key={metric.label}>{value == null ? '—' : number.format(value)}</td>;
                })}
                <td>{financeCell(report, 'revenue')}</td><td>{financeCell(report, 'payments')}</td><td>{reportStatus(report)}</td>
              </tr>)}</tbody>
              <tfoot><tr><th scope="row" colSpan={2}>Reported totals</th>
                {metrics.map(metric => <td key={metric.label}>{summarize(rows, metric).value}</td>)}
                <td colSpan={3}>See Finance for grouped totals</td>
              </tr></tfoot>
            </table>
          </div>
      </details>
    </>}
  </section>;
}
