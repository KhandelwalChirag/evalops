// Benchy API — typed TypeScript client (v1 surface).
//
// Generation:
//   python -m benchy.openapi --out benchy/openapi.json
//   npx openapi-typescript benchy/openapi.json -o benchy/api_client.ts
//
// This hand-maintained equivalent covers every v1 route so the client
// compiles and runs today; regenerate it with openapi-typescript in CI
// and diff against this file. The Python-side CI check validates that
// benchy/openapi.json still contains /api/v1/runs, /api/v1/health, and
// /api/v1/projects.

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue };

export interface Problem {
  type: string;
  title: string;
  status: number;
  detail: string;
  instance: string;
  code: string;
  fields: Record<string, string>;
}

export class BenchyApiError extends Error {
  status: number;
  problem: Problem | null;

  constructor(status: number, body: unknown) {
    const problem = (body as Problem) ?? null;
    super(problem?.detail ?? `Benchy API error (${status})`);
    this.name = "BenchyApiError";
    this.status = status;
    this.problem = problem;
  }
}

export interface ProjectIn {
  name?: string;
}

export interface SourceIn {
  project_id?: string | null;
  repo_url: string;
  commit?: string;
  subdir?: string;
}

export interface ScanIn {
  source_id: string;
  benchmark_family?: string;
  hints?: Record<string, JsonValue>;
}

export interface FreezeIn {
  reason?: string;
}

export interface RetryGatesIn {
  reason?: string;
  manifest?: Record<string, JsonValue> | null;
}

export interface ArmIn {
  benchmark_version_id?: string | null;
  model_ids?: string[];
  model_id?: string | null;
}

export interface RunIn {
  project_id?: string | null;
  harness_manifest_id: string;
  benchmark_version_id: string;
  arms?: ArmIn[];
  task_ids: string[];
  trials_per_task?: number;
  budget?: Record<string, JsonValue>;
  concurrency?: Record<string, JsonValue>;
  retries?: Record<string, JsonValue>;
  verification?: Record<string, JsonValue>;
  baseline_run_id?: string | null;
  metadata?: Record<string, JsonValue>;
}

export interface ReasonIn {
  reason?: string;
}

export interface RetryTrialIn {
  trial_id: string;
  reason?: string;
}

export interface RerunVerifyIn {
  repeats?: number;
}

export interface ActionIn {
  type: string;
  trial_id?: string | null;
  task_id?: string | null;
  reason: string;
  payload?: Record<string, JsonValue>;
}

export interface EndpointIn {
  project_id?: string | null;
  provider?: string;
  base_url?: string;
  label?: string;
  api_key_env?: string;
  api_key_ref?: string;
  models?: Array<Record<string, JsonValue>>;
  model_id?: string;
  pricing?: Record<string, JsonValue>;
}

export interface RotateKeyIn {
  api_key?: string;
  api_key_env?: string;
  api_key_ref?: string;
  reason?: string;
}

export interface ProviderTestIn {
  endpoint_id?: string;
  provider?: string;
  model_id?: string;
  model_ref?: string;
  base_url?: string;
  api_key?: string;
  api_key_env?: string;
  timeout_s?: number;
}

export interface RegisterBenchmarkIn {
  name: string;
  source?: string;
  license?: string;
  verifier_mode?: string;
  version?: string;
  terminal_bench?: boolean;
  task_dirs?: string[];
  description?: string;
  build_images?: boolean;
  async_job?: boolean;
  image_cache?: "reuse" | "rebuild";
  image_visibility?: "local" | "private";
  image_namespace?: string;
}

export interface BenchmarkJob {
  job_id: string;
  kind: string;
  status: "queued" | "running" | "succeeded" | "failed";
  phase: string;
  message: string;
  progress: { current: number; total: number; percent: number; [key: string]: JsonValue };
  result: Record<string, JsonValue> | null;
  error: Record<string, JsonValue> | null;
  terminal: boolean;
}

export interface ProposalActionIn {
  reason?: string;
}

