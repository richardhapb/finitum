// User types
export interface User {
  id: string;
  username: string;
  email: string;
  bank: string;
  last_update: string;
  has_google_credentials?: boolean;
  is_google_credentials_valid?: boolean;
  forwarding_active?: boolean;
  last_email_received_at?: string | null;
}

export interface IngestAddress {
  address: string;
}

export interface ForwardingConfirmation {
  url?: string;
  code?: string;
}

export interface IngestConfirmationResponse {
  confirmation: ForwardingConfirmation | null;
}

export interface UserCreate {
  username: string;
  email: string;
  password: string;
  bank: string;
}

export interface UserUpdate {
  username?: string;
  bank?: string;
}

export interface Bank {
  id: string;
  name: string;
  senders?: string[];
}

export interface UserLogin {
  username?: string;
  email?: string;
  password: string;
}

export interface UserLoginResponse {
  user: User;
}

// Expense types
export interface Expense {
  id: number;
  user_id: number;
  commerce: string;
  amount: number;
  currency: string;
  category_id: number;
  category_slug: string;
  category_name: string;
  category_is_custom: boolean;
  date: string;
  description?: string;
}

export interface CreateExpenseRequest {
  commerce: string;
  amount: number;
  currency: string;
  category_id: number;
  date?: string;
  description?: string;
}

// Transference types
export interface Transference {
  id: number;
  user_id: number;
  recipient: string;
  amount: number;
  currency: string;
  category: string;
  category_slug: string;
  category_name: string;
  date: string;
  description?: string;
}

export interface Category {
  id: number;
  slug: string;
  name: string;
  name_en: string;
  name_es: string;
  is_custom: boolean;
  /** A built-in category the user renamed or whose keywords they replaced. */
  is_modified: boolean;
  patterns: string[];
}

export interface CreateCategoryRequest {
  name: string;
  /** Legacy single-keyword field, still accepted by the API. */
  pattern?: string;
  patterns?: string[];
}

export interface UpdateCategoryRequest {
  name?: string;
  patterns?: string[];
}

export interface DeleteCategoryResponse {
  msg: string;
  reassigned_expenses: number;
}

export interface RecategorizeResponse {
  msg: string;
  expenses_updated: number;
  transferences_updated: number;
}

export interface GenericResponse {
  msg: string;
}

export interface EmailScanResponse {
  msg: string;
  task_id: string;
}

// API keys
export type ApiKeyScope = "read" | "write";

export interface ApiKey {
  id: number;
  name: string;
  prefix: string;
  scopes: ApiKeyScope[];
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
}

export interface ApiKeyCreated extends ApiKey {
  // Shown once, at creation.
  key: string;
}

export interface CreateApiKeyRequest {
  name: string;
  scopes: ApiKeyScope[];
  expires_in_days?: number | null;
}

// Audit log
export interface AuditEntry {
  id: number;
  created_at: string;
  actor_type: "session" | "api_key";
  api_key_id: number | null;
  action: string;
  entity_type: string;
  entity_id: number | null;
  before: unknown;
  after: unknown;
  ip: string | null;
  user_agent: string | null;
}
