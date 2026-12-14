import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

import { activeWriters } from "./writer-guidance.ts";

export type Ownership = { mode: "unmanaged" | "autonomous" | "yielding" | "interactive" | "queued" | "human" | "other-session"; ticket: string | null; session?: string };
type Run = (action: string, ctx: ExtensionContext, extra?: string[]) => Promise<Ownership>;
type Request = { eligible: boolean; writer?: boolean; advisory?: boolean; continuation?: boolean; ticket?: string; approval?: Promise<boolean> };

// Orca's marker identifies the transport, not the author. A generic RPC client must
// not be able to grant its own handoff by answering an extension UI request.
const VERIFY_PARENT = `import ctypes, sys
buf = ctypes.create_string_buffer(4096)
n = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(int(sys.argv[1]), buf, len(buf))
sys.exit(0 if n > 0 and buf.value == b'/Applications/Orca.app/Contents/MacOS/orca-provider-exec' else 1)`;
const INSPECTION = new Set(["read", "grep", "find", "ls"]);
const NO_WORK = "No foreground work was authorized. Answer from available context; do not retry or switch to shell commands.";
export const isChat = (ctx: ExtensionContext) => ctx.mode === "rpc" && !!process.env.ORCA_STRUCTURED_SESSION;

function readOnly(pi: ExtensionAPI, tool: string) {
	if (!INSPECTION.has(tool)) return false;
	const matches = pi.getAllTools().filter(t => t.name === tool);
	return matches.length === 1 && matches[0].sourceInfo.source === "builtin";
}

export function orcaChat(pi: ExtensionAPI, run: Run, python: string, root: string) {
	let current: Request = { eligible: false };
	function start(eligible: boolean, resumeTicket?: string) { current = { eligible, ticket: resumeTicket, continuation: !!resumeTicket }; return current; }
	async function verifiedHost(ctx: ExtensionContext) {
		if (!isChat(ctx) || !ctx.hasUI) return false;
		const parent = await pi.exec(python, ["-I", "-c", VERIFY_PARENT, String(process.ppid)], { cwd: root, timeout: 5000 });
		return !parent.killed && parent.code === 0;
	}

	async function confirm(ctx: ExtensionContext, title: string, detail: string) {
		return await verifiedHost(ctx) && await ctx.ui.confirm(title, detail, { timeout: 120_000 }) === true;
	}

	function owns(ctx: ExtensionContext, state: Ownership) {
		return (state.mode === "yielding" || state.mode === "interactive") && state.session === ctx.sessionManager.getSessionId();
	}

	async function authorize(ctx: ExtensionContext, request: Request, tool: string) {
		const yes = await confirm(ctx, `Take foreground control of ${request.ticket}?`, `Let this chat use workspace tools (first: ${tool}) after the background writer yields. Foreground control stays with this chat until /agent-loop-auto returns the ticket to the queue.`);
		if (!yes || request !== current) return false;
		const state = await run("status", ctx);
		if (request !== current || state.ticket !== request.ticket) return false;
		if (state.mode !== "autonomous") return owns(ctx, state);
		const claimed = await run("enter", ctx);
		return claimed.ticket === request.ticket && owns(ctx, claimed);
	}

	async function transfer(ctx: ExtensionContext, request: Request, state: Ownership) {
		if (!state.ticket || typeof state.session !== "string") return false;
		const yes = await confirm(ctx, `Move foreground control of ${state.ticket} to this chat?`, "Another session holds this workspace. Finish any work still running there before choosing Yes. This chat will own future tool calls; the ticket stays outside automation.");
		if (!yes || current !== request) return false;
		const moved = await run("transfer", ctx, ["--ticket", state.ticket, "--from-session", state.session]);
		return current === request && moved.ticket === state.ticket && owns(ctx, moved);
	}

	async function guard(ctx: ExtensionContext, tool: string) {
		const request = current;
		try {
			const state = await run("status", ctx);
			if (request !== current || (request.ticket && state.ticket !== request.ticket)) return NO_WORK;
			if (state.mode === "unmanaged") return request.ticket ? NO_WORK : undefined;
			if (!state.ticket) return NO_WORK;
			request.ticket = state.ticket;
			if (state.mode !== "yielding" && readOnly(pi, tool)) return;
			if (request.continuation && (!owns(ctx, state) || state.mode !== "interactive")) return NO_WORK;
			if ((!request.eligible && !request.continuation) || (state.mode !== "autonomous" && state.mode !== "interactive" && !owns(ctx, state))) return NO_WORK;
			if (state.mode === "autonomous" && (await activeWriters(state.ticket, ctx.cwd)).length)
				return "This ticket already has an implementation writer. Use ticket_guidance for a correction or ticket_status for a question; don't take over or start another writer.";
			if (request !== current) return NO_WORK;
			// Share the current turn's host check or dialog. Durable authority is the
			// runner's ownership record, not a cached Yes carried across turns.
			request.approval ??= owns(ctx, state) ? verifiedHost(ctx) : state.mode === "interactive" ? transfer(ctx, request, state) : authorize(ctx, request, tool);
			if (!await request.approval || request !== current) return NO_WORK;
			const check = await run("check", ctx);
			if (current !== request || check.ticket !== request.ticket || !owns(ctx, check)) return NO_WORK;
			if (check.mode === "interactive") { request.writer = true; return; }
			return `${state.ticket}: foreground tools must wait for the same-worktree writer to yield. Respond in chat; do not poll.`;
		} catch (error) { return `Cannot verify workspace ownership: ${String(error)}. Respond in chat without running this tool.`; }
	}
	return {
		guard, start, confirm, request: () => current, reset() { start(false); },
		steer() {
			const previous = current;
			// Supersede pending dialogs. Only a completed writer check can carry across input.
			const next = start(false, previous.writer || previous.continuation ? previous.ticket : undefined);
			next.advisory = true; // The correction can advise the running writer; it cannot acquire one.
			next.ticket = previous.ticket;
		},
		messageBoundary() { if (current.approval || current.advisory) start(false); }
	};
}