export interface SetupSessionIn {
  project_id?: string | null;
  repo_url: string;
  commit?: string;
  subdir?: string;
  benchmark_version_ids: string[];
  scope?: "full" | "subset";
  task_ids?: string[];
  model_ref: string;
  provider?: string;
  base_url?: string;
  api_key?: string;
  api_key_env?: string;
  assistant_harness?: "claude-code" | "codex" | "opencode" | "builtin";
  benchmark_family?: string;
  trials_per_task?: number;
  verification_repeats?: number;
  max_usd?: number | null;
  max_wall_clock_s?: number | null;
  concurrency?: number | null;
  auto_start?: boolean;
}

export interface SetupStartIn {
  reason?: string;
}

export interface SetupCancelIn {
  reason?: string;
}

export interface SetupConcurrencyIn {
  concurrency?: number | null;
  use_recommendation?: boolean;
}

export interface SettingsIn {
  max_workers?: number | null;
  sim_delay?: number | null;
  demo_mode?: boolean | null;
}

export interface RequestOptions {
  idempotencyKey?: string;
  projectId?: string;
  signal?: AbortSignal;
}

interface FetchInit {
  method: string;
  headers: Record<string, string>;
  body?: string;
  signal?: AbortSignal;
}

export class BenchyClient {
  baseUrl: string;
  token?: string;

