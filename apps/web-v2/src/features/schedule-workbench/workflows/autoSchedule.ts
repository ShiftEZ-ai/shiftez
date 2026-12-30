import { request } from "../../../core/api/client";
import { sendScheduleCommand } from "../api";
export type SolverStatus = "OPTIMAL" | "FEASIBLE" | "INFEASIBLE" | "UNKNOWN";
export interface SolverProgress {
  status?: SolverStatus;
  progress: number;
  message: string;
}
export function solverStatusLabel(status: SolverStatus): SolverStatus {
  return status;
}
export function isOptimal(status: SolverStatus | undefined): boolean {
  return status === "OPTIMAL";
}
export function parseSolverStatus(value: unknown): SolverStatus | undefined {
  return value === "OPTIMAL" ||
    value === "FEASIBLE" ||
    value === "INFEASIBLE" ||
    value === "UNKNOWN"
    ? value
    : undefined;
}
export function parseSolverProgress(value: unknown): SolverProgress {
  const data =
    value && typeof value === "object"
      ? (value as Record<string, unknown>)
      : {};
  return {
    status: parseSolverStatus(data.status ?? data.result_status),
    progress:
      typeof data.progress === "number"
        ? Math.max(0, Math.min(1, data.progress))
        : 0,
    message:
      typeof data.message === "string"
        ? data.message
        : "Solver progress updated",
  };
}
export function createAutoScheduleStream(
  path: string,
  onProgress: (progress: SolverProgress) => void,
  signal?: AbortSignal,
): EventSource | null {
  if (typeof EventSource === "undefined") return null;
  const source = new EventSource(path);
  source.addEventListener("progress", (event) => {
    try {
      onProgress(parseSolverProgress(JSON.parse((event as MessageEvent).data)));
    } catch {
      onProgress({ progress: 0, message: "Could not read solver progress" });
    }
  });
  source.addEventListener("complete", (event) => {
    try {
      onProgress(parseSolverProgress(JSON.parse((event as MessageEvent).data)));
    } catch {}
    source.close();
  });
  signal?.addEventListener("abort", () => source.close(), { once: true });
  return source;
}
export interface AutoScheduleReceipt {
  runId: string;
  status: SolverStatus;
  revision: number;
  mandatoryRulesPreserved: boolean;
}
interface JobResponse {
  job?: Record<string, unknown>;
}
function statusFrom(value: unknown): SolverStatus {
  return parseSolverStatus(value) ?? "UNKNOWN";
}
export async function startAutoSchedule(input: {
  rotaId: string;
  revision: number;
  scope?: string;
}): Promise<AutoScheduleReceipt> {
  const result = (await sendScheduleCommand({
    kind: "generation.sequence.start",
    targetId: input.rotaId,
    expectedRevision: input.revision,
    payload: { workspace_id: input.rotaId, scope: input.scope ?? "workspace" },
  })) as Record<string, unknown>;
  const runId = String(result.job_id ?? result.id ?? result.run_id ?? "");
  if (!runId)
    return {
      runId: "",
      status: statusFrom(result.status),
      revision: Number(result.revision ?? input.revision),
      mandatoryRulesPreserved: result.mandatory_rules_preserved !== false,
    };
  const receipt = await pollAutoSchedule(runId);
  return {
    runId,
    status: statusFrom(receipt.status),
    revision: Number(receipt.revision ?? input.revision),
    mandatoryRulesPreserved: receipt.mandatory_rules_preserved !== false,
  };
}
export async function pollAutoSchedule(
  jobId: string,
  signal?: AbortSignal,
): Promise<Record<string, unknown>> {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    const response = await request<JobResponse>(
      `/api/jobs/${encodeURIComponent(jobId)}`,
      { signal },
    );
    const job = response.job ?? {};
    const status = String(job.status ?? "");
    const result =
      job.result && typeof job.result === "object"
        ? (job.result as Record<string, unknown>)
        : {};
    if (
      ["complete", "completed", "failed", "cancelled", "done"].includes(
        status,
      ) ||
      result.status
    )
      return {
        ...job,
        ...result,
        status: statusFrom(
          result.status ?? job.solver_status ?? job.status,
        ) as SolverStatus,
      };
    await new Promise((resolve) =>
      setTimeout(resolve, Math.min(1000 + attempt * 100, 3000)),
    );
  }
  return {
    status: "UNKNOWN",
    message: "Solver job did not finish within the polling window",
  };
}
