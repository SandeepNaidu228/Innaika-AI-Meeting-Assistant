export type MeetingStatus = 'UPLOADED' | 'PROCESSING' | 'READY' | 'FAILED';
export type MeetingSource = 'UPLOAD' | 'RECORDING';
export type ParticipantRole = 'ATTENDEE' | 'ORGANIZER' | 'MANAGER' | 'PROJECT_LEAD';
export type UserRole = 'MEMBER' | 'MANAGER' | 'ADMIN';
export type NotificationChannel = 'EMAIL';
export type NotificationKind =
  | 'SUMMARY'
  | 'ACTION_ITEM_ASSIGNED'
  | 'JIRA_CREATED';
export type NotificationStatus = 'QUEUED' | 'SENT' | 'FAILED' | 'SKIPPED';
export type LiveMeetingStatus = 'ACTIVE' | 'ENDED' | 'UPLOADED';
export type LivePlatform = 'zoom' | 'teams' | 'google_meet';
export type ActionItemStatus = 'OPEN' | 'DONE' | 'CANCELLED';
export type DueDateSource = 'LLM' | 'NL_PARSER' | 'MANUAL';
export type JobType =
  | 'TRANSCRIBE'
  | 'DIARIZE'
  | 'EMAIL'
  | 'SUMMARIZE'
  | 'EXTRACT_ACTIONS'
  | 'JIRA'
  | 'EMBED'
  | 'ZOOM_POLL'
  | 'TEAMS_POLL'
  | 'MEET_POLL'
  | 'NOTIFY';
export type JobStatus = 'PENDING' | 'RUNNING' | 'SUCCESS' | 'FAILED';

export interface Meeting {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  ended_at: string | null;
  status: MeetingStatus;
  duration_seconds: number | null;
  source: MeetingSource;
  original_filename: string | null;
  storage_path: string;
  language: string | null;
  /** Live pipeline stage while PROCESSING (e.g. "TRANSCRIBING"). */
  processing_stage?: string | null;
  error_message: string | null;
  /** Platform meeting id from a live-meeting upload (e.g. Zoom meeting number). */
  external_meeting_id?: string | null;
  external_source?: 'LOCAL' | 'ZOOM' | 'TEAMS' | 'GOOGLE_MEET' | null;
}

/** Map a backend ``processing_stage`` value to a human-readable label. */
export const PROCESSING_STAGE_LABELS: Record<string, string> = {
  TRANSCRIBING: 'Transcribing audio',
  TRANSCRIBING_AND_DIARIZING: 'Transcribing & identifying speakers',
  DIARIZING: 'Identifying speakers',
  GENERATING_SUMMARY: 'Generating summary',
  EXTRACTING_ACTION_ITEMS: 'Extracting action items',
  CREATING_JIRA_TICKETS: 'Creating Jira tickets',
  INDEXING_FOR_SEARCH: 'Indexing for search',
  SENDING_EMAIL: 'Sending email',
};

export function processingStageLabel(
  stage: string | null | undefined,
): string {
  if (!stage) return 'Processing';
  return PROCESSING_STAGE_LABELS[stage] ?? 'Processing';
}

export interface MeetingListResponse {
  items: Meeting[];
  total: number;
  limit: number;
  offset: number;
}

export interface Participant {
  id: string;
  meeting_id: string;
  name: string;
  email: string | null;
  role: ParticipantRole;
  /** Platform participant id (from a live-meeting fetch). */
  participant_id?: string | null;
  /** Join link (from a live-meeting fetch). */
  participant_link?: string | null;
}

/** Build the platform join URL for a meeting id, when one is derivable. */
export function platformJoinUrl(meeting: {
  external_source?: string | null;
  external_meeting_id?: string | null;
}): string | null {
  const id = meeting.external_meeting_id?.trim();
  if (!id) return null;
  if (meeting.external_source === 'ZOOM') {
    return `https://zoom.us/j/${id.replace(/\s+/g, '')}`;
  }
  if (meeting.external_source === 'GOOGLE_MEET') {
    return `https://meet.google.com/${id}`;
  }
  // Teams join URLs are only known per participant (Graph joinWebUrl).
  return null;
}

export interface LiveParticipant {
  id: string;
  live_meeting_id: string;
  display_name: string;
  participant_id: string | null;
  participant_link: string | null;
  email: string | null;
}

export interface LiveMeeting {
  id: string;
  platform: LivePlatform;
  meeting_number: string;
  topic: string;
  host_name: string;
  started_at: string;
  ended_at: string | null;
  duration_seconds: number | null;
  status: LiveMeetingStatus;
  meeting_id: string | null;
  participants: LiveParticipant[];
}

export interface User {
  id: string;
  name: string;
  email: string;
  role: UserRole;
  created_at: string;
}

export interface UserListResponse {
  items: User[];
  total: number;
  limit: number;
  offset: number;
}

export interface Notification {
  id: string;
  meeting_id: string | null;
  user_id: string | null;
  recipient_email: string;
  channel: NotificationChannel;
  kind: NotificationKind;
  subject: string;
  status: NotificationStatus;
  error_message: string | null;
  created_at: string;
  sent_at: string | null;
}

export interface NotificationListResponse {
  items: Notification[];
  total: number;
  limit: number;
  offset: number;
}

