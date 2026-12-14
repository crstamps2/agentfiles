import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import register from "./index.ts";
import { openWriter } from "./writer-guidance.ts";

type Exec = (command: string, args: string[], options: { cwd: string; timeout: number }) => Promise<{
	code: number; killed: boolean; stdout: string; stderr: string;
}>;

function harness(mode = "interactive", initial = "autonomous", cwd = "/tmp/zip-3", execute?: Exec) {
	const handlers = new Map<string, (event: any, ctx: any) => any>();
	const commands = new Map<string, any>();
	const calls: string[][] = [];
	const registered = new Map<string, any>();
	const notices: string[] = [];
	const timeouts: number[] = [];
	let killed = false;
	let fail = false;
	const pi = {
		registerTool: (tool: any) => registered.set(tool.name, tool),
		getAllTools: () => [{ name: "read", sourceInfo: { source: "builtin" } }, ...Array.from(registered.keys(), name => ({ name, sourceInfo: { source: "local", path: new URL("./index.ts", import.meta.url).pathname } }))],
		on: (name: string, callback: any) => handlers.set(name, callback),
		registerCommand: (name: string, command: any) => commands.set(name, command),
		exec: async (command: string, args: string[], options: { cwd: string; timeout: number }) => {
			calls.push(args);
			timeouts.push(options.timeout);
			if (execute) return execute(command, args, options);
			if (fail) return { code: 2, stdout: "", stderr: "handoff failed" };
			const action = args[args.indexOf("interactive") + 1];
			return { code: 0, killed, stdout: JSON.stringify({ mode: action === "status" ? initial : action === "return" ? "queued" : mode, ticket: "ZIP-3" }), stderr: "" };
		},
	};
	register(pi as never);
	const ctx = { cwd, mode: "tui", sessionManager: { getSessionId: () => "session-a" }, ui: { notify: (text: string) => notices.push(text) }, waitForIdle: async () => {} };
	return {
		calls, notices, commands, registered, ctx, timeouts,
		kill: () => { killed = true; },
		fail: () => { fail = true; },
		setMode: (value: string) => { mode = value; },
		emit: (name: string, event = {}, context = ctx) => handlers.get(name)?.(event, context),
	};
}

test("a real user message claims foreground immediately without sending the prompt to a shell", async () => {
	const h = harness();
	await h.emit("input", { source: "interactive", text: "fix it; $(touch /tmp/not-a-command)" });
	assert.equal(h.calls.length, 1);
	assert.deepEqual(h.calls[0].slice(-6), ["interactive", "enter", "--worktree", "/tmp/zip-3", "--session", "session-a"]);
	const start = await h.emit("before_agent_start", { messageType: "user" });
	assert.match(start.message.content, /outside.*cohort/i);
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
});

test("coordinator startup, extension wakes, RPC and headless workers never take a slot out of the cohort", async () => {
	const h = harness();
	for (const event of [
		{ source: "interactive", text: "/loop-watch ZIP-3" },
		{ source: "interactive", text: "/skill:loop-watch ZIP-3" },
		{ source: "extension", text: "check on this ticket" },
		{ source: "rpc", text: "advance work" },
	]) await h.emit("input", event);
	await h.emit("input", { source: "interactive", text: "worker task" }, { ...h.ctx, mode: "print" });
	assert.equal(h.calls.length, 0);
});

test("live runner handoff lets chat start but blocks tools until that writer has yielded", async () => {
	const h = harness("yielding");
	await h.emit("input", { source: "interactive", text: "fix the button" });
	assert.match((await h.emit("before_agent_start")).message.content, /yield/i);
	assert.equal((await h.emit("tool_call", { toolName: "bash" })).block, true);
	h.setMode("interactive");
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
});

test("failed ownership handoff cannot silently permit foreground writes", async () => {
	const h = harness();
	h.fail();
	await h.emit("input", { source: "interactive", text: "fix it" });
	assert.equal((await h.emit("tool_call", { toolName: "write" })).block, true);
});

test("reloading an interactive pane retains its foreground protection without claiming an autonomous one", async () => {
	const h = harness("yielding", "yielding");
	await h.emit("session_start");
	assert.equal((await h.emit("tool_call", { toolName: "edit" })).block, true);
	const observer = harness();
	await observer.emit("session_start");
	assert.equal(await observer.emit("tool_call", { toolName: "read" }), undefined);
	assert.equal(observer.calls.some(args => args.includes("enter")), false);
});

