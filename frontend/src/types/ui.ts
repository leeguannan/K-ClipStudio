/** UI 层共享类型：异步动作状态机。 */

export type ActionStatus = "idle" | "pending" | "success" | "error";

export interface ActionState {
  status: ActionStatus;
  message: string;
}

export const IDLE_ACTION: ActionState = { status: "idle", message: "" };

export const pendingAction = (message: string): ActionState => ({
  status: "pending",
  message,
});

export const successAction = (message: string): ActionState => ({
  status: "success",
  message,
});

export const errorAction = (message: string): ActionState => ({
  status: "error",
  message,
});

/** 统一的动作反馈条配色。 */
export function actionFeedbackClass(state: ActionState): string {
  switch (state.status) {
    case "success":
      return "border-emerald-800/70 bg-emerald-950/50 text-emerald-300";
    case "error":
      return "border-rose-800/70 bg-rose-950/50 text-rose-300";
    case "pending":
      return "border-sky-800/70 bg-sky-950/50 text-sky-300";
    default:
      return "border-zinc-800 bg-zinc-900/60 text-zinc-400";
  }
}
