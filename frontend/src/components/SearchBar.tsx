
import { useEffect, useState } from "react";
import { Search, ArrowRight } from "lucide-react";

interface Props {
  onSearch: (query: string) => void;
  initialValue?: string;
  placeholder?: string;
  pending?: boolean;
}

export function SearchBar({
  onSearch,
  initialValue = "",
  placeholder = "Search...",
  pending = false,
}: Props) {
  const [value, setValue] = useState(initialValue);

  useEffect(() => {
    setValue(initialValue);
  }, [initialValue]);

  function submit(e: React.FormEvent) {
    e.preventDefault();

    const query = value.trim();
    if (!query || pending) return;

    onSearch(query);
  }

  return (
    <form className="innaika-search-field" onSubmit={submit} role="search">
      <Search size={18} className="innaika-search-field__icon" />

      <input
        type="search"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder={placeholder}
        disabled={pending}
        aria-label="Search"
      />

      <button
        type="submit"
        disabled={!value.trim() || pending}
        aria-label="Submit search"
      >
        {pending ? (
          <span className="spinner btn-spinner" aria-hidden="true" />
        ) : (
          <ArrowRight size={17} />
        )}
      </button>
    </form>
  );
}
