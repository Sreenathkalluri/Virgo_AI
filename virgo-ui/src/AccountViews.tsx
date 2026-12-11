import { useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { NavigationIcon } from './WorkspaceNavigation';

export type AccountProfile = {
  display_name: string | null;
  default_property_id: string | null;
  account_role: string | null;
  account_plan: string | null;
};

export function profileInitials(name: string) {
  return name.trim().split(/\s+/).slice(0, 2).map(word => Array.from(word)[0]).join('').toUpperCase();
}

export function ProfileView({ email, profile, property, onPassword, navigate }: {
  email: string; profile: AccountProfile | null; property?: string;
  onPassword: (current: string, next: string) => Promise<string>;
  navigate: (page: 'Settings' | 'Integrations') => void;
}) {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
  const name = profile?.display_name || email.split('@')[0];
  const rows = [
    ['Mail', 'Email', email], ['Shield', 'Role', profile?.account_role],
    ['Property', 'Property', property], ['Profile', 'Plan', profile?.account_plan],
  ] as const;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setFeedback(undefined);
    try {
      const text = await onPassword(current, next);
      setCurrent('');
      setNext('');
      setFeedback({ text });
    } catch (error) {
      setFeedback({ text: (error as Error).message, error: true });
    } finally {
      setBusy(false);
    }
  }

  return <section className="account-page">
    <header className="profile-heading">
      <span className="profile-avatar" aria-hidden="true">{profileInitials(name)}</span>
      <h1>{name}</h1>
      {(profile?.account_role || property) && <p>{[profile?.account_role, property].filter(Boolean).join(' · ')}</p>}
    </header>
    <dl className="panel profile-details">
      {rows.map(([icon, label, value]) => <div className="profile-row" key={label}>
        <dt><span className="profile-icon"><NavigationIcon name={icon}/></span>{label}</dt>
        <dd>{value || 'Not configured'}</dd>
      </div>)}
    </dl>
    <form className="panel account-form" onSubmit={submit} aria-busy={busy}>
      <h2>Change password</h2>
      <input name="username" type="text" autoComplete="username" value={email} readOnly hidden/>
      <input name="current-password" type="password" aria-label="Current password" autoComplete="current-password" placeholder="Current password"
        value={current} required maxLength={128} disabled={busy} onChange={event => setCurrent(event.target.value)}/>
      <input name="new-password" type="password" aria-label="New password" autoComplete="new-password" placeholder="New password (at least 15 characters)"
        value={next} required minLength={15} maxLength={128} disabled={busy} onChange={event => setNext(event.target.value)}/>
      <button className="primary profile-submit" disabled={busy || !current || next.length < 15}>{busy ? 'Updating password…' : 'Update password'}</button>
      {feedback && <p className={feedback.error ? 'error' : 'auth-notice'} role={feedback.error ? 'alert' : 'status'}>{feedback.text}</p>}
    </form>
    <nav className="panel profile-links" aria-label="Account links">
      {(['Integrations', 'Settings'] as const).map(page => <button type="button" key={page} onClick={() => navigate(page)}>
        {page}<NavigationIcon name="Chevron"/>
      </button>)}
    </nav>
  </section>;
}

export function SettingsView({ email, profile, properties, scope, onSave, openProfile }: {
  email: string; profile: AccountProfile | null; properties: { id: string; label: string }[]; scope: ReactNode;
  onSave: (name: string, property: string | null) => Promise<void>; openProfile: () => void;
}) {
  const [name, setName] = useState(profile?.display_name || '');
  const [property, setProperty] = useState(profile?.default_property_id || '');
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
  const propertyAvailable = !property || properties.some(item => item.id === property);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setFeedback(undefined);
    try {
      await onSave(name.trim(), property || null);
      setName(name.trim());
      setFeedback({ text: 'Settings saved.' });
    } catch (error) {
      setFeedback({ text: (error as Error).message, error: true });
    } finally {
      setBusy(false);
    }
  }

  return <section className="account-page settings-page">
    <form className="panel account-form" onSubmit={submit} aria-busy={busy}>
      <h2>Account preferences</h2>
      <label>Display name<input name="display-name" value={name} autoComplete="name" maxLength={100} disabled={busy} onChange={event => setName(event.target.value)}/></label>
      <label>Default property<select name="default-property" value={property} disabled={busy} onChange={event => setProperty(event.target.value)}>
        <option value="">First available property</option>
        {!propertyAvailable && <option value={property} disabled>Previously selected property is unavailable</option>}
        {properties.map(item => <option value={item.id} key={item.id}>{item.label}</option>)}
      </select></label>
      <p className="muted">Virgo opens this property when you start a new session.</p>
      <button className="primary profile-submit" disabled={busy || !propertyAvailable}>{busy ? 'Saving…' : 'Save settings'}</button>
      {feedback && <p className={feedback.error ? 'error' : 'auth-notice'} role={feedback.error ? 'alert' : 'status'}>{feedback.text}</p>}
    </form>
    <div className="panel account-form"><h2>Current report</h2>{scope}</div>
    <nav className="panel profile-links" aria-label="Account links">
      <button type="button" onClick={openProfile}><span>Profile <small>{email}</small></span><NavigationIcon name="Chevron"/></button>
    </nav>
  </section>;
}
