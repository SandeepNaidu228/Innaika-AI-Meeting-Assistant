
import { useRef, useState } from "react";
import { AudioLines, Headphones } from "lucide-react";

interface Props {
  src: string;
}

export function AudioPlayer({ src }: Props) {
  const ref = useRef<HTMLAudioElement>(null);
  const [error, setError] = useState<string | null>(null);

  return (
    <section className="innaika-audio">
      <div className="innaika-audio__identity">
        <span className="innaika-audio__icon">
          <AudioLines size={19} />
        </span>
        <div className="innaika-audio__copy">
          <strong>Meeting recording</strong>
          <span>
            <Headphones size={12} />
            Original audio
          </span>
        </div>
      </div>

      <audio
        ref={ref}
        src={src}
        controls
        preload="metadata"
        className="innaika-audio__controls"
        onError={() => setError("Failed to load audio")}
      />

      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}
    </section>
  );
}