  constructor(baseUrl = "http://127.0.0.1:8787", token?: string) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
    this.token = token;
  }

  private async request<T>(
    method: string,
    path: string,
    body?: unknown,
    options: RequestOptions = {},
  ): Promise<T> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      Accept: "application/json",
    };
    if (this.token) headers.Authorization = `Bearer ${this.token}`;
    if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
    const url = `${this.baseUrl}/api/v1${path}`;
    const init: FetchInit = { method, headers };
    if (body !== undefined) init.body = JSON.stringify(body);
    if (options.signal) init.signal = options.signal;
    const response = await fetch(url, init as RequestInit);
    const text = await response.text();
    const parsed = text ? (JSON.parse(text) as unknown) : ({} as unknown);
    if (!response.ok) throw new BenchyApiError(response.status, parsed);
    return parsed as T;
  }

  // -- health / projects / stats -------------------------------------
  health(): Promise<Record<string, JsonValue>> {
    return this.request("GET", "/health");
  }

  stats(): Promise<Record<string, JsonValue>> {
    return this.request("GET", "/stats");
  }

  listProjects(): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    return this.request("GET", "/projects");
  }

  createProject(body: ProjectIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/projects", body, options);
  }

  // -- sources / harnesses -------------------------------------------
  listSources(projectId?: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return this.request("GET", `/sources${query}`);
  }

  createSource(body: SourceIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/sources", body, options);
  }

  scanHarness(body: ScanIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/harnesses:scan", body, options);
  }

  listHarnesses(projectId?: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return this.request("GET", `/harnesses${query}`);
  }

  getHarness(harnessId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/harnesses/${encodeURIComponent(harnessId)}`);
  }

  freezeHarness(harnessId: string, body: FreezeIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/harnesses/${encodeURIComponent(harnessId)}:freeze`, body, options);
  }

  retryGates(harnessId: string, body: RetryGatesIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/harnesses/${encodeURIComponent(harnessId)}:retry-gates`, body, options);
  }

  // -- benchmarks ----------------------------------------------------
  listBenchmarks(projectId?: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return this.request("GET", `/benchmarks${query}`);
  }

  getBenchmarkVersion(benchmarkId: string, version: string): Promise<Record<string, JsonValue>> {
    return this.request(
      "GET",
      `/benchmarks/${encodeURIComponent(benchmarkId)}/versions/${encodeURIComponent(version)}`,
    );
  }

  registerBenchmark(body: RegisterBenchmarkIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/benchmarks:register", body, options);
  }

  listBenchmarkJobs(projectId?: string, status?: string, limit = 50): Promise<{ items: BenchmarkJob[]; next_cursor: string | null }> {
    const params = new URLSearchParams({ limit: String(limit) });
    if (projectId) params.set("project_id", projectId);
    if (status) params.set("status", status);
    return this.request("GET", `/benchmarks/jobs?${params.toString()}`);
  }

  getBenchmarkJob(jobId: string): Promise<BenchmarkJob> {
    return this.request("GET", `/benchmarks/jobs/${encodeURIComponent(jobId)}`);
  }

  getBenchmarkJobEvents(jobId: string, afterSeq = 0): Promise<Record<string, JsonValue>> {
    return this.request(
      "GET",
      `/benchmarks/jobs/${encodeURIComponent(jobId)}/events?after_seq=${afterSeq}`,
    );
  }

  runBenchmarkHealth(benchmarkId: string, version: string, repeats = 3, asyncJob = true): Promise<Record<string, JsonValue>> {
    return this.request(
      "POST",
      `/benchmarks/${encodeURIComponent(benchmarkId)}/versions/${encodeURIComponent(version)}:health?repeats=${repeats}&async=${asyncJob}`,
    );
  }

  // -- models / endpoints --------------------------------------------
  listModels(provider?: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = provider ? `?provider=${encodeURIComponent(provider)}` : "";
    return this.request("GET", `/models${query}`);
  }

  listEndpoints(): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    return this.request("GET", "/endpoints");
  }

  createEndpoint(body: EndpointIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/endpoints", body, options);
  }

  probeModels(body: Record<string, JsonValue>): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/models:probe", body);
  }

  testConnection(body: ProviderTestIn): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/models:test-connection", body);
  }

  endpointKeyStatus(endpointId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/endpoints/${encodeURIComponent(endpointId)}/key`);
  }

  rotateEndpointKey(
    endpointId: string,
    body: RotateKeyIn,
    options: RequestOptions = {},
  ): Promise<Record<string, JsonValue>> {
    return this.request(
      "POST",
      `/endpoints/${encodeURIComponent(endpointId)}:rotate-key`,
      body,
      options,
    );
  }

  deleteEndpointKey(
    endpointId: string,
    reason = "delete endpoint key",
    options: RequestOptions = {},
  ): Promise<Record<string, JsonValue>> {
    const query = `?reason=${encodeURIComponent(reason)}`;
    return this.request(
      "DELETE",
      `/endpoints/${encodeURIComponent(endpointId)}/key${query}`,
      undefined,
      options,
    );
  }

  preflightModel(
    body: { model_ref: string; task_count?: number; full_run?: boolean | null },
  ): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/models:preflight", body);
  }

  // -- runs ----------------------------------------------------------
  createRun(body: RunIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/runs", body, options);
  }

  listRuns(params: { project_id?: string; status?: string; limit?: number; cursor?: string } = {}): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]),
    ).toString();
    return this.request("GET", `/runs${query ? `?${query}` : ""}`);
  }

  getRun(runId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/runs/${encodeURIComponent(runId)}`);
  }

  planRun(runId: string, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:plan`, {}, options);
  }

  startRun(runId: string, body: ReasonIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:start`, body, options);
  }

  pauseRun(runId: string, body: ReasonIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:pause`, body, options);
  }

  resumeRun(runId: string, body: ReasonIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:resume`, body, options);
  }

  cancelRun(runId: string, body: ReasonIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:cancel`, body, options);
  }

  retryTrial(runId: string, body: RetryTrialIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:retry-trial`, body, options);
  }

  listTrials(runId: string, params: { state?: string; model_id?: string; task_id?: string; limit?: number; offset?: number } = {}): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]),
    ).toString();
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/trials${query ? `?${query}` : ""}`);
  }

  getTrial(runId: string, trialId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trialId)}`);
  }

  rerunVerifier(runId: string, trialId: string, body: RerunVerifyIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trialId)}:verify`, body, options);
  }

  listEvents(runId: string, params: { after_seq?: number; limit?: number; kind?: string; trial_id?: string } = {}): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null; last_seq: number }> {
    const query = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]),
    ).toString();
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/events${query ? `?${query}` : ""}`);
  }

  // -- reports / evidence --------------------------------------------
  getReport(runId: string, format: "md" | "json" | "html" = "json"): Promise<unknown> {
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/report?format=${format}`);
  }

  getEvidence(runId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/evidence`);
  }

  verifyRun(runId: string, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}:verify`, {}, options);
  }

  runAction(runId: string, body: ActionIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/runs/${encodeURIComponent(runId)}/actions`, body, options);
  }

  listRunActions(runId: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    return this.request("GET", `/runs/${encodeURIComponent(runId)}/actions`);
  }

  // -- agents / settings ---------------------------------------------
  listAgentRuns(projectId?: string): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return this.request("GET", `/agents/runs${query}`);
  }

  getAgentRun(agentRunId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/agents/runs/${encodeURIComponent(agentRunId)}`);
  }

  getProposal(proposalId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/agents/proposals/${encodeURIComponent(proposalId)}`);
  }

  approveProposal(proposalId: string, body: ProposalActionIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/agents/proposals/${encodeURIComponent(proposalId)}:approve`, body, options);
  }

  rejectProposal(proposalId: string, body: ProposalActionIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/agents/proposals/${encodeURIComponent(proposalId)}:reject`, body, options);
  }

  // -- guided setup --------------------------------------------------
  getSetupOptions(projectId?: string): Promise<Record<string, JsonValue>> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return this.request("GET", `/setup/options${query}`);
  }

  listSetupSessions(params: { project_id?: string; limit?: number; cursor?: string } = {}): Promise<{ items: Array<Record<string, JsonValue>>; next_cursor: string | null }> {
    const query = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]),
    ).toString();
    return this.request("GET", `/setup/sessions${query ? `?${query}` : ""}`);
  }

  createSetupSession(body: SetupSessionIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/setup/sessions", body, options);
  }

  getSetupSession(sessionId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/setup/sessions/${encodeURIComponent(sessionId)}`);
  }

  updateSetupConcurrency(sessionId: string, body: SetupConcurrencyIn, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("PATCH", `/setup/sessions/${encodeURIComponent(sessionId)}`, body, options);
  }

  startSetupSession(sessionId: string, body: SetupStartIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    // Returns 202 with the durable session + job; poll getSetupSession (or
    // getSetupJob) for phases instead of holding the request open.
    return this.request("POST", `/setup/sessions/${encodeURIComponent(sessionId)}:start`, body, options);
  }

  retrySetupSession(sessionId: string, body: SetupStartIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/setup/sessions/${encodeURIComponent(sessionId)}:retry`, body, options);
  }

  cancelSetupSession(sessionId: string, body: SetupCancelIn = {}, options: RequestOptions = {}): Promise<Record<string, JsonValue>> {
    return this.request("POST", `/setup/sessions/${encodeURIComponent(sessionId)}:cancel`, body, options);
  }

  getSetupJob(sessionId: string): Promise<Record<string, JsonValue>> {
    return this.request("GET", `/setup/sessions/${encodeURIComponent(sessionId)}/job`);
  }

  getSettings(): Promise<Record<string, JsonValue>> {
    return this.request("GET", "/settings");
  }

  updateSettings(body: SettingsIn): Promise<Record<string, JsonValue>> {
    return this.request("POST", "/settings", body);
  }
}

// SSE helper: replays the event store; reconnect with Last-Event-ID.
export function streamEvents(
  baseUrl: string,
  runId: string,
  onEvent: (event: string, data: Record<string, JsonValue>) => void,
  afterSeq = 0,
  signal?: AbortSignal,
): EventSource {
  const source = new EventSource(
    `${baseUrl.replace(/\/$/, "")}/api/v1/runs/${encodeURIComponent(runId)}/stream?after=${afterSeq}`,
  );
  const kinds = ["trial.state", "trial.result", "sandbox.log", "gateway.call", "verifier.result", "action", "budget", "agent.step", "run.finished"];
  for (const kind of kinds) {
    source.addEventListener(kind, (event: MessageEvent) => {
      try {
        onEvent(kind, JSON.parse(event.data) as Record<string, JsonValue>);
      } catch {
        // Non-JSON event payloads are surfaced as empty objects.
        onEvent(kind, {});
      }
    });
  }
  if (signal) {
    signal.addEventListener("abort", () => source.close());
  }
  return source;
}
