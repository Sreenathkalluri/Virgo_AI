import { useEffect, useId, useRef, useState } from 'react';
import { NavigationIcon } from './WorkspaceNavigation';

type Property = { id: string; name: string; property_name?: string; provider?: string; integration?: { display_name: string } };

export default function PortfolioPropertyPicker({ properties, selected, onChange, disabled = false, limit = properties.length, hint }: {
  properties: Property[]; selected: readonly string[]; onChange: (ids: string[]) => void; disabled?: boolean; limit?: number; hint?: string;
}) {
  const [draft, setDraft] = useState<Set<string> | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const id = useId();
  const active = selected.filter(propertyId => properties.some(property => property.id === propertyId));
  const open = draft !== null && !disabled;
  const changed = draft && (draft.size !== active.length || active.some(propertyId => !draft.has(propertyId)));

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setDraft(null);
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [open]);

  function close() {
    setDraft(null);
    trigger.current?.focus();
  }

  return <div className="portfolio-picker" ref={root} onBlur={event => {
    if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setDraft(null);
  }} onKeyDown={event => {
    if (open && event.key === 'Escape') { event.stopPropagation(); close(); }
  }}>
    <button ref={trigger} className="chat-action" type="button" disabled={disabled || !properties.length}
      aria-expanded={open} aria-controls={open ? id : undefined}
      onClick={() => open ? close() : setDraft(new Set(active))}>
      {active.length === properties.length && active.length > 0 ? 'All properties'
        : `${active.length} ${active.length === 1 ? 'property' : 'properties'}`}
      <NavigationIcon name="Chevron"/>
    </button>
    {open && <div id={id} className="portfolio-picker-popover">
      <fieldset>
        <legend className="sr-only">Choose properties</legend>
        {properties.length > 2 && limit >= properties.length && <label className="portfolio-picker-all">
          <input type="checkbox" checked={draft.size === properties.length}
            onChange={event => setDraft(new Set(event.currentTarget.checked ? [...draft, ...properties.map(property => property.id)] : []))}/>
          <span>All properties</span>
        </label>}
        {properties.map(property => <label key={property.id}>
          <input type="checkbox" checked={draft.has(property.id)} disabled={!draft.has(property.id) && draft.size >= limit}
            onChange={event => {
              const next = new Set(draft);
              if (event.currentTarget.checked) next.add(property.id);
              else next.delete(property.id);
              setDraft(next);
            }}/>
          <span>{property.property_name || property.name}</span>
          <small>{property.integration?.display_name || (property.property_name ? property.name : property.provider)}</small>
        </label>)}
      </fieldset>
      <div className="portfolio-picker-footer">
        {(hint || limit < properties.length) && <small>{hint || `Up to ${limit} properties`}</small>}
        <button className="chat-action" type="button" disabled={!draft.size || !changed}
          onClick={() => { onChange([...draft].filter(propertyId => properties.some(property => property.id === propertyId))); close(); }}>Apply</button>
      </div>
    </div>}
  </div>;
}
