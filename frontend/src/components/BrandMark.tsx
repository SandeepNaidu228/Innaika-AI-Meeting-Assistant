
import { AudioWaveform } from "lucide-react";

export function BrandMark({ compact = false }: { compact?: boolean }) {
  return (
    <div className={`innaika-brand${compact ? " innaika-brand--compact" : ""}`}>
      <span className="innaika-brand__symbol">
        <AudioWaveform size={21} strokeWidth={2.2} />
      </span>
      {!compact && (
        <span className="innaika-brand__word">
          innaika<span>.</span>
        </span>
      )}
    </div>
  );
}
