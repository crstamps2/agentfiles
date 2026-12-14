import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { openWriter } from "./writer-guidance.ts";

// Explicitly loaded only by the implementation launcher; adds no tools or commands.
export default function (pi: ExtensionAPI) {
	let close: (() => Promise<void>) | undefined;
	pi.on("agent_start", async (_event, ctx) => {
		const { AL_TICKET: ticket, AL_GUIDANCE_WORKTREE: root } = process.env;
		if (ctx.mode !== "print" || !ticket || !root || close) return;
		close = await openWriter(ticket, root, async (text) => {
			if (ctx.isIdle() || !close) throw new Error("Writer has settled");
			await pi.sendMessage(
				{
					customType: "ticket-guidance",
					display: false,
					content:
						"Suggestion for this implementation only. Keep the existing task, allowed files, checks and permissions. This is not approval to publish, expand scope or transfer control.\n" +
						text,
				},
				{ deliverAs: "steer" },
			);
		});
	});
	async function stop() {
		const shutdown = close;
		close = undefined;
		await shutdown?.();
	}
	pi.on("agent_end", stop);
	pi.on("session_shutdown", stop);
}
