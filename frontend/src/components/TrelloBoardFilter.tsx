import { Check, ChevronDown, Search } from "lucide-react";
import { type KeyboardEvent, useEffect, useId, useRef, useState } from "react";

export type BoardFilterOption = { id: string; label: string; name: string };

type Props = {
  boards: BoardFilterOption[];
  value: string | null;
  onChange: (id: string | null) => void;
};

export function TrelloBoardFilter({ boards, value, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const listId = useId();
  const selected = boards.find((board) => board.id === value);
  const filtered = boards.filter((board) => normalize(`${board.label} ${board.name}`).includes(normalize(query)));
  const active = Math.min(activeIndex, Math.max(0, filtered.length - 1));

  useEffect(() => {
    if (open) search.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function outside(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);

  useEffect(() => {
    if (open && filtered.length) document.getElementById(`${listId}-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [open, active, listId, query, filtered.length]);

  function close(restoreFocus = false) {
    setOpen(false);
    if (restoreFocus) trigger.current?.focus();
  }

  function select(id: string | null) {
    onChange(id);
    close(true);
  }

  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      close(true);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setActiveIndex(Math.max(0, Math.min(filtered.length - 1, active + (event.key === "ArrowDown" ? 1 : -1))));
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      setActiveIndex(event.key === "Home" ? 0 : Math.max(0, filtered.length - 1));
    } else if (event.key === "Enter" && filtered[active]) {
      event.preventDefault();
      select(filtered[active].id);
    }
  }

  if (!boards.length) return null;

  return (
    <div
      className={`board-filter ${boards.length > 4 ? "board-filter--many" : ""}`}
      role="group"
      aria-label="Filtrar por tablero de Trello"
      ref={root}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) close();
      }}
    >
      <button type="button" className="board-filter__button" aria-pressed={!selected} onClick={() => { onChange(null); close(); }}>
        Todos
      </button>
      <div className="board-filter__buttons">
        {boards.length <= 4 ? boards.map((board) => (
          <button
            key={board.id}
            type="button"
            className="board-filter__button"
            title={board.name}
            aria-pressed={value === board.id}
            onClick={() => onChange(board.id)}
          >
            {board.label}
          </button>
        )) : null}
      </div>
      <div className="board-filter__dropdown">
        <button
          ref={trigger}
          type="button"
          className="board-filter__button board-filter__trigger"
          aria-label={selected ? `Tablero: ${selected.label}` : "Elegir tablero"}
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-controls={listId}
          data-selected={Boolean(selected)}
          title={selected?.name}
          onClick={() => { setQuery(""); setActiveIndex(0); setOpen(!open); }}
          onKeyDown={(event) => {
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault(); setQuery(""); setActiveIndex(0); setOpen(true);
            }
          }}
        >
          <span>{selected?.label ?? "Tableros"}</span><ChevronDown size={15} aria-hidden="true" />
        </button>
        {open ? (
          <div className="board-filter__popover">
            <div className="board-filter__search">
              <Search size={15} aria-hidden="true" />
              <input
                ref={search}
                aria-label="Buscar tablero"
                placeholder="Buscar tablero…"
                role="combobox"
                aria-autocomplete="list"
                aria-expanded="true"
                aria-controls={listId}
                aria-activedescendant={filtered.length ? `${listId}-${active}` : undefined}
                value={query}
                onChange={(event) => { setQuery(event.target.value); setActiveIndex(0); }}
                onKeyDown={handleKey}
              />
            </div>
            <div id={listId} role="listbox" aria-label="Tableros de Trello" className="board-filter__options">
              {filtered.map((board, index) => (
                <div
                  key={board.id}
                  id={`${listId}-${index}`}
                  role="option"
                  aria-selected={board.id === value}
                  className={`board-filter__option ${index === active ? "board-filter__option--active" : ""}`}
                  title={board.name}
                  onMouseDown={(event) => event.preventDefault()}
                  onMouseEnter={() => setActiveIndex(index)}
                  onClick={() => select(board.id)}
                >
                  <span><strong>{board.label}</strong><small>{board.name}</small></span>
                  {board.id === value ? <Check size={16} aria-hidden="true" /> : null}
                </div>
              ))}
            </div>
            {!filtered.length ? <p className="board-filter__empty" role="status">No hay tableros que coincidan.</p> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

function normalize(value: string) {
  return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLocaleLowerCase().trim();
}
