import { useEffect, useEffectEvent, useMemo, useState } from 'react';
import type { PacingReport } from './OccupancyPacing';

type Hotel = { id: string; label: string; provider: string };
type Series = { hotel: Hotel; report: PacingReport | null };
type Props = {
  hotels: Hotel[];
  date: string;
  revision: number;
  reportNight: ReadonlyMap<string, { value: number; fresh: boolean }>;
  load: (hotel: string, date: string, signal: AbortSignal) => Promise<PacingReport>;
};

const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
const signedPoints = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1, signDisplay: 'exceptZero' });
const dateLabel = (day: string) => shortDate.format(new Date(day + 'T00:00:00Z'));
const showPercent = (value: number) => percent.format(value / 100);
const plot = { left: 52, right: 568, top: 16, bottom: 152 };

export default function PortfolioOccupancyTrend({ hotels, date, revision, reportNight, load }: Props) {
  const [primary, setPrimary] = useState(hotels[0]?.id ?? '');
  const [comparisons, setComparisons] = useState(() => [hotels[1]?.id ?? '', '', '']);
  const [nights, setNights] = useState(14);
  const [focusedDay, setFocusedDay] = useState(0);
  const first = hotels.find(hotel => hotel.id === primary) ?? hotels[0];
  const selected = useMemo(() => hotels.length <= 4
    ? hotels.map((hotel, color) => ({ hotel, color }))
    : [first, ...comparisons.map(id => hotels.find(hotel => hotel.id === id && id !== first?.id))]
      .flatMap((hotel, color) => hotel ? [{ hotel, color }] : []), [first, comparisons, hotels]);
  const scope = JSON.stringify([date, selected.map(({ hotel }) => hotel.id)]);
  const [result, setResult] = useState<{ scope: string; revision: number; series: (Series | undefined)[] }>();
  const requestPacing = useEffectEvent(load);

  useEffect(() => {
    const controller = new AbortController();
    const reports = Array<Series | undefined>(selected.length).fill(undefined);
    let remaining = selected.length;
    selected.forEach(async ({ hotel }, index) => {
      let report: PacingReport | null = null;
      try {
        report = await requestPacing(hotel.id, date, controller.signal);
      } catch {
        // Other properties can still provide an outlook.
      }
      if (controller.signal.aborted) return;
      reports[index] = { hotel, report };
      const complete = --remaining === 0;
      const snapshot = [...reports];
      setResult(previous => {
        if (previous?.scope === scope && previous.revision !== revision && !complete) return previous;
        return { scope, revision, series: snapshot };
      });
    });
    return () => controller.abort();
  }, [date, revision, scope, selected]);

  const series = result?.scope === scope ? result.series.filter(item => item != null) : [];
  const refreshing = result?.scope === scope && result.revision !== revision;
  const loading = refreshing || series.length < selected.length;
  const dates = [...new Set([date, ...series.flatMap(item => item.report?.points.map(point => point.date) ?? [])])].sort().slice(0, nights);
  const lines = selected.map(({ hotel, color }) => {
    const entry = series.find(item => item.hotel.id === hotel.id);
    const report = entry?.report;
    const values = new Map(report?.points.map(point => [point.date, point]));
    const saved = reportNight.get(hotel.id);
    return {
      hotel, color, loading: !entry,
      points: dates.map(day => values.get(day)?.occupancy ?? (day === date ? saved?.value ?? null : null)),
      freshness: dates.map(day => values.get(day)?.occupancy != null ? report?.fresh : day === date ? saved?.fresh : undefined),
      comparison: dates.map(day => values.get(day)?.comparison ?? null),
    };
  });
  const values = lines.flatMap(line => line.points).filter(value => value != null);
  const max = Math.ceil(Math.max(100, ...values) / 25) * 25;
  const x = (i: number) => plot.left + i / Math.max(1, dates.length - 1) * (plot.right - plot.left);
  const y = (value: number) => plot.bottom - value / max * (plot.bottom - plot.top);
  const activeDay = Math.min(focusedDay, Math.max(0, dates.length - 1));

  return <section className="panel portfolio-trend" aria-labelledby="portfolio-trend-heading">
    <div className="panel-heading">
      <div><h2 id="portfolio-trend-heading">Occupancy outlook</h2><p>Booked occupancy from the report date</p></div>
      {first && <div className="portfolio-trend-controls">
        {dates.length > 1 && <label className="portfolio-comparison-select">
          <span className="sr-only">Outlook night</span>
          <select name="occupancy-focused-day" value={activeDay} onChange={event => setFocusedDay(Number(event.target.value))}>
            {dates.map((day, index) => <option key={day} value={index}>{dateLabel(day)}</option>)}
          </select>
        </label>}
        <label className="portfolio-comparison-select">
          <span className="sr-only">Outlook range</span>
          <select name="occupancy-range" value={nights} onChange={event => {
            const range = Number(event.target.value);
            setNights(range);
            setFocusedDay(day => Math.min(day, range - 1));
          }}>
            <option value={7}>7 nights</option><option value={14}>14 nights</option>
          </select>
        </label>
      </div>}
    </div>
    {first && hotels.length > 4 && <details className="portfolio-trend-picker">
      <summary>Chart properties <span>{selected.length} selected</span></summary>
      <label className="portfolio-comparison-select">Primary property
        <select name="occupancy-primary-property" value={first.id} onChange={event => {
          const id = event.target.value;
          setPrimary(id);
          setComparisons(previous => previous.map(item => item === id ? first.id : item));
        }}>{hotels.map(hotel => <option key={hotel.id} value={hotel.id}>{hotel.label}</option>)}</select>
      </label>
      <fieldset>
        <legend className="sr-only">Choose up to three comparison properties</legend>
        {hotels.filter(hotel => hotel.id !== first.id).map(hotel => {
          const checked = comparisons.includes(hotel.id);
          const full = selected.length >= 4;
          return <label key={hotel.id}>
            <input type="checkbox" checked={checked} disabled={!checked && full} onChange={() => {
              setComparisons(previous => {
                const visible = previous.map(id => id !== first.id && hotels.some(item => item.id === id) ? id : '');
                const slot = visible.indexOf(checked ? hotel.id : '');
                return visible.map((id, index) => index === slot ? checked ? '' : hotel.id : id);
              });
            }}/>{hotel.label}
          </label>;
        })}
      </fieldset>
    </details>}
      <div className="portfolio-trend-reading">
        <ul className="portfolio-legend">
        {lines.map(({ hotel, freshness, points, comparison, color, loading: pending }) => {
          const current = points[activeDay];
          const prior = comparison[activeDay];
          return <li key={hotel.id}>
            <span className="portfolio-trend-key" data-series={color} aria-hidden="true"/>
            <span className="portfolio-trend-hotel"><span>{hotel.label}</span>
              <small>{hotel.provider}{current != null && freshness[activeDay] === false && ' · Last synced'}</small>
            </span>
            <strong>{current == null ? pending ? 'Loading' : 'Unavailable' : showPercent(current)}</strong>
            {current != null && prior != null && <small className="portfolio-trend-delta">
              {signedPoints.format(Math.round((current - prior) * 10) / 10)} pp vs. 52 weeks earlier
            </small>}
          </li>;
        })}
        </ul>
      </div>
    {values.length > 0 ? <>
      <div className="portfolio-trend-plot">
        <svg viewBox="0 0 600 190" aria-hidden="true">
          {lines.find(line => line.color === 0)?.points.map((value, index, points) => {
            const next = points[index + 1];
            if (value == null || next == null) return null;
            const left = x(index);
            const right = x(index + 1);
            return <polygon key={dates[index]} className="portfolio-trend-area"
              points={`${left},${plot.bottom} ${left},${y(value)} ${right},${y(next)} ${right},${plot.bottom}`}/>;
          })}
          {[0, .25, .5, .75, 1].map(part => <g key={part}>
            <line className="pacing-grid" x1={plot.left} x2={plot.right} y1={y(part * max)} y2={y(part * max)}/>
            <text className="pacing-axis" textAnchor="end" x={plot.left - 8} y={y(part * max) + 4}>{showPercent(part * max)}</text>
          </g>)}
          {dates.map((day, index) => (index % 3 === 0 && index < dates.length - 1 || index === dates.length - 1) &&
            <text className="pacing-axis" data-secondary-tick={index !== 0 && index !== Math.floor((dates.length - 1) / 2) && index !== dates.length - 1}
              textAnchor="middle" key={day} x={x(index)} y={plot.bottom + 24}>{dateLabel(day)}</text>)}
          <line className="portfolio-trend-focus" x1={x(activeDay)} x2={x(activeDay)} y1={plot.top} y2={plot.bottom}/>
          {lines.map(({ hotel, points, color }) => <g className="portfolio-trend-series" data-series={color} key={hotel.id}>
            {points.map((value, day) => {
              if (value == null) return null;
              const next = points[day + 1];
              return <g key={dates[day]}>
                {next != null && <line x1={x(day)} x2={x(day + 1)} y1={y(value)} y2={y(next)}/>}
                <circle cx={x(day)} cy={y(value)} r={day === activeDay ? 5 : 3.5}><title>{hotel.label} · {dateLabel(dates[day])} · {showPercent(value)}</title></circle>
              </g>;
            })}
          </g>)}
          {dates.map((day, index) => {
            const step = (plot.right - plot.left) / Math.max(1, dates.length - 1);
            return <rect key={day} x={x(index) - step / 2} y={plot.top} width={step} height={plot.bottom - plot.top}
              fill="transparent" className="portfolio-trend-hit" onClick={() => setFocusedDay(index)}
              onPointerEnter={event => { if (event.pointerType === 'mouse') setFocusedDay(index); }}/>;
          })}
        </svg>
      </div>
      <ul className="sr-only">{dates.map((day, index) => <li key={day}>{dateLabel(day)}. {lines.map(({ hotel, points }) =>
        `${hotel.label}: ${points[index] == null ? 'unavailable' : showPercent(points[index])}`).join('. ')}</li>)}</ul>
      {loading && <p className="panel-footnote" role="status">{refreshing ? 'Refreshing occupancy outlook…' : 'Loading remaining outlooks…'}</p>}
    </> : <p className="panel-footnote" role="status">{loading ? 'Loading occupancy outlook…' : 'Occupancy outlook is unavailable for these hotels.'}</p>}
  </section>;
}
