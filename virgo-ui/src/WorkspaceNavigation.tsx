import type { ReactNode, Ref } from 'react';

const paths: Record<string, string> = {
  Profile: 'M5 21v-2a4 4 0 0 1 4-4h6a4 4 0 0 1 4 4v2M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  Mail: 'M3 5h18v14H3zM3 6l9 7 9-7',
  Shield: 'M12 3l8 3v6c0 4-3.3 7.7-8 9-4.7-1.3-8-5-8-9V6z',
  Property: 'M6 21V3h12v18M3 21h18M9 7h1m4 0h1M9 11h1m4 0h1M9 15h1m4 0h1',
  Chevron: 'm9 6 6 6-6 6',
  Dashboards: 'M3 3h7v9H3zM14 3h7v5h-7zM14 12h7v9h-7zM3 16h7v5H3z',
  Chat: 'M21 15a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z',
  Compare: 'M3 21V8h8v13m2 0V3h8v18M2 21h20M6.5 11h1m-1 4h1m9-8h1m-1 4h1m-1 4h1',
  Inbox: 'M21 11a9 9 0 0 1-9 9 9 9 0 0 1-4-.9L3 21l1.9-5a9 9 0 1 1 16.1-5z',
  Integrations: 'M9 3v6m6-6v6M6 9h12v4a5 5 0 0 1-5 5h-2a5 5 0 0 1-5-5zm6 9v4',
  Settings: 'M4 7h16M4 17h16M8 4v6m8 4v6',
  Lock: 'M7 10V7a5 5 0 0 1 10 0v3M5 10h14v11H5z',
  Logout: 'M10 4H5v16h5m4-12 4 4-4 4m-5-4h9',
  History: 'M3 12a9 9 0 1 1 2.6 6.4M3 6v6h6m3-5v5l3 2',
  New: 'M12 5H5v15h15v-7m-10 2 1-4 7-7a2 2 0 0 1 3 3l-7 7z',
  Refresh: 'M20 10a8 8 0 0 0-14-4L3 9m0-5v5h5m-4 5a8 8 0 0 0 14 4l3-3m0 5v-5h-5',
  Pdf: 'M14 3H6v18h12V7zm0 0v5h4m-6 3v7m-3-3 3 3 3-3',
  Arrivals: 'M12 3v13m-6-6 6 6 6-6M5 21h14',
  Departures: 'M12 16V3m-6 6 6-6 6 6M5 21h14',
  Reservations: 'M4 6h16v14H4zM4 10h16M8 4v4m8-4v4m-4 4v6m-3-3h6',
};

export function NavigationIcon({ name }: { name: keyof typeof paths }) {
  return <svg className="navigation-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]}/></svg>;
}

export function VirgoMark() {
  return <span className="virgo-mark" aria-hidden="true"/>;
}

export function Brand() {
  return <div className="brand"><VirgoMark/>Virgo</div>;
}

export default function WorkspaceNavigation({ title, chat, sidebarOpen, toggleRef, onToggleSidebar, children }: {
  title: string; chat: boolean; sidebarOpen: boolean; toggleRef: Ref<HTMLButtonElement>; onToggleSidebar: () => void; children: ReactNode;
}) {
  return <header className={chat ? 'workspace-header chat-header' : 'workspace-header'}>
    <button ref={toggleRef} className="sidebar-toggle icon-button" type="button" aria-controls="workspace-navigation"
      aria-expanded={sidebarOpen} aria-label={sidebarOpen ? 'Close navigation' : 'Open navigation'} onClick={onToggleSidebar}>
      <svg viewBox="0 0 24 24" className="navigation-icon drawer-icon" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
        <path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h16"/>
      </svg>
    </button>
    <span className="workspace-page" title={title}>{title}</span>
    <div className="header-controls">{children}</div>
  </header>;
}
