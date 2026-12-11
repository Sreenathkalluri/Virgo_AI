import { useState, type KeyboardEvent } from 'react';

type Point = { date: string; amount: number; display: string };

const isoDate = /^\d{4}-\d{2}-\d{2}$/;
const currencyAmount = /^([A-Z]{3}) ([-+]?\d[\d,]*(?:\.\d+)?)$/;
const compact = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 2 });
const dayMs = 86_400_000;

function CurrencyChart({ currency, points }: { currency: string; points: Point[] }) {
  const [selectedDay, setSelectedDay] = useState('');
  const [fullScale, setFullScale] = useState(false);
  const ranked = points.toSorted((a, b) => Math.abs(b.amount) - Math.abs(a.amount));
  const largest = ranked[0];
  const second = Math.abs(ranked[1].amount);
  const hasOutlier = points.length >= 5 && second > 0 && Math.abs(largest.amount) >= second * 2.5;
  const focused = hasOutlier && !fullScale;
  const plotted = points.map(point => ({
    ...point,
    plottedAmount: focused ? Math.max(-second, Math.min(second, point.amount)) : point.amount,
  }));
  const selected = points.find(point => point.date === selectedDay) ?? largest;
  const selectedIndex = points.indexOf(selected);
  const selectedAmount = `${currency} ${selected.display}`;
  const high = Math.max(0, ...plotted.map(point => point.plottedAmount));
  const low = Math.min(0, ...plotted.map(point => point.plottedAmount));
  const range = high - low || 1;
  const zero = high * 100 / range;
  const first = Date.parse(points[0].date);
  const days = (Date.parse(points[points.length - 1].date) - first) / dayMs + 1;

  function selectByKey(event: KeyboardEvent<HTMLDivElement>) {
    let next = selectedIndex;
    switch (event.key) {
      case 'ArrowLeft':
      case 'ArrowDown': next = Math.max(0, selectedIndex - 1); break;
      case 'ArrowRight':
      case 'ArrowUp': next = Math.min(points.length - 1, selectedIndex + 1); break;
      case 'Home': next = 0; break;
      case 'End': next = points.length - 1; break;
      default: return;
    }
    event.preventDefault();
    setSelectedDay(points[next].date);
  }

  return <figure className="financial-trend">
    <figcaption>
      <span>Daily totals · {currency}</span>
      <span className="financial-trend-key"><span>Positive</span><span>Negative</span></span>
    </figcaption>
    {hasOutlier && <div className="financial-trend-controls" role="group" aria-label="Chart scale">
      <button type="button" aria-pressed={focused} onClick={() => setFullScale(false)}>Focus on other days</button>
      <button type="button" aria-pressed={fullScale} onClick={() => setFullScale(true)}>Full scale</button>
    </div>}
    <div className="financial-trend-chart">
      <div className="financial-trend-scale" aria-hidden="true">
        {zero >= 14 && <span className="financial-trend-high">{compact.format(high)}</span>}
        <span className="financial-trend-zero" style={{ top: `${zero}%` }}>0</span>
        {low < 0 && zero <= 86 && <span className="financial-trend-low">{compact.format(low)}</span>}
      </div>
      <div className="financial-trend-plot"
        style={{ gridTemplateColumns: `repeat(${days}, minmax(0, 1fr))` }}
        role="slider" tabIndex={0} aria-label={`Day in the ${currency} daily totals chart`}
        aria-valuemin={1} aria-valuemax={points.length} aria-valuenow={selectedIndex + 1}
        aria-valuetext={`${selected.date}, ${selectedAmount}`} onKeyDown={selectByKey}>
        <div className="financial-trend-baseline" style={{ top: `${zero}%` }} />
        {plotted.map(point => <div
          className="financial-trend-day"
          data-selected={point.date === selected.date}
          style={{ gridColumn: (Date.parse(point.date) - first) / dayMs + 1 }}
          key={point.date}
          onPointerEnter={event => {
            if (event.pointerType !== 'touch') setSelectedDay(point.date);
          }}
          onClick={() => setSelectedDay(point.date)}
        >
          <span
            key={point.plottedAmount}
            hidden={point.amount === 0}
            data-negative={point.amount < 0}
            data-capped={point.amount !== point.plottedAmount}
            style={{
              top: `${point.plottedAmount > 0 ? (high - point.plottedAmount) * 100 / range : zero}%`,
              height: `${Math.abs(point.plottedAmount) * 100 / range}%`,
            }}
          />
        </div>)}
      </div>
      <div className="financial-trend-dates" aria-hidden="true">
        <span>{points[0].date}</span>
        <span>{points[points.length - 1].date}</span>
      </div>
    </div>
    {focused && <div className="financial-trend-scale-note">
      The striped bar is capped. {largest.date} was {currency} {largest.display}.
    </div>}
    <div className="financial-trend-inspect">
      <time dateTime={selected.date}>{selected.date}</time>
      <strong data-negative={selected.amount < 0}>{selectedAmount}</strong>
    </div>
  </figure>;
}

export default function DailyFinancialChart({ rows }: { rows: string[][] }) {
  const byCurrency = new Map<string, Point[]>();
  for (const [date, cell] of rows) {
    if (!isoDate.test(date) || !Number.isFinite(Date.parse(date)) || !cell) return null;
    for (const entry of cell.split(/,\s+/)) {
      const match = entry.match(currencyAmount);
      if (!match) return null;
      const amount = Number(match[2].replaceAll(',', ''));
      if (!Number.isFinite(amount)) return null;
      const points = byCurrency.get(match[1]) ?? [];
      points.push({ date, amount, display: match[2] });
      byCurrency.set(match[1], points);
    }
  }
  return [...byCurrency].filter(([, points]) => points.length > 1).map(([currency, points]) => {
    const ordered = points.toSorted((a, b) => a.date.localeCompare(b.date));
    const span = Date.parse(ordered[ordered.length - 1].date) - Date.parse(ordered[0].date);
    return span <= 366 * dayMs ? <CurrencyChart key={currency} currency={currency} points={ordered} /> : null;
  });
}
