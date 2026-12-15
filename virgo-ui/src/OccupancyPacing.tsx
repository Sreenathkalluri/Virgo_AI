import { useId } from 'react';

export type PacingPoint = { date: string; occupancy: number | null; comparison: number | null };
export type PacingReport = { points: PacingPoint[]; fresh: boolean };

const dayLabel = new Intl.DateTimeFormat(undefined, { weekday: 'short', timeZone: 'UTC' });
const fullDate = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' });
const percent = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const plot = { left: 42, right: 768, top: 14, bottom: 194 };

type Coordinate = { x: number; y: number };
type Series = 'occupancy' | 'comparison';

function curve(points: Coordinate[]) {
  const slopes = points.slice(1).map((point, index) => {
    const previous = points[index];
    return (point.y - previous.y) / (point.x - previous.x);
  });
  const tangents = points.map((_, index) => {
    const before = slopes[index - 1] ?? slopes[index] ?? 0;
    const after = slopes[index] ?? before;
    return before * after > 0 ? (2 * before * after) / (before + after) : 0;
  });
  return points.map(({ x, y }, index) => {
    const previous = points[index - 1];
    if (!previous) return `M ${x} ${y}`;
    const offset = (x - previous.x) / 3;
    return `C ${previous.x + offset} ${previous.y + offset * tangents[index - 1]} ${x - offset} ${y - offset * tangents[index]} ${x} ${y}`;
  }).join(' ');
}

export default function OccupancyPacing({ report, today, source, loading }: {
  report: PacingReport | null; today?: string; source: string; loading: boolean;
}) {
  const gradientId = useId();
  const points = report?.points ?? [];
  const hasValues = points.some(point => point.occupancy != null || point.comparison != null);
  const hasComparison = points.some(point => point.comparison != null);
  const maximum = Math.ceil(Math.max(100, ...points.flatMap(point => [point.occupancy ?? 0, point.comparison ?? 0])) / 100) * 100;
  const ticks = Array.from({ length: 5 }, (_, index) => index * maximum / 4);
  const scale = (value: number) => plot.bottom - value / maximum * (plot.bottom - plot.top);
  const position = (index: number) => plot.left + index * (plot.right - plot.left) / Math.max(1, points.length - 1);

  function segments(series: Series) {
    const runs: Coordinate[][] = [];
    let run: Coordinate[] = [];
    points.forEach((point, index) => {
      const value = point[series];
      if (value == null) {
        run = [];
        return;
      }
      if (!run.length) runs.push(run);
      run.push({ x: position(index), y: scale(value) });
    });
    return runs;
  }

  return <section className="panel pacing-panel">
    <div className="panel-heading">
      <h2>Occupancy on the books, next 14 nights</h2>
      <p>{source}{hasComparison && ' · Dashed = 52 weeks earlier'}</p>
    </div>
    {hasValues ? <>
      <div className="pacing-scroll" tabIndex={0} role="region" aria-label="Occupancy pacing chart">
        <svg className="pacing-plot" viewBox="0 0 784 224" aria-hidden="true">
          <defs>
            <linearGradient id={gradientId} x2="0%" y2="100%">
              <stop stopColor="var(--virgo-primary)" stopOpacity=".19"/>
              <stop offset="100%" stopColor="var(--virgo-primary)" stopOpacity="0"/>
            </linearGradient>
          </defs>
          {ticks.map(tick => <g key={tick}>
            <line className="pacing-grid" x1={plot.left} x2={plot.right} y1={scale(tick)} y2={scale(tick)}/>
            <text className="pacing-axis" textAnchor="end" x={plot.left - 8} y={scale(tick) + 4}>{tick}%</text>
          </g>)}
          {segments('occupancy').map(run => <path key={run[0].x} fill={`url(#${gradientId})`}
            d={`${curve(run)} V ${plot.bottom} H ${run[0].x} Z`}/>)}
          {(['comparison', 'occupancy'] as const).map(series => segments(series).map(run => {
            const [first] = run;
            return run.length === 1
              ? <circle key={`${series}-${first.x}`} className="pacing-marker" data-series={series} cx={first.x} cy={first.y} r="3"/>
              : <path key={`${series}-${first.x}`} className="pacing-line" data-series={series} d={curve(run)}/>;
          }))}
          {points.map(({ date, occupancy }, index) => {
            const day = new Date(date + 'T00:00:00Z');
            const tonight = date === today;
            const last = index === points.length - 1;
            return <g key={date}>
              {occupancy != null && tonight && <circle className="pacing-marker" cx={position(index)} cy={scale(occupancy)} r="5"/>}
              {(tonight || last || index % 2 === 0) && !(index === points.length - 2 && index > 0 && !tonight) &&
                <text className="pacing-axis" data-today={tonight} data-secondary-tick={!tonight && !last && index % 4 !== 0}
                  x={position(index)} y={plot.bottom + 20} textAnchor={last ? 'end' : 'middle'}>
                  {tonight ? 'Tonight' : dayLabel.format(day)}
                </text>}
            </g>;
          })}
        </svg>
        <ul className="sr-only">{points.map(({ date, occupancy, comparison }) => <li key={date}>
          {fullDate.format(new Date(date + 'T00:00:00Z'))}. {occupancy == null ? 'Booked occupancy unavailable.' : `${percent.format(occupancy)}% booked.`}
          {comparison != null && ` ${percent.format(comparison)}% recorded 52 weeks earlier.`}
        </li>)}</ul>
      </div>
      {!report?.fresh && <p className="panel-footnote">Showing the last available PMS figures.</p>}
    </> : <p className="panel-footnote" role="status">{loading ? 'Loading booked occupancy…' : 'Booked occupancy for this period is unavailable.'}</p>}
  </section>;
}