export interface Segment {
  id: string;
  meeting_id: string;
  speaker_label: string;
  speaker_name: string | null;
  start_time: number;
  end_time: number;
  text: string;
  confidence: number | null;
}

export interface SpeakerListEntry {
  speaker_label: string;
  segment_count: number;
  participant_id: string | null;
  participant_name: string | null;
}

export interface SpeakerListResponse {
  items: SpeakerListEntry[];
  /** Total number of distinct speakers detected in the meeting. */
  speaker_count: number;
}

export interface SpeakerMapping {
  id: string;
  meeting_id: string;
  speaker_label: string;
  participant_id: string | null;
}

export interface JobRun {
  id: string;
  meeting_id: string;
  job_type: JobType;
  status: JobStatus;
  started_at: string | null;
  finished_at: string | null;
  error_message: string | null;
}

export interface SummaryResponse {
  meeting_id: string;
  status: string;
  message?: string | null;
  executive_summary?: string | null;
  key_points?: string[] | null;
  decisions?: string[] | null;
  risks?: string[] | null;
  next_steps?: string[] | null;
  model?: string | null;
  generated_at?: string | null;
  needs_manual_review?: boolean | null;
}

export interface ActionItem {
  id: string;
  meeting_id: string;
  task: string;
  owner_id: string | null;
  owner_name_raw: string | null;
  due_date: string | null;
  due_date_source: DueDateSource | null;
  status: ActionItemStatus;
  confidence: number | null;
  source_text: string | null;
  created_at: string;
  updated_at: string;
}

export interface ActionItemListResponse {
  items: ActionItem[];
  status: string;
  message?: string;
}

export interface ActionItemCreatePayload {
  task: string;
  owner_name?: string | null;
  owner_id?: string | null;
  due_date_raw?: string | null;
  due_date?: string | null;
}

export interface ActionItemPatchPayload {
  status?: ActionItemStatus;
  owner_id?: string | null;
  due_date?: string | null;
  task?: string;
}

export interface ActionItemCreateResponse {
  status: string;
  message: string;
  item: any;
}

export interface JiraLink {
  id: string;
  meeting_id: string;
  action_item_id: string;
  jira_key: string;
  jira_url: string;
  created_at: string;
  error_message: string | null;
}

export interface JiraLinkListResponse {
  items: JiraLink[];
}

export interface JiraPushPayload {
  action_item_ids?: string[] | null;
}

export interface JiraPushCreatedItem {
  action_item_id: string;
  jira_key: string;
  jira_url: string;
}

export interface JiraPushSkippedItem {
  action_item_id: string;
  jira_key: string;
  jira_url: string;
}

export interface JiraPushFailedItem {
  action_item_id: string;
  error: string;
}

export interface JiraPushResponse {
  created: JiraPushCreatedItem[];
  skipped: JiraPushSkippedItem[];
  failed: JiraPushFailedItem[];
}

export interface EmailRequest {
  recipients?: string[] | null;
  subject?: string | null;
}

export interface EmailResponse {
  status: string;
  recipients: string[];
  delivered_via: string;
  path: string | null;
  message?: string | null;
}

export interface SearchMatch {
  // Phase 7 (FR-12) shape: a hit may come from ChromaDB (a chunk
  // from the embedding pipeline) or from the PostgreSQL ``ILIKE``
  // fallback (a synthesized ``segment-{id}`` chunk id).
  chunk_id: string;
  text: string;
  score: number;
  source_type: string;
  speaker_label: string | null;
  start_time: number | null;
  end_time: number | null;
  meeting_id: string;
}

export interface SearchMeetingResult {
  meeting: Meeting;
  matches: SearchMatch[];
}

export interface SearchResponse {
  meetings: SearchMeetingResult[];
  query: string;
  total_meetings: number;
  backend: 'chroma' | 'keyword';
}

export interface ChatCitation {
  meeting_id: string | null;
  meeting_title: string;
  chunk_id: string | null;
  text: string;
  source_type: string | null;
  speaker_label: string | null;
  start_time: number | null;
  end_time: number | null;
  score: number;
}

export interface ChatTurn {
  role: 'user' | 'assistant';
  content: string;
}

export interface ChatRequest {
  question: string;
  meeting_id?: string;
  top_k?: number;
  /** Optional prior turns for multi-turn follow-ups (backward compatible). */
  history?: ChatTurn[];
  /**
   * Restrict the answer to a single speaker's transcript content
   * (e.g. "SPEAKER_00"). Omit/null for the whole meeting.
   */
  speaker_label?: string | null;
}

export interface ChatResponse {
  answer: string;
  status: 'OK';
  citations: ChatCitation[];
}

export interface HealthResponse {
  status: string;
  db: string;
  whisper_available: boolean;
  diarization_available: boolean;
  llm_provider?: string;
  ollama_available: boolean;
  chroma: boolean;
  jira_available?: boolean;
  integrations?: {
    zoom?: boolean;
    teams?: boolean;
    google_meet?: boolean;
    jira?: boolean;
  };
}

export interface RecordingStartRequest {
  title: string;
}

export interface RecordingStartResponse {
  meeting_id: string;
  started_at: string;
}

export interface RecordingStopResponse {
  meeting_id: string;
  status: string;
  ended_at: string;
}

export interface LiveMeetingUploadResponse {
  meeting_id: string;
  meeting_title: string;
  participants: number;
}
