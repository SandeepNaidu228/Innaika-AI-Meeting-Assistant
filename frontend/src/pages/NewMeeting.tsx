import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { meetingsApi } from '../api';
import { UploadDropzone } from '../components/UploadDropzone';
import { AsyncButton } from '../components/AsyncButton';
import { usePendingAction } from '../hooks/usePending';

const Icons = {
  upload: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M16 16l-4-4-4 4" />
      <path d="M12 12v9" />
      <path d="M20.39 18.39A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.3" />
    </svg>
  ),
};

export function NewMeeting() {
  const navigate = useNavigate();
  const [title, setTitle] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<string | null>(null);
  // One upload at a time: rapid double-clicks / Enter presses on the
  // submit button can never create a duplicate meeting.
  const uploadAction = usePendingAction();

  async function onUpload(e: React.FormEvent) {
    e.preventDefault();
    if (!file || !title.trim()) return;
    setError(null);
    await uploadAction.run(async () => {
      try {
        const m = await meetingsApi.upload(file, title.trim());
        navigate(`/meetings/${m.id}`);
      } catch (e: any) {
        setError(e.message ?? 'Upload failed');
      }
    });
  }

  return (
    <div className="fade-in-up">
      {/* Standard page header */}
      <div className="page-header">
        <div>
          <h1 className="page-header__title">New Meeting</h1>
          <p className="page-header__subtitle">
            Bring a recording into the assistant — upload an existing file and
            AI handles the rest.
          </p>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      <div className="row wrap" style={{ alignItems: 'stretch', gap: 20 }}>
        {/* Upload card */}
        <div className="card flex-1" style={{ minWidth: 320, marginBottom: 0 }}>
          <div className="row" style={{ marginBottom: 16 }}>
            <div className="stat-card__icon stat-card__icon--blue">{Icons.upload}</div>
            <div>
              <h3 style={{ margin: 0 }}>Upload Audio / Video</h3>
              <p className="muted" style={{ marginTop: 4 }}>
                MP3, WAV, M4A, MP4, WebM — recordings of any length.
              </p>
            </div>
          </div>
          <form onSubmit={onUpload} className="col">
            <label>
              <span className="form-label">Title</span>
              <input
                className="input"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="e.g. Weekly standup"
                required
              />
            </label>
            <UploadDropzone file={file} onFile={setFile} />
            <AsyncButton
              className="btn btn--lg"
              type="submit"
              pending={uploadAction.pending}
              pendingLabel="Uploading…"
              disabled={!file || !title.trim()}
            >
              {Icons.upload}
              Upload
            </AsyncButton>
          </form>
        </div>

      </div>
    </div>
  );
}
