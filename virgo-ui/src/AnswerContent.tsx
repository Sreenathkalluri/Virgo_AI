import { useState, type ReactNode } from 'react';
import DailyFinancialChart from './DailyFinancialChart';

const heading = /^(#{1,6})\s+(.+)$/;
const unordered = /^[-*+]\s+/;
const ordered = /^\d+[.)]\s+/;
const tableDivider = /^:?-{3,}:?$/;
const noteMarker = /^>\s*/;
const negativeAmount = /^(?:\*\*)?(?:[A-Z]{3} )?-\d/;
const provenance = /^(?:\*\*)?(?:Sources?|Period):(?:\*\*)?/i;
const sentences = new Intl.Segmenter(undefined, { granularity: 'sentence' });
const answerStyle = /^<!--\s*virgo:(metric|financial|comparison|policy|procedure|unavailable|general)\s*-->$/i;
const apiTraceHeading = '\n\n## PMS API checks\n\n';

function leadText(text: string) {
  const first = sentences.segment(text).containing(0)?.segment.trimEnd() ?? text;
  // Preserve emphasis supplied by the answer. Give plain numerical findings the same lead treatment.
  if (/\*\*|[`*]/.test(first) || !/\d/.test(first)) return inline(text);
  return <><strong>{first}</strong>{inline(text.slice(first.length))}</>;
}

function inline(text: string) {
  return text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`|\*[^*\n]+\*)/).map((part, index) => {
    if (part.startsWith('**') && part.endsWith('**')) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) return <code key={index}>{part.slice(1, -1)}</code>;
    if (part.startsWith('*') && part.endsWith('*') && part.length > 2) return <em key={index}>{part.slice(1, -1)}</em>;
    return part;
  });
}

function cells(line: string) {
  return line.replace(/^\||\|$/g, '').split(/(?<!\\)\|/).map(cell => cell.replace(/\\\|/g, '|').trim());
}

function tableHeader(lines: string[], index: number) {
  const line = lines[index];
  const next = lines[index + 1];
  if (!line?.includes('|') || !next?.includes('|')) return null;
  const labels = cells(line);
  const dividers = cells(next);
  if (labels.length < 2 || labels.length !== dividers.length || !dividers.every(cell => tableDivider.test(cell))) {
    return null;
  }
  return { labels, alignment: dividers.map(cell =>
    cell.endsWith(':') ? cell.startsWith(':') ? 'center' : 'right' : 'left'
  ) };
}

function DailyAmounts({ labels, rows, children }: { labels: string[]; rows: string[][]; children: ReactNode }) {
  const [copyStatus, setCopyStatus] = useState('');

  async function copyAmounts() {
    try {
      await navigator.clipboard.writeText([labels, ...rows].map(row => row.join('\t')).join('\n'));
      setCopyStatus('Copied');
    } catch {
      setCopyStatus('Could not copy');
    }
  }

  return <section className="panel financial-daily-panel" aria-label="Daily financial breakdown">
    <DailyFinancialChart rows={rows} />
    <details className="answer-breakdown">
      <summary>Exact daily amounts ({rows.length} days)</summary>
      <div className="financial-table-actions">
        <button type="button" className="chat-action" onClick={copyAmounts}>Copy table</button>
        <span role="status">{copyStatus}</span>
      </div>
      {children}
    </details>
  </section>;
}

