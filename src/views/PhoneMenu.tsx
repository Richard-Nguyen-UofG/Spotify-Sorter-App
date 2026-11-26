import { useState, type ReactNode } from 'react';

export type PhoneLayout = 'one' | 'tabs' | 'queue';

export const PHONE_LAYOUTS: { id: PhoneLayout; label: string }[] = [
  { id: 'one', label: 'One song' },
  { id: 'tabs', label: 'Tabs' },
  { id: 'queue', label: 'Queue first' },
];

const KEY = 'spotifySorterPhoneLayout';

export function loadLayout(): PhoneLayout {
  try {
    const saved = localStorage.getItem(KEY);
    return PHONE_LAYOUTS.find((l) => l.id === saved)?.id ?? 'tabs';
  } catch {
    return 'tabs';
  }
}

export function saveLayout(layout: PhoneLayout) {
  try {
    localStorage.setItem(KEY, layout);
  } catch {
    // ignore
  }
}

/** A panel that slides up over the screen. Tapping outside it closes it. */
export function Sheet({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  return (
    <div className="sheet-back" onClick={onClose}>
      <div className="sheet" role="dialog" aria-label={title} onClick={(e) => e.stopPropagation()}>
        <div className="sheet-head">
          <strong>{title}</strong>
          <button className="ghost" onClick={onClose}>Done</button>
        </div>
        <div className="sheet-body">{children}</div>
      </div>
    </div>
  );
}

export interface MenuItem {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  /** Asks for a second tap before running. */
  confirm?: string;
}

export function PhoneMenu({ layout, onLayout, items, footer }: {
  layout: PhoneLayout;
  onLayout: (l: PhoneLayout) => void;
  items: MenuItem[];
  footer?: string[];
}) {
  const [open, setOpen] = useState(false);
  const [armed, setArmed] = useState<string | null>(null);
  const close = () => { setOpen(false); setArmed(null); };
  return (
    <>
      <button className="ghost round" aria-label="More" onClick={() => setOpen(true)}>•••</button>
      {open && (
        <Sheet title="Spotify Sorter" onClose={close}>
          <span className="phone-label">Sort screen layout</span>
          <div className="phone-seg">
            {PHONE_LAYOUTS.map((l) => (
              <button key={l.id} className={layout === l.id ? 'active' : ''} onClick={() => onLayout(l.id)}>{l.label}</button>
            ))}
          </div>
          <div className="phone-list">
            {items.map((item) => (
              <button key={item.label} disabled={item.disabled}
                onClick={() => {
                  if (item.confirm && armed !== item.label) { setArmed(item.label); return; }
                  close();
                  item.onClick();
                }}>
                {armed === item.label ? item.confirm : item.label}
              </button>
            ))}
          </div>
          {footer?.map((line) => <span key={line} className="muted small">{line}</span>)}
        </Sheet>
      )}
    </>
  );
}
