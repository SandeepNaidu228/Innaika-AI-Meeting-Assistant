import { useRef, useState } from 'react';

interface Props {
  file: File | null;
  onFile: (f: File | null) => void;
  accept?: string;
}

export function UploadDropzone({
  file,
  onFile,
  accept = 'audio/*,video/*,.mp3,.wav,.mp4,.m4a,.m4b,.m4v,.webm,.mov,.mkv,.aac,.ogg,.oga,.opus,.flac,.wma,.mpg,.mpeg,.avi,.3gp',
}: Props) {
  const [drag, setDrag] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  function onDrop(e: React.DragEvent) {
    e.preventDefault();
    setDrag(false);
    const dropped = e.dataTransfer.files?.[0];
    if (dropped) onFile(dropped);
  }

  return (
    <div
      className={`dropzone${drag ? ' dragover' : ''}`}
      onClick={() => inputRef.current?.click()}
      onDragOver={(e) => {
        e.preventDefault();
        setDrag(true);
      }}
      onDragLeave={() => setDrag(false)}
      onDrop={onDrop}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') inputRef.current?.click();
      }}
    >
      <input
        ref={inputRef}
        type="file"
        accept={accept}
        style={{ display: 'none' }}
        onChange={(e) => onFile(e.target.files?.[0] ?? null)}
      />
      {file ? (
        <div>
          <strong>{file.name}</strong>
          <div className="muted">{(file.size / 1024 / 1024).toFixed(2)} MB</div>
          <button
            type="button"
            className="btn secondary"
            style={{ marginTop: '0.5rem' }}
            onClick={(e) => {
              e.stopPropagation();
              onFile(null);
              if (inputRef.current) inputRef.current.value = '';
            }}
          >
            Remove
          </button>
        </div>
      ) : (
        <div>
          <p style={{ margin: 0 }}>Drag &amp; drop a file or click to browse</p>
          <p className="muted" style={{ margin: 0 }}>
            Accepted: mp3, wav, mp4, m4a, webm, mov, mkv, ogg, flac, aac,
            avi (max 500MB)
          </p>
        </div>
      )}
    </div>
  );
}
