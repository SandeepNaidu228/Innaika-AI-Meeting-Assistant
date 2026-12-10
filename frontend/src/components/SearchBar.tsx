import { useState } from 'react';

interface Props {
  onSearch: (q: string) => void;
  initialValue?: string;
  placeholder?: string;
  /** True while the search request is in flight — disables re-submits. */
  pending?: boolean;
}

export function SearchBar({ onSearch, initialValue = '', placeholder = 'Search...', pending = false }: Props) {
  const [value, setValue] = useState(initialValue);

  function submit(e: React.FormEvent) {
    e.preventDefault();
    if (pending) return; // guard duplicate search requests
    onSearch(value.trim());
  }

  return (
    <form onSubmit={submit} className="row">
      <input
        type="search"
        className="input flex-1"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder={placeholder}
        disabled={pending}
      />
      <button
        className="btn"
        type="submit"
        disabled={pending}
        aria-busy={pending || undefined}
      >
        {pending && <span className="spinner btn-spinner" aria-hidden="true" />}
        {pending ? 'Searching…' : 'Search'}
      </button>
    </form>
  );
}
