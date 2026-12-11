import { useEffect, useEffectEvent, useState } from 'react';
import type { PacingReport } from './OccupancyPacing';

type Hotel = { id: string; label: string };
type Series = { hotel: Hotel; report: PacingReport | null };
type Props = {
  hotels: Hotel[];
  date: string;
  revision: number;
  load: (hotel: string, date: string, signal: AbortSignal) => Promise<PacingReport>;
};

const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
const dateLabel = (day: string) => shortDate.format(new Date(day + 'T00:00:00Z'));
const showPercent = (value: number) => percent.format(value / 100);
const plot = { left: 52, right: 568, top: 16, bottom: 178 };

export default function PortfolioOccupancyTrend({ hotels, date, revision, load }: Props) {
  const [primary, setPrimary] = useState(hotels[0]?.id ?? '');
  const [secondary, setSecondary] = useState(hotels[1]?.id ?? '');
  const [focusedDay, setFocusedDay] = useState(0);
  const first = hotels.find(hotel => hotel.id === primary) ?? hotels[0];
  const second = hotels.find(hotel => hotel.id === secondary && hotel.id !== first?.id);
  const key = JSON.stringify([date, revision, first?.id, second?.id]);
  const [result, setResult] = useState<{ key: string; series: Series[] }>();
  const requestPacing = useEffectEvent(load);

  useEffect(() => {
    const controller = new AbortController();
    const selected = [first, second].filter((hotel): hotel is Hotel => Boolean(hotel));
    void Promise.all(selected.map(async hotel => {
      try {
        return { hotel, report: await requestPacing(hotel.id, date, controller.signal) };
      } catch {
        return { hotel, report: null };
      }
    })).then(series => {
      if (!controller.signal.aborted) setResult({ key, series });
    });
    return () => controller.abort();
  }, [date, first, key, second]);

  const series = result?.key === key ? result.series : null;
  const dates = [...new Set(series?.flatMap(item => item.report?.points.map(point => point.date) ?? []))].sort();
  const lines = series?.map(({ hotel, report }) => {
    const values = new Map(report?.points.map(point => [point.date, point.occupancy]));
    return { hotel, fresh: report?.fresh, points: dates.map(day => values.get(day) ?? null) };
  }) ?? [];
  const values = lines.flatMap(line => line.points).filter(value => value != null);
  const max = Math.ceil(Math.max(100, ...values) / 25) * 25;
  const x = (i: number) => plot.left + i / Math.max(1, dates.length - 1) * (plot.right - plot.left);
  const y = (value: number) => plot.bottom - value / max * (plot.bottom - plot.top);
  const activeDay = Math.min(focusedDay, Math.max(0, dates.length - 1));

  return <section className="panel portfolio-trend" aria-labelledby="portfolio-trend-heading">
    <div className="panel-heading">
      <div><h2 id="portfolio-trend-heading">Occupancy outlook</h2><p>14 nights from the report date</p></div>
      {first && <div className="portfolio-trend-controls">
        <label className="portfolio-comparison-select">Hotel
          <select name="occupancy-primary-property" value={first.id} onChange={event => {
            setPrimary(event.target.value);
            if (event.target.value === second?.id) setSecondary(first.id);
          }}>{hotels.map(hotel => <option key={hotel.id} value={hotel.id}>{hotel.label}</option>)}</select>
        </label>
        {hotels.length > 1 && <label className="portfolio-comparison-select">Compare with
          <select name="occupancy-comparison-property" value={second?.id ?? ''} onChange={event => setSecondary(event.target.value)}>
            <option value="">None</option>
            {hotels.filter(hotel => hotel.id !== first.id).map(hotel => <option key={hotel.id} value={hotel.id}>{hotel.label}</option>)}
          </select>
        </label>}
      </div>}
    </div>
    {values.length > 0 ? <>
      <div className="portfolio-trend-reading">
        <label className="portfolio-comparison-select">Night
          <select name="occupancy-focused-day" value={activeDay} onChange={event => setFocusedDay(Number(event.target.value))}>
            {dates.map((day, index) => <option key={day} value={index}>{dateLabel(day)}</option>)}
          </select>
        </label>
        <ul className="portfolio-legend">
        {lines.map(({ hotel, fresh, points }, index) => <li key={hotel.id}>
          <span className="portfolio-trend-key" data-series={index} aria-hidden="true"/>
          <span className="portfolio-trend-hotel">{hotel.label}{fresh === false && ' · last synced'}</span>
          <strong>{points[activeDay] == null ? '—' : showPercent(points[activeDay])}</strong>
        </li>)}
        </ul>
      </div>
      <div className="portfolio-trend-plot">
        <svg viewBox="0 0 600 220" aria-hidden="true">
          {[0, .25, .5, .75, 1].map(part => <g key={part}>
            <line className="pacing-grid" x1={plot.left} x2={plot.right} y1={y(part * max)} y2={y(part * max)}/>
            <text className="pacing-axis" textAnchor="end" x={plot.left - 8} y={y(part * max) + 4}>{showPercent(part * max)}</text>
          </g>)}
          {dates.map((day, index) => (index % 3 === 0 && index < dates.length - 2 || index === dates.length - 1) &&
            <text className="pacing-axis" data-secondary-tick={index % 6 !== 0 && index !== dates.length - 1}
              textAnchor="middle" key={day} x={x(index)} y={plot.bottom + 24}>{dateLabel(day)}</text>)}
          <line className="portfolio-trend-focus" x1={x(activeDay)} x2={x(activeDay)} y1={plot.top} y2={plot.bottom}/>
          {lines.map(({ hotel, points }, index) => <g className="portfolio-trend-series" data-series={index} key={hotel.id}>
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
              fill="transparent" className="portfolio-trend-hit" onClick={() => setFocusedDay(index)}/>;
          })}
        </svg>
      </div>
      <ul className="sr-only">{dates.map((day, index) => <li key={day}>{dateLabel(day)}. {lines.map(({ hotel, points }) =>
        `${hotel.label}: ${points[index] == null ? 'unavailable' : showPercent(points[index])}`).join('. ')}</li>)}</ul>
    </> : <p className="panel-footnote" role="status">{series ? 'Occupancy outlook is unavailable for these hotels.' : 'Loading occupancy outlook…'}</p>}
  </section>;
}
