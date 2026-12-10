
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  ArrowLeft,
  ArrowUpRight,
  AudioLines,
  CheckCircle2,
  FileAudio,
  FileVideo,
  ShieldCheck,
  Sparkles,
  UploadCloud,
  X,
} from "lucide-react";

import { meetingsApi } from "../api";
import { UploadDropzone } from "../components/UploadDropzone";
import { AsyncButton } from "../components/AsyncButton";
import { usePendingAction } from "../hooks/usePending";

export function NewMeeting() {
  const navigate = useNavigate();
  const [title, setTitle] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<string | null>(null);
  const uploadAction = usePendingAction();

  async function onUpload(e: React.FormEvent) {
    e.preventDefault();

    if (!file || !title.trim()) return;

    setError(null);

    await uploadAction.run(async () => {
      try {
        const meeting = await meetingsApi.upload(file, title.trim());
        navigate(`/meetings/${meeting.id}`);
      } catch (e: any) {
        setError(e?.message ?? "Upload failed. Please try again.");
      }
    });
  }

  const fileSize = file
    ? file.size < 1024 * 1024
      ? `${(file.size / 1024).toFixed(1)} KB`
      : `${(file.size / (1024 * 1024)).toFixed(1)} MB`
    : null;

  const isVideo = file?.type.startsWith("video/");

  return (
    <div className="innaika-upload-page">
      <div className="innaika-page-intro">
        <div>
          <div className="innaika-eyebrow">
            <span className="innaika-eyebrow__dot" />
            MEETING WORKSPACE
          </div>

          <h1 className="innaika-page-title">Bring your meeting to life.</h1>

          <p className="innaika-page-description">
            Upload a recording and let Innaika turn the conversation into
            searchable knowledge, summaries and actionable insights.
          </p>
        </div>

        <Link to="/" className="innaika-back-link">
          <ArrowLeft size={15} />
          Back to overview
        </Link>
      </div>

      {error && (
        <div className="innaika-inline-error" role="alert">
          {error}
        </div>
      )}

      <div className="innaika-upload-layout">
        <section className="innaika-upload-main">
          <div className="innaika-section-heading">
            <div>
              <span className="innaika-step-label">STEP 01</span>
              <h2>Meeting details</h2>
              <p>Give this recording a name you'll recognize later.</p>
            </div>
          </div>

          <form onSubmit={onUpload}>
            <div className="innaika-form-field">
              <label htmlFor="meeting-title">Meeting title</label>
              <input
                id="meeting-title"
                className="innaika-field"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="e.g. Product strategy — Weekly sync"
                maxLength={200}
                required
              />
              <span className="innaika-field-hint">
                Use a clear title to make this meeting easier to find.
              </span>
            </div>

            <div className="innaika-section-heading innaika-upload-file-heading">
              <div>
                <span className="innaika-step-label">STEP 02</span>
                <h2>Upload recording</h2>
                <p>Select an audio or video recording from your device.</p>
              </div>
            </div>

            <div className="innaika-dropzone-shell">
              <UploadDropzone file={file} onFile={setFile} />
            </div>

            {file && (
              <div className="innaika-selected-file">
                <div className="innaika-selected-file__icon">
                  {isVideo ? (
                    <FileVideo size={20} />
                  ) : (
                    <FileAudio size={20} />
                  )}
                </div>

                <div className="innaika-selected-file__info">
                  <strong>{file.name}</strong>
                  <span>
                    {fileSize} · {isVideo ? "Video recording" : "Audio recording"}
                  </span>
                </div>

                <CheckCircle2
                  className="innaika-selected-file__check"
                  size={19}
                />

                <button
                  type="button"
                  className="innaika-remove-file"
                  onClick={() => setFile(null)}
                  aria-label="Remove selected file"
                  title="Remove file"
                >
                  <X size={16} />
                </button>
              </div>
            )}

            <div className="innaika-upload-submit">
              <div className="innaika-upload-submit__note">
                <ShieldCheck size={17} />
                <span>Your recording is processed in your workspace.</span>
              </div>

              <AsyncButton
                className="innaika-primary-button"
                type="submit"
                pending={uploadAction.pending}
                pendingLabel="Uploading recording..."
                disabled={!file || !title.trim()}
              >
                <UploadCloud size={17} />
                Upload meeting
                <ArrowUpRight size={16} />
              </AsyncButton>
            </div>
          </form>
        </section>

        <aside className="innaika-upload-aside">
          <div className="innaika-process-card">
            <div className="innaika-process-card__icon">
              <Sparkles size={20} />
            </div>

            <span className="innaika-card-kicker">WHAT HAPPENS NEXT</span>
            <h3>From recording to understanding.</h3>
            <p>
              Once uploaded, Innaika automatically processes your meeting and
              organizes its important information.
            </p>

            <div className="innaika-process-list">
              <div>
                <span className="innaika-process-list__number">01</span>
                <div>
                  <strong>Transcription</strong>
                  <span>Convert speech into searchable text.</span>
                </div>
              </div>

              <div>
                <span className="innaika-process-list__number">02</span>
                <div>
                  <strong>Speaker identification</strong>
                  <span>Organize the conversation by speaker.</span>
                </div>
              </div>

              <div>
                <span className="innaika-process-list__number">03</span>
                <div>
                  <strong>Meeting intelligence</strong>
                  <span>Generate summaries and action items.</span>
                </div>
              </div>

              <div>
                <span className="innaika-process-list__number">04</span>
                <div>
                  <strong>Search and ask</strong>
                  <span>Find details and ask questions later.</span>
                </div>
              </div>
            </div>
          </div>

          <div className="innaika-supported-card">
            <div className="innaika-supported-card__icon">
              <AudioLines size={18} />
            </div>
            <div>
              <strong>Supported formats</strong>
              <p>MP3, WAV, M4A, MP4 and WebM.</p>
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
