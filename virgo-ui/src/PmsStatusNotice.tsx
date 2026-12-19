import { createPortal } from 'react-dom';

export default function PmsStatusNotice({ fetching, message, onDismiss }: {
  fetching: boolean;
  message: string;
  onDismiss: () => void;
}) {
  return createPortal(<aside className="pms-sync-notice" aria-label="PMS status">
    <span className="pms-sync-indicator" data-fetching={fetching} aria-hidden="true"/>
    <div role="status">
      <strong>{fetching ? 'Fetching PMS reports' : 'Waiting for PMS sync'}</strong>
      <p>{message}</p>
    </div>
    <button type="button" className="icon-button pms-sync-dismiss" aria-label="Dismiss PMS status" onClick={onDismiss}>×</button>
  </aside>, document.body);
}
