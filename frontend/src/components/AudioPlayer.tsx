import { useRef, useState } from 'react';

interface Props {
  src: string;
}

export function AudioPlayer({ src }: Props) {
  const ref = useRef<HTMLAudioElement>(null);
  const [error, setError] = useState<string | null>(null);

  return (
    <div>
      <audio
        ref={ref}
        src={src}
        controls
        preload="metadata"
        style={{ width: '100%' }}
        onError={() => setError('Failed to load audio')}
      />
      {error && <div className="error-banner">{error}</div>}
    </div>
  );
}
