import type { BeforeAgentStartCustomEvent, ToolResultEvent } from "@earendil-works/pi-coding-agent";

export type Binding = { ticket: string; session: string; cwd: string };

// pi-loop exposes the completion loop ID in its receipt, but not in structured details.
// Match the receipt envelope, never the command, its output, or the wake prompt.
export function monitorContinuations() {
	const calls = new Map<string, Binding>();
	const pending = new Map<string, Binding>();
	return {
		launch(call: string, binding: Binding) { calls.set(call, binding); },
		result(event: ToolResultEvent) {
			if (event.toolName !== "MonitorCreate") return;
			const binding = calls.get(event.toolCallId);
			calls.delete(event.toolCallId);
			if (!binding || event.isError || !event.input.onDone) return;
			const d = event.details as { kind?: string; action?: string; tone?: string } | undefined;
			const part = event.content.at(0);
			if (d?.kind !== "monitor" || d.action !== "create" || d.tone !== "success" || part?.type !== "text") return;
			const monitor = /^Monitor #(\d+) started: /.exec(part.text)?.[1];
			const loop = /\nCompletion wake loop #(\d+): fires when the monitor completes — no polling needed$/.exec(part.text)?.[1];
			if (monitor && loop) pending.set(`${loop}:${monitor}`, binding);
		},
		take(message: BeforeAgentStartCustomEvent["message"] | undefined, session: string, cwd: string) {
			if (message?.customType !== "pi-loop") return;
			const d = message.details as { loopId?: string; recurring?: boolean; persistent?: boolean; readOnly?: boolean; trigger?: { type?: string; source?: string; filter?: string } } | undefined;
			if (!d || d.recurring !== false || d.persistent !== false || d.readOnly || d.trigger?.type !== "event" || d.trigger.source !== "monitor:done") return;
			const monitor = /^\{"monitorId":"(\d+)"\}$/.exec(d.trigger.filter ?? "")?.[1];
			if (!monitor) return;
			const key = `${d.loopId}:${monitor}`;
			const binding = pending.get(key);
			pending.delete(key);
			if (binding?.session === session && binding.cwd === cwd) return binding;
		},
		clear() { calls.clear(); pending.clear(); },
	};
}