export default function AnswerContent({ text }: { text: string }) {
  const traceStart = text.lastIndexOf(apiTraceHeading);
  const answer = traceStart < 0 ? text : text.slice(0, traceStart);
  const checks = traceStart < 0 ? [] : text.slice(traceStart + apiTraceHeading.length)
    .split('\n').filter(line => line.startsWith('- ')).map(line => line.slice(2));
  const markdown = answer.split(/\r?\n/).map(line => line.trim());
  const declaredStyle = markdown.find(Boolean)?.match(answerStyle)?.[1].toLowerCase();
  const lines = markdown.filter(line => !answerStyle.test(line));
  const isPortfolio = lines.find(Boolean) === '## Portfolio overview';
  const hasFinancialSections = lines.some(line => /^## (Report details|What drove the total|Transaction activity|Daily breakdown)$/.test(line));
  const kind = isPortfolio ? 'comparison' : declaredStyle ?? (hasFinancialSections ? 'financial' : 'general');
  const isFinancial = kind === 'financial' || hasFinancialSections;
  const blocks: ReactNode[] = [];
  let index = 0;
  let dailyTableIndex = -1;
  let currentHeading = '';
  let financialDetailsStart = -1;
  let portfolioDetailsStart = -1;
  let activityStart = -1;

  function closeFinancialDetails() {
    if (financialDetailsStart < 0) return;
    if (activityStart >= 0) {
      const activity = blocks.splice(activityStart);
      blocks.push(<details className="answer-breakdown financial-activity" key={`activity-${activityStart}`}>
        <summary>Transactions and report notes</summary>
        <div className="financial-report-body">{activity}</div>
      </details>);
      activityStart = -1;
    }
    const details = blocks.splice(financialDetailsStart);
    if (details.length) {
      blocks.push(<details className="financial-report-details" key={`report-${financialDetailsStart}`}>
        <summary>View breakdown</summary>
        <div className="financial-report-body">{details}</div>
      </details>);
    }
    financialDetailsStart = -1;
  }

  while (index < lines.length) {
    const start = index++;
    const line = lines[start];
    if (!line) continue;
    if (line === '---') {
      closeFinancialDetails();
      currentHeading = '';
      continue;
    }

    const title = line.match(heading);
    const headers = tableHeader(lines, start);
    const marker = unordered.test(line) ? unordered : ordered.test(line) ? ordered : null;
    if (title) {
      if (portfolioDetailsStart >= 0 && title[1].length === 3) closeFinancialDetails();
      currentHeading = title[2];
      if (currentHeading === 'Property details' && isPortfolio) {
        closeFinancialDetails();
        portfolioDetailsStart = blocks.length;
        continue;
      }
      if (currentHeading === 'Report details') {
        closeFinancialDetails();
        financialDetailsStart = blocks.length;
        continue;
      }
      if (currentHeading === 'Transaction activity' && financialDetailsStart >= 0 && activityStart < 0) {
        activityStart = blocks.length;
      }
      if (title[2] === 'Daily breakdown') {
        while (index < lines.length && !lines[index]) index++;
        if (tableHeader(lines, index)) {
          dailyTableIndex = index;
          continue;
        }
      }
      const Heading = title[1].length === 1 ? 'h2' : title[1].length === 2 ? 'h3' : 'h4';
      blocks.push(<Heading className={blocks.length === 0 ? 'answer-title' : undefined} key={start}>{inline(title[2])}</Heading>);
    } else if (headers) {
      const rows: string[][] = [];
      index++;
      while (lines[index]?.includes('|')) {
        const row = cells(lines[index]);
        if (row.length !== headers.labels.length) break;
        rows.push(row);
        index++;
      }
      const isDailyBreakdown = start === dailyTableIndex;
      const isTransactionActivity = headers.labels.join('|') === 'Currency|Positive entries|Negative entries|Net total';
      const isItemBreakdown = currentHeading === 'Largest negative Mews item types';
      const financialTable = isDailyBreakdown || isTransactionActivity || isItemBreakdown;
      const table = <div className="answer-table" key={start} data-financial={financialTable} data-activity={isTransactionActivity} data-compact={headers.labels.length <= 4} role="region" aria-label={isDailyBreakdown ? 'Daily financial amounts' : isTransactionActivity ? 'Transaction activity by currency' : 'Answer comparison'} tabIndex={0}>
        <table role="table">
          <thead role="rowgroup"><tr role="row">{headers.labels.map((cell, column) =>
            <th key={column} scope="col" role="columnheader" data-align={headers.alignment[column]}>{inline(cell)}</th>
          )}</tr></thead>
          <tbody role="rowgroup">{rows.map((row, rowIndex) => <tr key={rowIndex} role="row">{row.map((cell, column) =>
            column === 0 ? <th scope="row" role="rowheader" key={column} data-align={headers.alignment[column]}>{inline(cell)}</th>
              : <td key={column} role="cell" data-align={headers.alignment[column]} data-negative={financialTable && negativeAmount.test(cell)}>
                {headers.labels.length > 4 && <span className="answer-table-mobile-label" aria-hidden="true">{inline(headers.labels[column])}</span>}
                {isTransactionActivity && <span className="financial-cell-label" aria-hidden="true">{headers.labels[column]}</span>}
                <span>{inline(cell)}</span>
              </td>
          )}</tr>)}</tbody>
        </table>
      </div>;
      blocks.push(isDailyBreakdown
        ? <DailyAmounts key={start} labels={headers.labels} rows={rows}>{table}</DailyAmounts>
        : table);
    } else if (noteMarker.test(line)) {
      const note = [line.replace(noteMarker, '')];
      while (noteMarker.test(lines[index] ?? '')) note.push(lines[index++].replace(noteMarker, ''));
      blocks.push(<aside className="answer-note" key={start}>{inline(note.join(' '))}</aside>);
    } else if (marker) {
      const items = [line.replace(marker, '')];
      while (marker.test(lines[index] ?? '')) items.push(lines[index++].replace(marker, ''));
      const List = marker === unordered ? 'ul' : 'ol';
      const driverList = isFinancial && currentHeading === 'What drove the total';
      if (driverList) currentHeading = '';
      blocks.push(<List className={driverList ? 'financial-drivers' : undefined} key={start}>{items.map((item, key) => {
        const driver = driverList ? item.match(/^\*\*(.+?)\*\*\s+(.*)$/) : null;
        return <li key={key}>{driver
          ? <><strong>{driver[1] === 'Share of negative amounts.' ? 'Share of negative daily totals' : driver[1].replace(/\.$/, '')}</strong>{' '}<span>{inline(driver[2])}</span></>
          : inline(item)}</li>;
      })}</List>);
    } else {
      const paragraph = [line];
      while (lines[index] && lines[index] !== '---' && !heading.test(lines[index]) && !unordered.test(lines[index])
        && !ordered.test(lines[index]) && !noteMarker.test(lines[index]) && !tableHeader(lines, index)
        && (!provenance.test(lines[index]) || provenance.test(line))) {
        paragraph.push(lines[index++]);
      }
      const nextBlock = lines.slice(index).findIndex(Boolean);
      const nextIndex = nextBlock === -1 ? lines.length : index + nextBlock;
      const next = lines[nextIndex] ?? '';
      const isIntroHeading = blocks.length === 0 && paragraph.length === 1 && line.length <= 140
        && !/[.!?]$/.test(line)
        && (unordered.test(next) || ordered.test(next) || tableHeader(lines, nextIndex));
      const paragraphText = paragraph.join(' ');
      const isProvenance = provenance.test(line);
      const isLead = !isProvenance && (blocks.length === 0 || (blocks.length === 1 && heading.test(lines.find(Boolean) ?? '')));
      const formattedProvenance = paragraphText.replace(/(\*\*)?(Sources?|Period):(\*\*)?/gi, '**$2:**');
      blocks.push(isIntroHeading
        ? <h2 className="answer-title" key={start}>{inline(line)}</h2>
        : <p className={isProvenance ? 'answer-provenance' : isLead ? 'answer-lead' : undefined} key={start}>
          {isProvenance ? inline(formattedProvenance) : isLead ? leadText(paragraphText) : inline(paragraphText)}
        </p>);
    }
  }

  closeFinancialDetails();
  if (portfolioDetailsStart >= 0) {
    const details = blocks.splice(portfolioDetailsStart);
    if (details.length) {
      blocks.push(<details className="answer-breakdown" key="portfolio-property-details">
        <summary>View property details</summary>
        <div className="financial-report-body">{details}</div>
      </details>);
    }
  }
  return <div className="answer-content" data-answer-kind={kind}>
    {blocks}
    {checks.length > 0 && <section className="answer-api-checks" aria-label="PMS API checks">
      <h4>PMS API checks</h4>
      <ul>{checks.map((check, i) => {
        const failedEndpoint = check.match(/^(.*?)~~(`[^`]+`)~~(.*)$/);
        return <li key={i}>{failedEndpoint
          ? <>{failedEndpoint[1]}<del>{inline(failedEndpoint[2])}</del>{failedEndpoint[3]}</>
          : inline(check)}</li>;
      })}</ul>
    </section>}
  </div>;
}