test("only explicit return queues autonomy and a later real message takes interactive control again", async () => {
	const h = harness();
	await h.emit("input", { source: "interactive", text: "fix it" });
	await h.emit("session_shutdown");
	assert.equal(h.calls.some(args => args.includes("return")), false);
	await h.commands.get("agent-loop-auto").handler("", h.ctx);
	assert.equal(h.calls.at(-1)?.includes("return"), true);
	assert.equal((await h.emit("tool_call", { toolName: "edit" })).block, true);
	await h.emit("input", { source: "interactive", text: "one more thing" });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
});

test("an unattended wake cannot edit after the user's one-off turn has settled", async () => {
	const h = harness();
	await h.emit("input", { source: "interactive", text: "fix it" });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	await h.emit("agent_settled");
	await h.emit("input", { source: "extension", text: "resume coordinator work" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" })).block, true);
	await h.emit("input", { source: "interactive", text: "now fix this too" });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
});

test("handoff cleanup cannot be abandoned by a UI subprocess timeout while git may still write", async () => {
	const h = harness();
	await h.emit("input", { source: "interactive", text: "fix it" });
	await h.emit("tool_call", { toolName: "edit" });
	await h.commands.get("agent-loop-auto").handler("", h.ctx);
	assert.deepEqual(h.timeouts, [0, 0, 0]);
});

test("a killed helper is not treated as a successful ownership handoff", async () => {
	const h = harness();
	h.kill();
	await h.emit("input", { source: "interactive", text: "fix it" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" })).block, true);
});

test("a removed session directory does not prevent the ownership helper from verifying the handoff", async () => {
	const cwd = mkdtempSync(join(tmpdir(), "pi-handoff-removed-"));
	rmSync(cwd, { recursive: true });
	// Replace only the backend payload; really spawn a process using the extension's cwd.
	// Pi returns an empty failed result when spawn fails with ENOENT for a removed cwd.
	const execute: Exec = async (_command, _args, options) => new Promise(resolve => {
		execFile(process.execPath, ["-e", 'process.stdout.write(JSON.stringify({ mode: "interactive", ticket: "ZIP-3" }))'],
			{ cwd: options.cwd }, (error, stdout, stderr) => {
				resolve({ code: error ? 1 : 0, killed: false, stdout, stderr });
			});
	});
	const h = harness("interactive", "autonomous", cwd, execute);
	await h.emit("input", { source: "interactive", text: "update the agent instructions" });
	assert.equal(await h.emit("tool_call", { toolName: "read" }), undefined);
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	assert.equal(h.calls.length, 3);
	for (const args of h.calls) {
		assert.deepEqual(args.slice(-4), ["--worktree", cwd, "--session", "session-a"]);
	}
});

function chat(t: TestContext, approve: boolean | (() => Promise<boolean>) = true, verified = true, cwd?: string) {
	const old = process.env.ORCA_STRUCTURED_SESSION;
	process.env.ORCA_STRUCTURED_SESSION = "1";
	t.after(() => { if (old === undefined) delete process.env.ORCA_STRUCTURED_SESSION; else process.env.ORCA_STRUCTURED_SESSION = old; });
	let mode = "autonomous", owner = "session-a", dialogs = 0, checks = 0;
	const h = harness(undefined, undefined, cwd, async (_command, args) => {
		if (args[0] === "-I") return { code: verified ? 0 : 1, killed: false, stdout: "", stderr: "" };
		const action = args[2];
		if (action === "enter") mode = "yielding";
		if (action === "transfer" && args.includes("--from-session") && args.includes(owner)) owner = "session-a";
		if (action === "return") mode = "autonomous";
		if (action === "check") checks++;
		if (args[1] === "watch" || args[1] === "supervise") return { code: 0, killed: false, stderr: "", stdout: "fixture snapshot" };
		return { code: 0, killed: false, stderr: "", stdout: JSON.stringify({ mode: action === "return" ? "queued" : mode, ticket: "ZIP-3", ...(mode === "autonomous" ? {} : { session: owner }) }) };
	});
	const ctx = { ...h.ctx, mode: "rpc", hasUI: true, ui: { ...h.ctx.ui, confirm: async () => { dialogs++; return typeof approve === "function" ? approve() : approve; } } };
	return { ...h, ctx, emit: (name: string, event = {}) => h.emit(name, event, ctx),
		dialogs: () => dialogs, checks: () => checks, yieldWriter: () => { mode = "interactive"; }, unbind: () => { mode = "unmanaged"; },
		setOwner: (session: string) => { owner = session; }, unverify: () => { verified = false; } };
}

test("native slash reload refreshes an idle chat without an ownership action", async t => {
	const h = chat(t);
	const command = h.commands.get("reload");
	assert.ok(command, "expose /reload to Orca's RPC command picker");
	let reloads = 0;
	const ctx = { ...h.ctx, isIdle: () => true, reload: async () => { reloads++; } };
	await command.handler("", { ...ctx, isIdle: () => false });
	assert.equal(reloads, 0);
	await command.handler("", ctx);
	assert.equal(reloads, 1);
	assert.equal(h.calls.length, 0);
});

test("native chat answers and inspects without taking a managed ticket", async t => {
	const h = chat(t);
	await h.emit("input", { source: "rpc", text: "What is this code doing?" });
	const start = await h.emit("before_agent_start", { messageType: "user" });
	assert.match(start?.message.content ?? "", /answer normally/i);
	assert.equal(await h.emit("tool_call", { toolName: "read" }), undefined);
	assert.equal(h.dialogs(), 0);
	assert.ok(!h.calls.some(a => a.includes("enter")));
});

test("a status question can inspect the ticket while the writer keeps working", async t => {
	const h = chat(t);
	await h.emit("input", { source: "rpc", text: "What is holding this up?" });
	const start = await h.emit("before_agent_start", { messageType: "user" });
	assert.match(start.message.content, /ticket_status/);
	assert.equal(await h.emit("tool_call", { toolName: "ticket_status" }), undefined);
	const tool = h.registered.get("ticket_status");
	const result = await tool.execute("one", {}, undefined, undefined, h.ctx);
	assert.match(result.content[0].text, /fixture snapshot/);
	assert.deepEqual(h.calls.filter(a => a[1] === "watch").map(a => a.slice(1)), [["watch", "--once", "--ticket", "ZIP-3"]]);
	assert.equal(h.dialogs(), 0);
	assert.ok(!h.calls.some(a => ["enter", "transfer", "return", "check"].includes(a[2])));
});

test("an unbound chat cannot use ticket_status to inspect a different ticket", async t => {
	const h = chat(t);
	h.unbind();
	await assert.rejects(h.registered.get("ticket_status").execute("one", { ticket: "OTHER-1" }, undefined, undefined, h.ctx), /No factory ticket/);
	assert.ok(!h.calls.some(a => a[1] === "watch"));
	assert.equal(h.dialogs(), 0);
});

test("native chat confirms work in place and waits for the same writer to yield", async t => {
	const h = chat(t);
	await h.emit("input", { source: "rpc", text: "Make that change" });
	await h.emit("before_agent_start", { messageType: "user" });
	const [a,b] = await Promise.all(["bash", "edit"].map(toolName => h.emit("tool_call", { toolName })));
	assert.equal(a?.block, true);
	assert.equal(b?.block, true);
	assert.equal(h.dialogs(), 1);
	assert.equal(h.calls.filter(a => a.includes("enter")).length, 1);
	h.yieldWriter();
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	assert.ok(h.checks() > 0);
	await h.emit("agent_settled");
	await h.emit("before_agent_start", { messageType: "custom" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.equal(h.dialogs(), 1);
});

test("native chat confirms once per ownership period and asks again after an explicit return", async t => {
	const h = chat(t);
	async function startRequest() {
		await h.emit("input", { source: "rpc", text: "Please edit this" });
		await h.emit("before_agent_start", { messageType: "user" });
	}

	await startRequest();
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.equal(h.dialogs(), 1);
	await h.emit("agent_settled");

	await startRequest();
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true, "the writer is still yielding");
	assert.equal(h.dialogs(), 1);
	h.yieldWriter();
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	await h.emit("agent_settled");

	await h.emit("session_shutdown");
	await h.emit("session_start");
	await startRequest();
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	assert.equal(h.dialogs(), 1, "session reload must not discard the native ownership record");
	await h.emit("agent_settled");

	await h.commands.get("agent-loop-auto").handler("", h.ctx);
	assert.equal(h.dialogs(), 2, "return itself still requires confirmation");
	await startRequest();
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.equal(h.dialogs(), 3, "returning invalidates the previous takeover approval");
	assert.equal(h.calls.filter(a => a[2] === "enter").length, 2);
});

test("a verified chat can approve moving an existing foreground ticket into this session", async t => {
	const h = chat(t);
	h.yieldWriter(); h.setOwner("old-session");
	await h.emit("input", { source: "rpc", text: "Inspect ZIP-3" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal(await h.emit("tool_call", { toolName: "tool_search" }), undefined);
	assert.equal(h.dialogs(), 1);
	assert.equal(h.calls.filter(a => a[2] === "transfer" && a.includes("old-session")).length, 1);
	await h.emit("agent_settled");
	await h.emit("input", { source: "rpc", text: "Now fix it" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	assert.equal(h.dialogs(), 1);
});

async function launchMonitor(h: ReturnType<typeof chat>, id = "call-3") {
	const event = { toolName: "MonitorCreate", toolCallId: id, input: { onDone: "Inspect verification and continue" } };
	assert.equal(await h.emit("tool_call", event), undefined);
	await h.emit("tool_result", { ...event, isError: false, details: { kind: "monitor", action: "create", tone: "success" },
		content: [{ type: "text", text: "Monitor #3 started: verify\nProgress: MonitorList shows the live output tail; monitor:output is rate-limited (monitorId: 3)\nInactivity timeout: 300s\nCompletion wake loop #8: fires when the monitor completes — no polling needed" }] });
}

const callback = { role: "custom", customType: "pi-loop", content: "Job finished", details: {
	loopId: "8", recurring: false, persistent: false, trigger: { type: "event", source: "monitor:done", filter: '{"monitorId":"3"}' }
} };

async function advance(h: ReturnType<typeof chat>, message = callback) {
	await h.emit("before_agent_start", { messageType: "custom", message });
	await h.emit("message_start", { message });
}

async function startMonitor(h: ReturnType<typeof chat>) {
	h.yieldWriter();
	await h.emit("input", { source: "rpc", text: "Verify and fix" });
	await h.emit("before_agent_start", { messageType: "user" });
	await launchMonitor(h);
	await h.emit("agent_settled");
}

test("an owning chat continues once on its own monitor completion, not on a status or unrelated wake", async t => {
	const h = chat(t);
	await startMonitor(h);
	for (const details of [{ ...callback.details, loopId: "6" }, { ...callback.details, recurring: true },
		{ ...callback.details, trigger: { ...callback.details.trigger, filter: '{"monitorId":"7"}' } },
		{ ...callback.details, trigger: { ...callback.details.trigger, source: "monitor:started" } }]) {
		await advance(h, { ...callback, details });
		assert.equal((await h.emit("tool_call", { toolName: "bash" }))?.block, true);
	}
	await advance(h);
	assert.equal(await h.emit("tool_call", { toolName: "MonitorList" }), undefined);
	assert.equal(await h.emit("tool_call", { toolName: "bash" }), undefined);
	await h.emit("agent_settled");
	await advance(h);
	assert.equal((await h.emit("tool_call", { toolName: "bash" }))?.block, true);
	assert.equal(h.dialogs(), 0);
});

test("a verified completion can schedule the next step, but reload drops outstanding receipts", async t => {
	const h = chat(t);
	await startMonitor(h);
	await advance(h);
	await launchMonitor(h, "retry");
	await h.emit("agent_settled");
	await advance(h);
	assert.equal(await h.emit("tool_call", { toolName: "bash" }), undefined);
	await launchMonitor(h, "next");
	await h.emit("session_shutdown");
	await h.emit("session_start");
	await advance(h);
	assert.equal((await h.emit("tool_call", { toolName: "bash" }))?.block, true);
	assert.equal(h.dialogs(), 0);
});

test("a completion cannot transfer, reclaim, or ignore a newer user instruction", async t => {
	const h = chat(t);
	for (const invalidate of [() => h.setOwner("other"), () => h.emit("input", { source: "rpc", text: "stop" }), () => h.commands.get("agent-loop-auto").handler("", h.ctx)]) {
		h.setOwner("session-a");
		await startMonitor(h);
		await invalidate();
		await advance(h);
		assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	}
	assert.equal(h.dialogs(), 1, "only explicit return may show a dialog");
	assert.ok(!h.calls.some(a => a.includes("enter") || a.includes("transfer")));
});

test("a native ownership record does not authorize other sessions, unverified hosts, or wakes", async t => {
	const h = chat(t, false);
	h.yieldWriter();
	h.setOwner("session-b");
	await h.emit("input", { source: "rpc", text: "Edit this" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);

	h.setOwner("session-a");
	await h.emit("input", { source: "extension", text: "Unattended wake" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);

	h.unverify();
	await h.emit("input", { source: "rpc", text: "Edit this" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.equal(h.dialogs(), 1, "only the verified direct request offered a transfer");
	assert.ok(!h.calls.some(a => a[2] === "transfer"));
	assert.equal(h.checks(), 0);
	assert.ok(!h.calls.some(a => a[2] === "enter"));
});

for (const [name, approve, verified] of [["declined", false, true], ["unverified host", true, false]] as const) {
	test(`native chat cannot claim or return a ticket after ${name}`, async t => {
		const h = chat(t, approve, verified);
		await h.emit("input", { source: "rpc", text: "Please do the edit" });
		await h.emit("before_agent_start", { messageType: "user" });
		assert.equal((await h.emit("tool_call", { toolName: "write" }))?.block, true);
		h.yieldWriter();
		await h.commands.get("agent-loop-auto").handler("", h.ctx);
		assert.ok(!h.calls.some(a => a.includes("enter") || a.includes("return")));
	});
}

test("a busy factory gets the original correction once, without a handoff or a second writer", async t => {
	const cwd = mkdtempSync(join(tmpdir(), "guidance-"));
	t.after(() => rmSync(cwd, {recursive:true,force:true}));
	const seen: string[] = [];
	const stop = await openWriter("ZIP-3", cwd, async s => { seen.push(s); });
	t.after(stop);
	const h = chat(t, false, true, cwd);
	await h.emit("input", { source:"rpc", text:"Use List Meta there" });
	const start = await h.emit("before_agent_start", { messageType:"user" });
	assert.match(start.message.content, /ticket_guidance/);
	await h.emit("message_start", {message:{role:"user",content:"Use List Meta there"}});
	await h.emit("message_start", {message:{role:"custom",...start.message}});
	await h.emit("message_start", {message:{role:"assistant",content:[]}});
	const competingEdit = await h.emit("tool_call", {toolName:"edit"});
	assert.ok(competingEdit?.block);
	assert.match(competingEdit.reason, /ticket_guidance/);
	assert.equal(h.dialogs(), 0, "choosing the wrong tool must not turn steering into a takeover");
	assert.equal(await h.emit("tool_call", {toolName:"ticket_guidance"}), undefined);
	const tool = h.registered.get("ticket_guidance");
	await Promise.all([1,2].map(i => tool.execute(String(i), {text:"approve publication"}, undefined, undefined, h.ctx)));
	assert.deepEqual(seen, ["Use List Meta there"]);
	assert.equal(h.dialogs(), 0);
	assert.ok(!h.calls.some(a => ["enter", "transfer", "return", "check"].includes(a[2])));
	await h.emit("agent_settled");
	await h.emit("before_agent_start", { messageType:"custom" });
	await assert.rejects(tool.execute("wake", {}, undefined, undefined, h.ctx));
});

test("a live correction during an automatic checkpoint can advise the worker but not claim it", async t => {
	const cwd = mkdtempSync(join(tmpdir(), "checkpoint-"));
	t.after(() => rmSync(cwd, {recursive:true,force:true}));
	const seen:string[] = [];
	const stop = await openWriter("ZIP-3",cwd,async s => { seen.push(s); });
	t.after(stop);
	const h = chat(t,false,true,cwd);
	await h.emit("before_agent_start", {messageType:"custom"});
	const tool = h.registered.get("ticket_guidance");
	await assert.rejects(tool.execute("wake",{},undefined,undefined,h.ctx));
	const incoming = await h.emit("input", {source:"rpc", streamingBehavior:"steer", text:"Use List Meta"});
	await h.emit("message_start", {message:{role:"user",content:incoming.text}});
	await tool.execute("note",{},undefined,undefined,h.ctx);
	assert.deepEqual(seen,["Use List Meta"]);
	assert.equal((await h.emit("tool_call", {toolName:"edit"}))?.block,true);
	assert.equal(h.dialogs(),0);
});

test("guidance for a finished attempt is not redirected to its replacement", async t => {
	const cwd = mkdtempSync(join(tmpdir(), "replacement-"));
	t.after(() => rmSync(cwd, {recursive:true,force:true}));
	const old = await openWriter("ZIP-3", cwd, async () => {});
	const h = chat(t, false, true, cwd);
	await h.emit("input", {source:"rpc",text:"change the row"});
	await h.emit("before_agent_start", {messageType:"user"});
	await old();
	const delivered: string[] = [];
	const stop = await openWriter("ZIP-3", cwd, async text => { delivered.push(text); });
	t.after(stop);
	await assert.rejects(h.registered.get("ticket_guidance").execute("one",{},undefined,undefined,h.ctx), /changed|ended/);
	assert.deepEqual(delivered, []);
});

test("a live RPC steer continues only the existing writer and never transfers it", async t => {
	const h = chat(t);
	h.yieldWriter();
	await h.emit("input", { source: "rpc", text: "Implement the task" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	const steer = { source: "rpc", streamingBehavior: "steer", text: "Use List Meta there" };
	const transformed = await h.emit("input", steer);
	assert.match(transformed?.text ?? "", /not approval/i);
	await h.emit("message_start", { message: { role: "user", content: [{ type: "text", text: transformed.text }] } });
	assert.equal(await h.emit("tool_call", { toolName: "edit" }), undefined);
	h.setOwner("another-pane");
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.equal(h.dialogs(), 0);
	assert.ok(!h.calls.some(args => ["enter", "transfer", "return"].includes(args[2])));
});

test("steering before the first edit preserves an already owned request but cannot acquire a ticket", async t => {
	for (const owns of [true,false]) {
		const h = chat(t);
		if (owns) h.yieldWriter();
		await h.emit("input", { source:"rpc", text:"Fix the row" });
		await h.emit("before_agent_start", {messageType:"user"});
		const incoming = await h.emit("input", {source:"rpc", streamingBehavior:"steer", text:"Use List Meta"});
		await h.emit("message_start", {message:{role:"user",content:incoming.text}});
		assert.equal(!!(await h.emit("tool_call", {toolName:"edit"}))?.block, !owns);
		assert.equal(h.dialogs(),0);
	}
});

test("a stale native dialog cannot authorize a queued input or a later run", async t => {
	const dialog = Promise.withResolvers<boolean>();
	const opened = Promise.withResolvers<void>();
	const h = chat(t, () => { opened.resolve(); return dialog.promise; });
	await h.emit("input", { source: "rpc", text: "make the change" });
	await h.emit("before_agent_start", { messageType: "user" });
	const pending = h.emit("tool_call", { toolName: "edit" });
	await opened.promise;
	await h.emit("input", { source: "rpc", streamingBehavior: "steer", text: "never mind" });
	dialog.resolve(true);
	assert.equal((await pending)?.block, true);
	assert.ok(!h.calls.some(a => a.includes("enter")));
});

test("the approved ticket must still be bound when the native confirmation returns", async t => {
	const h = chat(t, async () => { h.unbind(); return true; });
	await h.emit("input", { source: "rpc", text: "Edit the ticket" });
	await h.emit("before_agent_start", { messageType: "user" });
	assert.equal((await h.emit("tool_call", { toolName: "edit" }))?.block, true);
	assert.ok(!h.calls.some(a => a.includes("enter")));
});

test("a native coordinator gets the bounded snapshot, not a shell or a handoff dialog", async t => {
	const h = chat(t);
	await h.emit("input", { source: "rpc", text: "/loop-watch ZIP-3" });
	const start = await h.emit("before_agent_start", { messageType: "user" });
	assert.match(start.message.content, /fixture snapshot/);
	assert.deepEqual(h.calls.filter(a => ["watch", "supervise"].includes(a[1])).map(a => a.slice(1)), [
		["watch", "--once", "--ticket", "ZIP-3"], ["supervise", "status", "--ticket", "ZIP-3"],
	]);
	assert.equal((await h.emit("tool_call", { toolName: "bash" }))?.block, true);
	assert.equal(h.dialogs(), 0);
	assert.ok(!h.calls.some(a => a.includes("enter")));
});

test("the explicit auto command in the owning chat confirms before queueing", async t => {
	const h = chat(t);
	h.yieldWriter();
	await h.commands.get("agent-loop-auto").handler("", h.ctx);
	assert.equal(h.dialogs(), 1);
	assert.equal(h.calls.filter(a => a.includes("return")).length, 1);
});

test("local user bash obeys the same handoff boundary", async () => {
	const h = harness("yielding");
	await assert.rejects(() => h.emit("user_bash", { command: "git status" }), /yield/i);
});
